"""Tests for the Computer Use planner adapter."""

from __future__ import annotations

import base64
import io
import json
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

from PIL import Image

from fifi.core.cu_planner import (
    ChatCompletionsPlanner,
    ComputerUsePlanner,
    parse_planner_reply,
)
from fifi.core.task_loop import ActionStep, StepEvidence
from fifi.providers import computer_use_gemini as computer_use_module
from fifi.providers.computer_use_gemini import (
    ComputerUseResult,
    GeminiComputerUseProvider,
    execute_computer_use_action,
)


class FakeProvider:
    def __init__(
        self,
        result: ComputerUseResult | Exception,
        *,
        auto_confidence: bool = True,
    ) -> None:
        self.result = result
        self.auto_confidence = auto_confidence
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
        if self.auto_confidence and self.result.intent_confidence is None:
            return replace(
                self.result,
                intent_confidence=95,
                understood_intent="Complete the requested test task.",
            )
        return self.result


def _capture() -> SimpleNamespace:
    return SimpleNamespace(jpeg_bytes=b"\xff\xd8screen", width=1920, height=1080)


class _FakeLiveSocket:
    def __init__(self, packets: list[dict[str, Any]]) -> None:
        self.packets = iter(packets)
        self.sent: list[str] = []

    def __enter__(self) -> _FakeLiveSocket:
        return self

    def __exit__(self, *_args: Any) -> None:
        return None

    def send(self, message: str) -> None:
        self.sent.append(message)

    def recv(self, *, timeout: float) -> str:
        assert timeout > 0
        return json.dumps(next(self.packets))


def _valid_jpeg() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (4, 4), "white").save(buffer, format="JPEG")
    return buffer.getvalue()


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


def test_task_prompt_authorizes_explicit_navigation_without_reconfirmation() -> None:
    prompt = ComputerUsePlanner._build_prompt("Open Gmail Chat", [], None)

    assert "explicit task authorizes ordinary navigation" in prompt
    assert "Do not ask again for permission to open or inspect a named destination" in prompt
    assert "Ask only for a genuinely missing user choice, authentication" in prompt
    assert "unless the task or user's answer explicitly names one visible option" in prompt
    assert "choose only the exact named option; ask_user if it is absent or ambiguous" in prompt


def test_planner_grounds_explicitly_named_profile_when_model_asks_where_it_is() -> None:
    planner = ComputerUsePlanner(
        FakeProvider(
            ComputerUseResult(
                action="ask_user",
                intent="Open the selected profile",
                question=(
                    "I see the profile picker but cannot spot the 'Aravind' profile tile. "
                    "Please confirm its location."
                ),
            )
        ),
        _capture,  # type: ignore[arg-type]
        foreground_fn=lambda: "chrome",
    )

    decision = planner.decide(
        "Open the Chrome profile tile labeled Aravind and navigate to Gmail Chat",
        [],
        None,
    )

    assert decision.kind == "steps"
    assert decision.steps[0].tool == "click_screen"
    assert decision.steps[0].args["label"] == "Aravind"
    assert decision.steps[0].required_foreground == "chrome"


def test_planner_keeps_asking_when_named_option_is_not_in_the_goal() -> None:
    planner = ComputerUsePlanner(
        FakeProvider(
            ComputerUseResult(
                action="ask_user",
                intent="Choose a Chrome profile",
                question="I cannot find the 'Aravind' profile tile. Where is it?",
            )
        ),
        _capture,  # type: ignore[arg-type]
    )

    decision = planner.decide("Open Gmail Chat", [], None)

    assert decision.kind == "needs_user"


def test_gmail_chat_completion_recovery_does_not_accept_inbox_as_chat() -> None:
    planner = ComputerUsePlanner(
        FakeProvider(
            ComputerUseResult(action="wait", intent="Chat is open", is_complete=True)
        ),
        _capture,  # type: ignore[arg-type]
        foreground_title_fn=lambda: "Inbox (1,595) - Gmail",
    )
    inspected = StepEvidence(ActionStep("inspect_screen"), ok=True, output="Fresh screen.")

    decision = planner.decide("Open Chat in Gmail", [inspected], None)

    assert decision.kind == "steps"
    assert decision.steps[0].tool == "click_screen"
    assert decision.steps[0].args["label"] == "Chat"


