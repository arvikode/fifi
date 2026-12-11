"""Tests for the Computer Use planner adapter."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from fifi.core.cu_planner import (
    ChatCompletionsPlanner,
    ComputerUsePlanner,
    parse_planner_reply,
)
from fifi.core.task_loop import ActionStep, StepEvidence
from fifi.providers.computer_use_gemini import ComputerUseResult


class FakeProvider:
    def __init__(self, result: ComputerUseResult | Exception) -> None:
        self.result = result
        self.calls: list[dict[str, Any]] = []

    def plan_action(
        self,
        screenshot: bytes,
        user_prompt: str,
        viewport_width: int,
        viewport_height: int,
        *,
        previous_actions: list[ComputerUseResult] | None = None,
    ) -> ComputerUseResult:
        self.calls.append(
            {
                "screenshot": screenshot,
                "prompt": user_prompt,
                "width": viewport_width,
                "height": viewport_height,
                "previous": list(previous_actions or []),
            }
        )
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def _capture() -> SimpleNamespace:
    return SimpleNamespace(jpeg_bytes=b"\xff\xd8screen", width=1920, height=1080)


def test_click_action_maps_to_normalized_harness_step() -> None:
    provider = FakeProvider(
        ComputerUseResult(
            action="mouse_click",
            intent="Click Compose",
            x_norm=0.5,
            y_norm=0.25,
            button="left",
            clicks=1,
        )
    )
    planner = ComputerUsePlanner(provider, _capture)  # type: ignore[arg-type]
    decision = planner.decide("compose an email", [], None)

    assert decision.kind == "steps"
    step = decision.steps[0]
    assert step.tool == "click_screen"
    assert step.args["x"] == 500
    assert step.args["y"] == 250
    assert step.args["label"] == "Click Compose"
    assert provider.calls[0]["screenshot"] == b"\xff\xd8screen"
    assert "TASK: compose an email" in provider.calls[0]["prompt"]


def test_typing_and_keypress_map_to_tools() -> None:
    planner = ComputerUsePlanner(
        FakeProvider(ComputerUseResult(action="type_text", intent="Type", text="hello")),
        _capture,  # type: ignore[arg-type]
    )
    decision = planner.decide("type", [], None)
    assert decision.steps[0].tool == "type_text"
    assert decision.steps[0].args["text"] == "hello"

    planner = ComputerUsePlanner(
        FakeProvider(ComputerUseResult(action="key_press", intent="Save", key="ctrl+s")),
        _capture,  # type: ignore[arg-type]
    )
    decision = planner.decide("save", [], None)
    assert decision.steps[0].tool == "press_hotkey"
    assert decision.steps[0].args["keys"] == "ctrl+s"


def test_completion_and_safety_states() -> None:
    planner = ComputerUsePlanner(
        FakeProvider(ComputerUseResult(action="wait", intent="All done", is_complete=True)),
        _capture,  # type: ignore[arg-type]
    )
    assert planner.decide("finish", [], None).kind == "done"

    planner = ComputerUsePlanner(
        FakeProvider(
            ComputerUseResult(
                action="mouse_click",
                intent="Delete everything",
                safety_decision="require_confirmation",
                safety_category="destructive",
            )
        ),
        _capture,  # type: ignore[arg-type]
    )
    decision = planner.decide("delete", [], None)
    assert decision.kind == "needs_user"
    assert decision.options == ("yes", "no")


def test_provider_failure_pauses_instead_of_looping() -> None:
    planner = ComputerUsePlanner(
        FakeProvider(RuntimeError("429 rate limit")),
        _capture,  # type: ignore[arg-type]
    )
    decision = planner.decide("draw", [], None)
    assert decision.kind == "needs_user"
    assert "429 rate limit" in decision.summary


def test_evidence_is_included_in_the_planner_prompt() -> None:
    provider = FakeProvider(ComputerUseResult(action="wait", intent="Look", is_complete=True))
    planner = ComputerUsePlanner(provider, _capture)  # type: ignore[arg-type]
    step = ActionStep("click_screen", {"x": 1, "y": 2}, expect="clicked")
    evidence = [
        StepEvidence(step=step, ok=False, output="[WARN: unchanged]", world_summary="Paint")
    ]
    planner.decide("draw a dog", evidence, "try again")

    prompt = provider.calls[0]["prompt"]
    assert "PREVIOUS STEPS:" in prompt
    assert "[FAILED] click_screen" in prompt
    assert "state: Paint" in prompt
    assert "USER ANSWER: try again" in prompt


def test_parse_planner_reply_maps_actions() -> None:
    click = parse_planner_reply('{"action":"click","x":500,"y":250,"reason":"Compose"}')
    assert click.steps[0].tool == "click_screen"
    assert click.steps[0].args["x"] == 500
    assert click.steps[0].args["y"] == 250

    typed = parse_planner_reply('{"action":"type","text":"hello"}')
    assert typed.steps[0].tool == "type_text"
    assert typed.steps[0].args["text"] == "hello"

    hotkey = parse_planner_reply('{"action":"hotkey","keys":"ctrl+s"}')
    assert hotkey.steps[0].tool == "press_hotkey"

    scroll = parse_planner_reply('{"action":"scroll","direction":"up"}')
    assert scroll.steps[0].args["direction"] == "up"

    drag = parse_planner_reply(
        '{"action":"drag","x":100,"y":200,"end_x":300,"end_y":400}'
    )
    assert drag.steps[0].args["start_x"] == 100
    assert drag.steps[0].args["end_y"] == 400

    done = parse_planner_reply('{"action":"done","reason":"finished"}')
    assert done.kind == "done"

    ask = parse_planner_reply(
        '{"action":"ask_user","question":"Save or discard?","options":["save","discard"]}'
    )
    assert ask.kind == "needs_user"
    assert ask.options == ("save", "discard")

    assert parse_planner_reply("no json here").kind == "failed"
    assert parse_planner_reply('{"action":"teleport"}').kind == "failed"


def test_chat_planner_sends_screenshot_and_parses_reply() -> None:
    seen: list[list[dict[str, Any]]] = []

    def complete(messages: list[dict[str, Any]]) -> str:
        seen.append(messages)
        return '{"action":"hotkey","keys":"ctrl+s","reason":"save"}'

    planner = ChatCompletionsPlanner(complete, _capture)  # type: ignore[arg-type]
    decision = planner.decide("save the drawing", [], None)

    assert decision.steps[0].tool == "press_hotkey"
    content = seen[0][0]["content"]
    assert content[0]["type"] == "text"
    assert "save the drawing" in content[0]["text"]
    assert content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")


def test_chat_planner_reports_provider_failure() -> None:
    def complete(_messages: list[dict[str, Any]]) -> str:
        raise RuntimeError("429 rate limit")

    decision = ChatCompletionsPlanner(complete, _capture).decide("draw", [], None)  # type: ignore[arg-type]
    assert decision.kind == "needs_user"
    assert "429 rate limit" in decision.summary


def test_cu_planner_includes_memory_context() -> None:
    provider = FakeProvider(ComputerUseResult(action="wait", intent="Look", is_complete=True))
    planner = ComputerUsePlanner(
        provider,  # type: ignore[arg-type]
        _capture,
        context_fn=lambda goal: f"preference for {goal}: dark mode",
    )
    planner.decide("open paint", [], None)
    prompt = provider.calls[0]["prompt"]
    assert "MEMORY CONTEXT" in prompt
    assert "preference for open paint: dark mode" in prompt


def test_chat_planner_includes_memory_context() -> None:
    seen: list[list[dict[str, Any]]] = []

    def complete(messages: list[dict[str, Any]]) -> str:
        seen.append(messages)
        return '{"action":"done"}'

    planner = ChatCompletionsPlanner(
        complete,
        _capture,  # type: ignore[arg-type]
        context_fn=lambda _goal: "user always saves with Ctrl+S",
    )
    planner.decide("save the drawing", [], None)
    assert "user always saves with Ctrl+S" in seen[0][0]["content"][0]["text"]
