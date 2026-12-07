"""Tests for Gemini Live interruption synthesis, quiet stop/follow-up, and wake/math fixes."""

from __future__ import annotations

import time
from pathlib import Path

from fifi.config import FifiConfig
from fifi.core.app import FifiDesktopApp
from fifi.core.notes import NoteManager
from fifi.core.responder import FifiResponder, _parse_spoken_math
from fifi.core.skills import SkillKnowledgeStore
from fifi.events import AgentState, BargeInEvent, ResponseEvent, StateChangedEvent
from fifi.providers.base import ChatMessage, LLMResponse, ToolCall, ToolDefinition
from fifi.providers.wake_phrase import strip_wake_wrappers
from fifi.tools.desktop_harness import (
    compute_expected_math,
    is_calculator_continuation,
    tokenize_calculator_steps,
)
from fifi.tools.screen import ScreenAwarenessEngine, ScreenElement


def test_strip_wake_wrappers_preserves_questions_about_fifi() -> None:
    assert strip_wake_wrappers("Are you Fifi?") == "Are you Fifi?"
    assert strip_wake_wrappers("Who is Fifi?") == "Who is Fifi?"
    assert strip_wake_wrappers("Tell me about Fifi") == "Tell me about Fifi"
    # Vocatives (trailing comma or imperative command) still strip cleanly.
    assert strip_wake_wrappers("Open YouTube Fifi.") == "Open YouTube"
    assert strip_wake_wrappers("Are you there, Fifi?") == "Are you there"
    assert (
        strip_wake_wrappers("Fifi, Open Calculator and do five times five.")
        == "Open Calculator and do five times five"
    )


def test_gemini_live_interruption_context_truncates_unspoken_and_synthesizes(
    tmp_path: Path,
) -> None:
    captured_calls: list[list[ChatMessage]] = []

    class _CapturingLLM:
        model_name = "gemma4:e2b"

        def __init__(self) -> None:
            self._replies = [
                "First benefit is privacy. Second is zero API cost. Third is speed.",
                "Focusing on cost: running locally costs zero API fees once cached.",
            ]

        def chat(
            self,
            messages: list[ChatMessage],
            tools: list[ToolDefinition] | None = None,
        ) -> LLMResponse:
            del tools
            captured_calls.append(messages)
            return LLMResponse(content=self._replies.pop(0), model=self.model_name)

    responder = FifiResponder(
        llm=_CapturingLLM(),
        notes=NoteManager(notes_dir=tmp_path / "notes"),
        skills=SkillKnowledgeStore(user_dir=tmp_path / "skills"),
    )
    first = responder.answer("Explain three benefits of local models")
    assert "Third is speed" in first.reply

    # Simulate user interrupting right after only the first sentence was spoken aloud.
    responder.mark_last_reply_interrupted(
        prior_prompt="Explain three benefits of local models",
        spoken_so_far="First benefit is privacy.",
        unspoken_tail="Second is zero API cost. Third is speed.",
    )
    second = responder.answer("Wait, skip privacy and explain only cost")
    assert "zero API fees" in second.reply

    msgs = captured_calls[-1]
    sys_prompt = msgs[0].content
    assert "LIVE INTERRUPTION CONTEXT:" in sys_prompt
    assert "Explain three benefits of local models" in sys_prompt
    assert "First benefit is privacy." in sys_prompt
    # History must reflect only what was spoken aloud, not unspoken sentences.
    assistant_hist = [m.content for m in msgs if m.role == "assistant"][-1]
    assert assistant_hist == "First benefit is privacy. [interrupted by user]"
    assert "Third is speed" not in assistant_hist


def test_app_quiet_stop_and_barge_in_publishes_only_spoken_prefix(tmp_path: Path) -> None:
    cfg = FifiConfig(memory_path=tmp_path / "mem.json")
    cfg.tts.enabled = False
    app = FifiDesktopApp(cfg)

    responses: list[ResponseEvent] = []
    states: list[StateChangedEvent] = []
    app._bus.subscribe(ResponseEvent, responses.append)
    app._bus.subscribe(StateChangedEvent, states.append)

    # Simulate active mid-speech state when user interrupts with "Wait"
    with app._barge_lock:
        app._active_reply_prompt = "Explain black holes"
        app._active_spoken_parts = ["Black holes form from collapsed stars."]
        app._interrupted_tail = ["Nothing escapes the event horizon."]

    app._handle_barge_in(BargeInEvent(rms=0.06))
    app._process_prompt("wait", seq=1)

    # "Wait" stops silently without emitting a fake "Paused." response bubble!
    assert responses == []
    assert any(
        s.state == AgentState.IDLE and s.detail == "Stopped — go ahead" for s in states
    )
    # Interruption context + tail remain preserved for either follow-up or "continue".
    assert app._responder._pending_interruption is not None
    assert (
        app._responder._pending_interruption["spoken_so_far"]
        == "Black holes form from collapsed stars."
    )
    assert app._interrupted_tail == ["Nothing escapes the event horizon."]