def test_gmail_inbox_grounds_chat_navigation_before_low_confidence_model_action() -> None:
    provider = FakeProvider(
        ComputerUseResult(
            action="key_press",
            intent="Open a new Gmail tab",
            key="win",
            text="Google Chrome",
            intent_confidence=30,
            understood_intent="Open a new tab for Gmail.",
        ),
        auto_confidence=False,
    )
    planner = ComputerUsePlanner(
        provider,
        _capture,  # type: ignore[arg-type]
        foreground_fn=lambda: "chrome",
        foreground_title_fn=lambda: "Inbox (1,595) - Gmail",
    )

    decision = planner.decide("Open Chat in Gmail", [], None)

    assert decision.kind == "steps"
    assert decision.steps[0].tool == "click_screen"
    assert decision.steps[0].args["label"] == "Chat"
    assert decision.steps[0].required_foreground == "chrome"
    assert provider.calls == []


def test_grounded_gmail_chat_click_requires_fresh_inspection_before_completion() -> None:
    planner = ComputerUsePlanner(
        FakeProvider(ComputerUseResult(action="wait", intent="Inspect current page")),
        _capture,  # type: ignore[arg-type]
        foreground_fn=lambda: "chrome",
        foreground_title_fn=lambda: "Invitation to Annual Alumni Meet - Gmail",
        gmail_chat_active_fn=lambda: True,
    )
    goal = "Open Chat in Gmail"
    clicked = StepEvidence(
        ActionStep("click_screen", {"label": "Chat"}),
        ok=True,
        output="Clicked 'Chat' (CUA UIA, visible change)",
    )

    check = planner.decide(goal, [clicked], None)
    inspected = StepEvidence(
        ActionStep("inspect_screen"),
        ok=True,
        output="Fresh screen inspection after the Chat navigation.",
    )
    completed = planner.decide(goal, [clicked, inspected], None)

    assert check.kind == "steps"
    assert check.steps[0].tool == "inspect_screen"
    assert completed.kind == "done"


def test_gmail_chat_active_content_prevents_redundant_sidebar_click() -> None:
    provider = FakeProvider(ComputerUseResult(action="wait", intent="Inspect page"))
    planner = ComputerUsePlanner(
        provider,
        _capture,  # type: ignore[arg-type]
        foreground_fn=lambda: "chrome",
        foreground_title_fn=lambda: "Gmail - Google Chrome",
        gmail_chat_active_fn=lambda: True,
    )

    decision = planner.decide("Open Chat in Gmail", [], None)

    assert decision.kind == "done"
    assert provider.calls == []


def test_gmail_chat_inbox_click_is_not_forced_when_page_state_is_unknown() -> None:
    provider = FakeProvider(ComputerUseResult(action="wait", intent="Inspect page"))
    planner = ComputerUsePlanner(
        provider,
        _capture,  # type: ignore[arg-type]
        foreground_fn=lambda: "chrome",
        foreground_title_fn=lambda: "Gmail - Google Chrome",
        gmail_chat_active_fn=lambda: None,
    )

    decision = planner.decide("Open Chat in Gmail", [], None)

    assert decision.kind == "steps"
    assert decision.steps[0].tool != "click_screen"
    assert len(provider.calls) == 1


def test_grounded_gmail_chat_click_without_visible_change_asks_before_retry() -> None:
    planner = ComputerUsePlanner(
        FakeProvider(ComputerUseResult(action="wait", intent="Inspect current page")),
        _capture,  # type: ignore[arg-type]
    )
    clicked = StepEvidence(
        ActionStep("click_screen", {"label": "Chat"}),
        ok=True,
        output="[WARN: Screen pixels look unchanged after click.]",
    )

    decision = planner.decide("Open Chat in Gmail", [clicked], None)

    assert decision.kind == "needs_user"
    assert decision.options == ("retry", "cancel")


def test_gmail_chat_completion_recovery_opens_named_site_from_other_window() -> None:
    planner = ComputerUsePlanner(
        FakeProvider(
            ComputerUseResult(action="wait", intent="Chat is open", is_complete=True)
        ),
        _capture,  # type: ignore[arg-type]
        foreground_title_fn=lambda: "GitHub Copilot",
        target_browser="chrome",
    )
    inspected = StepEvidence(ActionStep("inspect_screen"), ok=True, output="Fresh screen.")

    decision = planner.decide("Open Chat in Gmail", [inspected], None)

    assert decision.kind == "steps"
    assert decision.steps[0].tool == "browser_action"
    assert decision.steps[0].args == {
        "action": "open_url",
        "value": "https://mail.google.com",
    }


def test_gmail_chat_completion_recovery_waits_for_profile_choice() -> None:
    planner = ComputerUsePlanner(
        FakeProvider(
            ComputerUseResult(action="wait", intent="Chat is open", is_complete=True)
        ),
        _capture,  # type: ignore[arg-type]
        foreground_title_fn=lambda: "Who's using Chrome?",
    )
    inspected = StepEvidence(ActionStep("inspect_screen"), ok=True, output="Fresh screen.")

    decision = planner.decide("Open Chat in Gmail", [inspected], None)

    assert decision.kind == "needs_user"
    assert "profile or sign-in screen" in decision.question


def test_planner_refreshes_context_before_capturing_screen() -> None:
    events: list[str] = []
    provider = FakeProvider(
        ComputerUseResult(action="wait", intent="Inspect current browser state")
    )

    def capture() -> SimpleNamespace:
        events.append("capture")
        return _capture()

    def context(_goal: str) -> str:
        events.append("context")
        return "LIVE BROWSER STATE: profile chooser is visible"

    planner = ComputerUsePlanner(
        provider,  # type: ignore[arg-type]
        capture,
        context_fn=context,
    )

    planner.decide("continue in the browser", [], None)

    assert events == ["context", "capture"]
    assert "profile chooser is visible" in provider.calls[0]["prompt"]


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

    planner = ComputerUsePlanner(
        FakeProvider(
            ComputerUseResult(
                action="key_press",
                intent="Open Chrome",
                key="win",
                text="Google Chrome",
            )
        ),
        _capture,  # type: ignore[arg-type]
    )
    decision = planner.decide("open Chrome", [], None)
    assert decision.steps[0].tool == "window_control"
    assert decision.steps[0].args == {"action": "open", "app_name": "Google Chrome"}


def test_completion_and_safety_states() -> None:
    planner = ComputerUsePlanner(
        FakeProvider(ComputerUseResult(action="wait", intent="All done", is_complete=True)),
        _capture,  # type: ignore[arg-type]
    )
    first_decision = planner.decide("finish", [], None)
    assert first_decision.kind == "steps"
    assert first_decision.steps[0].tool == "inspect_screen"
    inspected = StepEvidence(
        ActionStep("inspect_screen"),
        ok=True,
        output="Fresh screen captured.",
    )
    assert planner.decide("finish", [inspected], None).kind == "done"

    action = StepEvidence(
        ActionStep("browser_action", {"action": "open_url"}),
        ok=True,
        output="Gmail Inbox loaded.",
    )
    after_action = planner.decide("Open Gmail Chat", [inspected, action], None)
    assert after_action.kind == "steps"
    assert after_action.steps[0].tool == "inspect_screen"
    assert after_action.steps[0].expect == "current screen inspected after the latest action"
    fresh_inspection = StepEvidence(
        ActionStep("inspect_screen"),
        ok=True,
        output="Gmail Inbox still visible.",
    )
    assert (
        planner.decide("Open Gmail Chat", [inspected, action, fresh_inspection], None).kind
        == "done"
    )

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