def test_correction_math_clause_ignores_earlier_noise_numbers(tmp_path: Path) -> None:
    calc_calls: list[tuple[str, str]] = []
    screen = ScreenAwarenessEngine(
        fg_fn=lambda: (202, "Calculator", "applicationframehost.exe", (0, 0, 400, 600)),
        windows_fn=lambda _o, _l: ["Calculator"],
        uia_fn=lambda _h: [
            ScreenElement(index=1, name="Display is 25", role="Text", source="uia")
        ],
    )
    screen.refresh_now(force_uia=True)
    screen.run_calculator_expression = (  # type: ignore[method-assign]
        lambda ks, de, _ao: (calc_calls.append((ks, de)) or f"Result is {de}.")
    )

    class _NoOpLLM:
        model_name = "gemma4:e2b"

        def chat(
            self,
            messages: list[ChatMessage],
            tools: list[ToolDefinition] | None = None,
        ) -> LLMResponse:
            del messages, tools
            return LLMResponse(content="ok", model=self.model_name)

    resp = FifiResponder(
        llm=_NoOpLLM(),
        screen=screen,
        notes=NoteManager(notes_dir=tmp_path / "notes"),
        skills=SkillKnowledgeStore(user_dir=tmp_path / "skills"),
    )
    # Even if an earlier clause says "wrong fifty", the cue clause "show me six times six" wins!
    res = resp.answer("Wrong fifty, I asked you to show me six times six.")
    assert res.model == "local-app"
    assert calc_calls[-1] == ("6*6=", "6 * 6")


def test_calculator_reuse_sqrt_and_scientific_verification(
    monkeypatch: object, tmp_path: Path
) -> None:
    assert _parse_spoken_math("what is the square root of four") == ("sqrt(4)", "sqrt(4)")
    assert _parse_spoken_math("cube root of 27") == ("cbrt(27)", "cbrt(27)")
    assert _parse_spoken_math("four squared") == ("sq(4)", "sq(4)")
    assert tokenize_calculator_steps("sqrt(4)") == ["4", "sqrt"]
    assert tokenize_calculator_steps("cbrt(27)") == ["2", "7", "cbrt"]
    assert compute_expected_math("sqrt(4)") == "2"
    assert compute_expected_math("cbrt(27)") == "3"
    assert compute_expected_math("sq(4)") == "16"
    assert compute_expected_math("2^3=") == "8"

    clicks: list[tuple[int, int]] = []
    opener_calls: list[str] = []
    calc_elements = [
        ScreenElement(index=1, name="Clear", role="Button", center_x=10, center_y=10, source="uia"),
        ScreenElement(index=2, name="Four", role="Button", center_x=40, center_y=40, source="uia"),
        ScreenElement(
            index=3, name="Square root", role="Button", center_x=70, center_y=40, source="uia"
        ),
        ScreenElement(
            index=4, name="Display is 2", role="Text", center_x=10, center_y=5, source="uia"
        ),
    ]
    screen = ScreenAwarenessEngine(
        fg_fn=lambda: (202, "Calculator", "applicationframehost.exe", (0, 0, 400, 600)),
        windows_fn=lambda _o, _l: ["Calculator"],
        uia_fn=lambda _h: calc_elements,
    )
    monkeypatch.setattr(  # type: ignore[attr-defined]
        "fifi.tools.screen.click_screen_point",
        lambda x, y: (clicks.append((x, y)) or True),
    )
    monkeypatch.setattr(  # type: ignore[attr-defined]
        "fifi.tools.screen.focus_window_by_name",
        lambda _n: 202,
    )
    monkeypatch.setattr("fifi.tools.screen.send_hotkey", lambda _vk: True)  # type: ignore[attr-defined]

    out = screen.run_calculator_expression(
        "sqrt(4)", "sqrt(4)", lambda name: opener_calls.append(name) or f"Opened {name}."
    )
    assert opener_calls == []  # Reuses existing open Calculator without launching a second one!
    assert "Using Calculator" in out
    assert "result is 2" in out
    assert clicks == [(10, 10), (40, 40), (70, 40)]

    # Verification catches stale Display=4 when sqrt(4) should equal 2.
    calc_elements[-1] = ScreenElement(
        index=4, name="Display is 4", role="Text", center_x=10, center_y=5, source="uia"
    )
    bad = screen.run_calculator_expression("sqrt(4)", "sqrt(4)", lambda _n: "Opened.")
    assert "instead of 2" in bad
    del tmp_path


def test_deep_brain_escalation_web_fallback_and_live_spoken_fillers(tmp_path: Path) -> None:
    screen = ScreenAwarenessEngine(
        fg_fn=lambda: (202, "Calculator", "applicationframehost.exe", (0, 0, 400, 600)),
        windows_fn=lambda _o, _l: ["Calculator"],
        uia_fn=lambda _h: [
            ScreenElement(index=1, name="Square root", role="Button", source="uia"),
            ScreenElement(index=2, name="Display is 4", role="Text", source="uia"),
        ],
    )
    calc_calls: list[tuple[str, str]] = []
    screen.run_calculator_expression = (  # type: ignore[method-assign]
        lambda ks, de, _ao: (
            calc_calls.append((ks, de)) or f"Using Calculator, result of {de} is 2."
        )
    )

    class _FakeBrowser:
        def __init__(self) -> None:
            self.opened: list[str] = []

        def open_browser(self, target: str = "") -> str:
            self.opened.append(target)
            return f"Opened {target}."

        def is_running(self) -> bool:
            return False

        def capture_screen_context(self) -> dict[str, object]:
            return {"url": "", "title": "", "tabs": [], "elements": [], "snippet": ""}

    class _FastUncertainLLM:
        model_name = "gemma4:e2b"

        def chat(
            self,
            messages: list[ChatMessage],
            tools: list[ToolDefinition] | None = None,
        ) -> LLMResponse:
            del messages, tools
            time.sleep(0.08)
            return LLMResponse(content="I'm not sure what you mean.", model=self.model_name)

    class _DeepSmartLLM:
        model_name = "gemma4:e2b"

        def __init__(self) -> None:
            self.calls = 0

        def chat(
            self,
            messages: list[ChatMessage],
            tools: list[ToolDefinition] | None = None,
        ) -> LLMResponse:
            del messages, tools
            self.calls += 1
            time.sleep(0.08)
            if self.calls == 1:
                return LLMResponse(
                    content="",
                    tool_calls=[
                        ToolCall(id="d1", name="desktop_calc", arguments={"expression": "sqrt(4)"})
                    ],
                    model=self.model_name,
                )
            return LLMResponse(
                content="Done, Calculator now shows the square root of 4 is 2.",
                model=self.model_name,
            )

    browser = _FakeBrowser()
    resp = FifiResponder(
        llm=_FastUncertainLLM(),
        deep_llm=_DeepSmartLLM(),
        browser=browser,  # type: ignore[arg-type]
        screen=screen,
        notes=NoteManager(notes_dir=tmp_path / "notes"),
        skills=SkillKnowledgeStore(user_dir=tmp_path / "skills"),
        app_opener=lambda app: f"I couldn't find '{app}' installed on this computer.",
        progress_filler_delay_sec=0.03,
    )

    # 1. Missing desktop translator smoothly opens Google Translate in Chrome!
    tr_res = resp.answer("open the translator")
    assert tr_res.model == "local-browser"
    assert browser.opened == ["https://translate.google.com"]

    # 2. Ambiguous/garbled fix-up triggers human spoken progress fillers + deep brain tool fix!
    chunks = list(resp.answer_stream("do this pad hold for me now and fix it"))
    assert len(chunks) >= 2
    assert any(
        "screen" in c.lower() or "gemma" in c.lower() or "figure" in c.lower()
        for c in chunks[:-1]
    )
    assert "2" in chunks[-1]
    assert ("sqrt(4)", "sqrt(4)") in calc_calls


def test_app_quiet_stop_accepts_said_stop_prefix(tmp_path: Path) -> None:
    cfg = FifiConfig(memory_path=tmp_path / "mem.json")
    cfg.tts.enabled = False
    app = FifiDesktopApp(cfg)
    responses: list[ResponseEvent] = []
    states: list[StateChangedEvent] = []
    app._bus.subscribe(ResponseEvent, responses.append)
    app._bus.subscribe(StateChangedEvent, states.append)

    app._process_prompt("said stop.", seq=1)
    assert responses == []
    assert any(s.state == AgentState.IDLE and s.detail == "Stopped — go ahead" for s in states)