def test_planner_asks_before_action_when_intent_confidence_is_low() -> None:
    planner = ComputerUsePlanner(
        FakeProvider(
            ComputerUseResult(
                action="mouse_click",
                intent="Click Chat",
                x_norm=0.1,
                y_norm=0.2,
                intent_confidence=55,
                understood_intent="Open a chat",
                clarification_question="Do you mean Gmail Chat or the Chat app?",
            )
        ),
        _capture,
    )  # type: ignore[arg-type]

    decision = planner.decide("chat", [], None)

    assert decision.kind == "needs_user"
    assert decision.question == "Do you mean Gmail Chat or the Chat app?"
    assert "haven't acted" in decision.summary


def test_planner_fails_closed_when_intent_confidence_is_missing() -> None:
    planner = ComputerUsePlanner(
        FakeProvider(
            ComputerUseResult(
                action="mouse_click",
                intent="Click Chat",
                x_norm=0.1,
                y_norm=0.2,
            ),
            auto_confidence=False,
        ),
        _capture,
    )  # type: ignore[arg-type]

    decision = planner.decide("chat", [], None)

    assert decision.kind == "needs_user"
    assert "haven't acted" in decision.summary


def test_planner_turns_visible_user_choice_into_question() -> None:
    planner = ComputerUsePlanner(
        FakeProvider(
            ComputerUseResult(
                action="ask_user",
                intent="Several browser profiles are visible.",
                question="Which profile should I use?",
                options=("Work", "Personal"),
            )
        ),
        _capture,  # type: ignore[arg-type]
    )

    decision = planner.decide("open Gmail", [], None)

    assert decision.kind == "needs_user"
    assert decision.question == "Which profile should I use?"
    assert decision.options == ("Work", "Personal")


def test_provider_failure_pauses_instead_of_looping() -> None:
    planner = ComputerUsePlanner(
        FakeProvider(RuntimeError("429 rate limit")),
        _capture,  # type: ignore[arg-type]
    )
    decision = planner.decide("draw", [], None)
    assert decision.kind == "needs_user"
    assert "429 rate limit" in decision.summary


def test_gmail_task_focuses_browser_before_planning() -> None:
    provider = FakeProvider(
        ComputerUseResult(action="mouse_click", intent="Click Chat", x_norm=0.1, y_norm=0.2)
    )
    foreground = ["github.exe"]
    planner = ComputerUsePlanner(
        provider,  # type: ignore[arg-type]
        _capture,
        foreground_fn=lambda: foreground[0],
        target_browser="chrome",
    )

    decision = planner.decide("Navigate to Chat in Gmail", [], None)

    assert decision.kind == "steps"
    assert decision.steps[0].tool == "window_control"
    assert decision.steps[0].args == {"action": "open", "app_name": "chrome"}
    assert provider.calls == []


def test_gmail_task_rechecks_browser_focus_after_planning() -> None:
    foreground = ["chrome.exe"]

    class _FocusChangingProvider(FakeProvider):
        def plan_action(
            self,
            screenshot: bytes,
            user_prompt: str,
            viewport_width: int,
            viewport_height: int,
            *,
            previous_actions: list[ComputerUseResult] | None = None,
        ) -> ComputerUseResult:
            result = super().plan_action(
                screenshot,
                user_prompt,
                viewport_width,
                viewport_height,
                previous_actions=previous_actions,
            )
            foreground[0] = "github.exe"
            return result

    provider = _FocusChangingProvider(
        ComputerUseResult(action="wait", intent="Chat is open", is_complete=True)
    )
    planner = ComputerUsePlanner(
        provider,  # type: ignore[arg-type]
        _capture,
        foreground_fn=lambda: foreground[0],
        target_browser="chrome",
    )

    decision = planner.decide("Navigate to Chat in Gmail", [], None)

    assert decision.kind == "steps"
    assert decision.steps[0].tool == "window_control"
    assert decision.steps[0].args == {"action": "open", "app_name": "chrome"}
    assert len(provider.calls) == 1