def test_stateful_calculator_skill_followup_and_no_mental_bypass(
    tmp_path: Path, monkeypatch: object
) -> None:
    import pytest

    mp = monkeypatch  # type: ignore[assignment]
    assert isinstance(mp, pytest.MonkeyPatch)

    # 1. calculator.md loads cleanly and fits alongside user_context inside max_chars=950.
    skills = SkillKnowledgeStore(user_dir=tmp_path / "skills")
    ctx = skills.select_prompt_context(
        "Add 11 to it",
        active_app="Calculator",
        open_windows=["Calculator"],
        max_chars=950,
    )
    assert "desktop_calc" in ctx
    assert "live display without clearing" in ctx.lower()

    # 2. Continuation detection & expected evaluation preserve live state without resetting.
    assert is_calculator_continuation("+11=") is True
    assert is_calculator_continuation("-5=") is True
    assert is_calculator_continuation("*2") is True
    assert is_calculator_continuation("sqrt") is True
    assert is_calculator_continuation("sqrt(121)") is False
    assert is_calculator_continuation("11+11=") is False
    assert compute_expected_math("+11=", base_value="11") == "22"
    assert compute_expected_math("sqrt", base_value="144") == "12"
    assert compute_expected_math("*3=", base_value="11") == "33"

    # 3. ScreenAwarenessEngine skips Clear button on stateful continuations.
    clicked_pts: list[tuple[int, int]] = []
    display_val = ["11"]

    def fake_click(x: int, y: int) -> bool:
        clicked_pts.append((x, y))
        if (x, y) == (10, 10):  # Clear button
            display_val[0] = "0"
        elif (x, y) == (50, 50):  # Equals button
            display_val[0] = "22"
        return True

    mp.setattr("fifi.tools.screen.focus_window_by_name", lambda _n: 202)
    mp.setattr("fifi.tools.screen.click_screen_point", fake_click)

    calc_elements = [
        ScreenElement(index=1, role="Text", name="Display is 11"),
        ScreenElement(index=2, role="Button", name="Clear", center_x=10, center_y=10),
        ScreenElement(index=3, role="Button", name="Plus", center_x=20, center_y=20),
        ScreenElement(index=4, role="Button", name="One", center_x=30, center_y=30),
        ScreenElement(index=5, role="Button", name="Equals", center_x=50, center_y=50),
    ]
    screen = ScreenAwarenessEngine(
        fg_fn=lambda: (202, "Calculator", "applicationframehost.exe", (0, 0, 400, 600)),
        windows_fn=lambda _o, _l: ["Calculator"],
        uia_fn=lambda _h: [
            ScreenElement(index=1, role="Text", name=f"Display is {display_val[0]}"),
            *calc_elements[1:],
        ],
    )
    cont_out = screen.run_calculator_expression("+11=", "+ 11", lambda _a: "Opened.")
    assert (10, 10) not in clicked_pts  # Clear MUST NOT be clicked on '+11='!
    assert "Continued from 11 on Calculator" in cont_out
    assert "result is 22" in cont_out

    # 4. Responder multi-turn flow + mental-math enforcement on open-ended follow-up.
    calls: list[tuple[str, str]] = []
    screen.run_calculator_expression = (  # type: ignore[method-assign]
        lambda ks, de, _ao: (
            calls.append((ks, de))
            or (
                "Using Calculator, pressed sqrt(121), and the result is 11."
                if "sqrt" in ks
                else (
                    "Continued from 11 on Calculator, pressed + 11, and the result is 22."
                    if ks == "+11="
                    else (
                        "Continued from 22 on Calculator, pressed * 2, and the result is 44."
                        if ks == "*2="
                        else "Continued from 44 on Calculator, pressed +10, and the result is 54."
                    )
                )
            )
        )
    )

    class _NudgeCheckedLLM:
        model_name = "gemma4:e2b"

        def __init__(self) -> None:
            self.step = 0
            self.prompts_seen: list[str] = []

        def chat(
            self,
            messages: list[ChatMessage],
            tools: list[ToolDefinition] | None = None,
        ) -> LLMResponse:
            del tools
            self.step += 1
            self.prompts_seen.append(messages[0].content)
            if self.step == 1:
                # Simulate model attempting mental math instead of desktop_calc.
                return LLMResponse(content="Adding 10 gives 54.", model=self.model_name)
            if self.step == 2:
                # After enforcement nudge, calls desktop_calc with '+10'.
                return LLMResponse(
                    content="",
                    tool_calls=[
                        ToolCall(id="c1", name="desktop_calc", arguments={"expression": "+10"})
                    ],
                    model=self.model_name,
                )
            return LLMResponse(content="Calculator shows 54.", model=self.model_name)

    llm = _NudgeCheckedLLM()
    screen.refresh_now()
    resp = FifiResponder(
        llm=llm,
        screen=screen,
        notes=NoteManager(notes_dir=tmp_path / "notes"),
        skills=skills,
    )
    r1 = resp.answer("Find the square root of 121")
    assert "11" in r1.reply
    r2 = resp.answer("Add 11 to it")
    assert "22" in r2.reply and calls[-1][0] == "+11="
    r3 = resp.answer("Double it")
    assert "44" in r3.reply and calls[-1][0] == "*2="
    r4 = resp.answer("Add two times five to that")
    assert "54" in r4.reply
    assert calls[-1][0] == "+10="
    assert any("Last Calculator action" in sys_txt for sys_txt in llm.prompts_seen)
    assert any("desktop_calc" in sys_txt for sys_txt in llm.prompts_seen)