def test_gmail_click_step_requires_target_browser_foreground() -> None:
    planner = ComputerUsePlanner(
        FakeProvider(
            ComputerUseResult(
                action="mouse_click",
                intent="Click Chat",
                x_norm=0.1,
                y_norm=0.2,
            )
        ),
        _capture,  # type: ignore[arg-type]
        foreground_fn=lambda: "chrome.exe",
        target_browser="chrome",
    )

    decision = planner.decide("Navigate to Chat in Gmail", [], None)

    assert decision.steps[0].tool == "click_screen"
    assert decision.steps[0].required_foreground == "chrome"


def test_computer_use_provider_uses_live_websocket_function_call(
    monkeypatch: Any,
) -> None:
    jpeg = _valid_jpeg()
    socket = _FakeLiveSocket(
        [
            {"setupComplete": {}},
            {
                "toolCall": {
                    "functionCalls": [
                        {
                            "id": "call-1",
                            "name": "plan_action",
                            "args": {
                                "action": "click_at",
                                "intent": "Click Chat",
                                "intent_confidence": 96,
                                "understood_intent": "Navigate to Gmail Chat.",
                                "clarification_question": "",
                                "x": 60,
                                "y": 260,
                            },
                        }
                    ]
                }
            },
        ]
    )
    connect_args: list[tuple[str, float]] = []

    def connect(api_key: str, timeout: float) -> _FakeLiveSocket:
        connect_args.append((api_key, timeout))
        return socket

    monkeypatch.setattr(computer_use_module, "_connect_live_websocket", connect)
    provider = GeminiComputerUseProvider(api_key="test-key", model="gemini-4-live")

    result = provider.plan_action(jpeg, "Navigate to Chat in Gmail", 1920, 1080)

    assert connect_args == [("test-key", 30.0)]
    assert result.action == "mouse_click"
    assert result.intent == "Click Chat"
    assert result.intent_confidence == 96
    assert result.understood_intent == "Navigate to Gmail Chat."
    assert result.x_norm == 0.06
    assert result.y_norm == 0.26
    setup = json.loads(socket.sent[0])["setup"]
    assert setup["model"] == "models/gemini-4-live"
    assert setup["generationConfig"]["responseModalities"] == ["AUDIO"]
    assert setup["tools"][0]["functionDeclarations"][0]["name"] == "plan_action"
    video = json.loads(socket.sent[1])["realtimeInput"]["video"]
    assert video["mimeType"] == "image/jpeg"
    assert base64.b64decode(video["data"])
    assert "Navigate to Chat in Gmail" in json.loads(socket.sent[2])["realtimeInput"]["text"]
    assert json.loads(socket.sent[3])["toolResponse"]["functionResponses"][0]["id"] == "call-1"


def test_provider_maps_ask_user_with_visible_options(
    monkeypatch: Any,
) -> None:
    socket = _FakeLiveSocket(
        [
            {"setupComplete": {}},
            {
                "toolCall": {
                    "functionCalls": [
                        {
                            "id": "choice-1",
                            "name": "plan_action",
                            "args": {
                                "action": "ask_user",
                                "intent": "A profile choice is required.",
                                "intent_confidence": 45,
                                "understood_intent": "Open Gmail.",
                                "clarification_question": "Which profile should I use?",
                                "question": "Which profile should I use?",
                                "options": ["Work", "Personal"],
                            },
                        }
                    ]
                }
            },
        ]
    )
    monkeypatch.setattr(
        computer_use_module,
        "_connect_live_websocket",
        lambda _api_key, _timeout: socket,
    )
    provider = GeminiComputerUseProvider(api_key="test-key", model="gemini-4-live")

    result = provider.plan_action(_valid_jpeg(), "Open Gmail", 1920, 1080)

    assert result.action == "ask_user"
    assert result.question == "Which profile should I use?"
    assert result.options == ("Work", "Personal")
    setup = json.loads(socket.sent[0])["setup"]
    declaration = setup["tools"][0]["functionDeclarations"][0]
    assert "ask_user" in declaration["parameters"]["properties"]["action"]["enum"]


def test_computer_use_provider_rejects_live_turn_without_action(
    monkeypatch: Any,
) -> None:
    socket = _FakeLiveSocket(
        [
            {"setupComplete": {}},
            {"serverContent": {"turnComplete": True}},
        ]
    )
    monkeypatch.setattr(
        computer_use_module,
        "_connect_live_websocket",
        lambda _api_key, _timeout: socket,
    )
    provider = GeminiComputerUseProvider(api_key="test-key", model="gemini-4-live")

    try:
        provider.plan_action(_valid_jpeg(), "Navigate to Chat", 1920, 1080)
    except RuntimeError as exc:
        assert "without calling plan_action" in str(exc)
    else:
        raise AssertionError("A text-only completion must not count as a planned action.")


def test_open_app_action_uses_app_launcher(monkeypatch: Any) -> None:
    import sys

    opened: list[str] = []
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        "fifi.tools.apps.open_desktop_app",
        lambda app_name: opened.append(app_name) or f"Switched to {app_name}.",
    )

    result = execute_computer_use_action(
        ComputerUseResult(
            action="key_press",
            intent="Open Chrome",
            key="win",
            text="Google Chrome",
        ),
        viewport_width=1920,
        viewport_height=1080,
    )

    assert result == {"success": True, "error": None}
    assert opened == ["Google Chrome"]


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
    confidence = '"intent_confidence":95,"understood_intent":"Compose an email"'
    click = parse_planner_reply(
        '{"action":"click","x":500,"y":250,"reason":"Compose",' + confidence + "}"
    )
    assert click.steps[0].tool == "click_screen"
    assert click.steps[0].args["x"] == 500
    assert click.steps[0].args["y"] == 250

    typed = parse_planner_reply(
        '{"action":"type","text":"hello",' + confidence + "}"
    )
    assert typed.steps[0].tool == "type_text"
    assert typed.steps[0].args["text"] == "hello"

    hotkey = parse_planner_reply(
        '{"action":"hotkey","keys":"ctrl+s",' + confidence + "}"
    )
    assert hotkey.steps[0].tool == "press_hotkey"

    scroll = parse_planner_reply(
        '{"action":"scroll","direction":"up",' + confidence + "}"
    )
    assert scroll.steps[0].args["direction"] == "up"

    drag = parse_planner_reply(
        '{"action":"drag","x":100,"y":200,"end_x":300,"end_y":400,'
        + confidence
        + "}"
    )
    assert drag.steps[0].args["start_x"] == 100
    assert drag.steps[0].args["end_y"] == 400

    done = parse_planner_reply(
        '{"action":"done","reason":"finished",' + confidence + "}"
    )
    assert done.kind == "done"

    ask = parse_planner_reply(
        '{"action":"ask_user","question":"Save or discard?","options":["save","discard"]}'
    )
    assert ask.kind == "needs_user"
    assert ask.options == ("save", "discard")

    assert parse_planner_reply("no json here").kind == "failed"
    assert parse_planner_reply('{"action":"teleport"}').kind == "failed"


def test_chat_planner_fails_closed_when_intent_confidence_is_missing() -> None:
    decision = parse_planner_reply(
        '{"action":"click","x":200,"y":300,"reason":"Chat"}',
        goal="chat",
    )

    assert decision.kind == "needs_user"
    assert "chat" in decision.question
    assert decision.steps == ()


def test_chat_planner_sends_screenshot_and_parses_reply() -> None:
    seen: list[list[dict[str, Any]]] = []

    def complete(messages: list[dict[str, Any]]) -> str:
        seen.append(messages)
        return (
            '{"action":"hotkey","keys":"ctrl+s","reason":"save",'
            '"intent_confidence":95,"understood_intent":"Save the drawing"}'
        )

    planner = ChatCompletionsPlanner(complete, _capture)  # type: ignore[arg-type]
    decision = planner.decide("save the drawing", [], None)

    assert decision.steps[0].tool == "press_hotkey"
    content = seen[0][0]["content"]
    assert content[0]["type"] == "text"
    assert "save the drawing" in content[0]["text"]
    assert '"intent_confidence":0-100' in content[0]["text"]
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
