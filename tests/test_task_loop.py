"""Tests for the explicit plan/act/verify/re-plan task loop."""

from __future__ import annotations

import json
from typing import Any

import pytest

from fifi.core.task_loop import (
    ActionStep,
    PlannerDecision,
    StepEvidence,
    TaskLoop,
    TaskState,
)
from fifi.tools.fifi_harness import (
    FifiHarness,
    HarnessStepExecutor,
    HarnessToolOutcome,
    ViewportCapture,
)


def _steps(*steps: ActionStep) -> PlannerDecision:
    return PlannerDecision("steps", steps=tuple(steps))


class SimPaint:
    """Tiny stateful Paint simulation used by the end-to-end loop tests."""

    def __init__(self) -> None:
        self.open = False
        self.blank = True
        self.cleared = False
        self.components = 0
        self.saved = False
        self.closed = False
        self.reopened = False
        self.pending_save = False
        self.close_attempts = 0
        self.executed: list[ActionStep] = []


class SimPaintExecutor:
    def __init__(self, desktop: SimPaint) -> None:
        self.d = desktop

    def execute(self, step: ActionStep) -> StepEvidence:
        d = self.d
        d.executed.append(step)
        ok = True
        out = ""
        args = step.args
        if step.tool == "window_control" and args.get("action") == "open":
            if args.get("file"):
                d.reopened = True
                out = "Reopened the saved drawing."
            else:
                d.open = True
                out = "Opened Mspaint."
        elif step.tool == "press_hotkey" and args.get("keys") == "ctrl+n":
            d.blank = True
            d.cleared = True
            d.components = 0
            out = "Blank canvas."
        elif step.tool == "drag_screen":
            d.blank = False
            d.components += 1
            out = f"Drew component {d.components}."
        elif step.tool == "press_hotkey" and args.get("keys") == "ctrl+s":
            d.saved = True
            out = "Saved drawing."
        elif step.tool == "window_control" and args.get("action") == "close":
            d.close_attempts += 1
            if d.close_attempts == 1 and not args.get("force"):
                d.pending_save = True
                ok = False
                out = "mspaint is still open: save prompt."
            else:
                d.closed = True
                d.pending_save = False
                out = "Closed mspaint."
        return StepEvidence(step=step, ok=ok, output=out)


class SimPaintPlanner:
    """Goal-driven planner: decides from state, never from a fixed script."""

    def __init__(self, desktop: SimPaint) -> None:
        self.d = desktop
        self.decisions = 0

    def decide(
        self, goal: str, evidence: list[StepEvidence], user_answer: str | None
    ) -> PlannerDecision:
        self.decisions += 1
        d = self.d
        if user_answer is not None and "discard" in user_answer.lower():
            return _steps(
                ActionStep(
                    "window_control",
                    {"action": "close", "app_name": "mspaint", "force": True},
                    "paint closed",
                )
            )
        if d.pending_save:
            return PlannerDecision(
                "needs_user",
                summary="Paint is asking to save.",
                question="Save, discard, or cancel?",
                options=("save", "discard", "cancel"),
            )
        if not d.open:
            return _steps(
                ActionStep(
                    "window_control", {"action": "open", "app_name": "mspaint"}, "paint open"
                )
            )
        if not d.cleared:
            return _steps(ActionStep("press_hotkey", {"keys": "ctrl+n"}, "blank canvas"))
        if d.components < 2:
            return _steps(
                ActionStep("drag_screen", {"path": f"component-{d.components}"}, "drew")
            )
        if not d.saved:
            return _steps(ActionStep("press_hotkey", {"keys": "ctrl+s"}, "saved"))
        if not d.closed:
            return _steps(
                ActionStep(
                    "window_control", {"action": "close", "app_name": "mspaint"}, "closed"
                )
            )
        if not d.reopened:
            return _steps(
                ActionStep(
                    "window_control",
                    {"action": "open", "app_name": "mspaint", "file": "dog.png"},
                    "reopened",
                )
            )
        return PlannerDecision("done", summary="Dog drawn, saved, and reopened.")


def test_draw_save_reopen_end_to_end() -> None:
    desktop = SimPaint()
    loop = TaskLoop(SimPaintPlanner(desktop), SimPaintExecutor(desktop))
    paused = loop.run("draw a dog, save it, and reopen it")
    assert paused.state is TaskState.WAITING_FOR_USER
    assert paused.question == "Save, discard, or cancel?"

    final = loop.resume("discard")
    assert final.state is TaskState.DONE
    assert desktop.components == 2
    assert desktop.saved
    assert desktop.closed
    assert desktop.reopened
    # The failed close was never repeated with identical args before re-planning.
    closes = [
        s
        for s in desktop.executed
        if s.tool == "window_control" and s.args.get("action") == "close"
    ]
    assert len(closes) == 2
    assert closes[0].args != closes[1].args


class _AlwaysStepPlanner:
    def decide(
        self, goal: str, evidence: list[StepEvidence], user_answer: str | None
    ) -> PlannerDecision:
        return _steps(ActionStep("noop", {}))


class _OkExecutor:
    def execute(self, step: ActionStep) -> StepEvidence:
        return StepEvidence(step=step, ok=True, output="ok")


def test_budget_exhaustion_fails_cleanly() -> None:
    loop = TaskLoop(_AlwaysStepPlanner(), _OkExecutor(), max_steps=3)
    result = loop.run("never finishes")
    assert result.state is TaskState.FAILED
    assert "budget exhausted" in result.summary
    assert len(result.evidence) == 3


def test_repeated_successful_click_stops_before_clicking_again() -> None:
    click = ActionStep(
        "click_screen",
        {"x": 70, "y": 272, "label": "Click Chat"},
    )
    repeat_click = ActionStep(
        "click_screen",
        {"x": 70, "y": 272, "label": "Navigate to Chat"},
    )

    class _RepeatingClickPlanner:
        def decide(
            self, goal: str, evidence: list[StepEvidence], user_answer: str | None
        ) -> PlannerDecision:
            if evidence and evidence[-1].step.tool == "click_screen":
                return _steps(ActionStep("inspect_screen", {}), repeat_click)
            return _steps(click)

    class _CountingExecutor:
        def __init__(self) -> None:
            self.clicks = 0

        def execute(self, step: ActionStep) -> StepEvidence:
            if step.tool == "click_screen":
                self.clicks += 1
            return StepEvidence(step=step, ok=True, output="screen changed")

    executor = _CountingExecutor()
    result = TaskLoop(_RepeatingClickPlanner(), executor).run("navigate to Chat")

    assert result.state is TaskState.FAILED
    assert "repeated a successful click" in result.summary
    assert executor.clicks == 1


def test_repeated_ungrounded_click_pauses_for_user() -> None:
    first_click = ActionStep(
        "click_screen",
        {"x": 64, "y": 254, "label": "Click Chat in the sidebar"},
    )
    repeated_click = ActionStep(
        "click_screen",
        {"x": 64, "y": 254, "label": "Select Chat"},
    )

    class _RepeatingClickPlanner:
        def decide(
            self, goal: str, evidence: list[StepEvidence], user_answer: str | None
        ) -> PlannerDecision:
            return _steps(repeated_click if evidence else first_click)

    class _RefusingExecutor:
        def __init__(self) -> None:
            self.clicks = 0

        def execute(self, step: ActionStep) -> StepEvidence:
            self.clicks += 1
            return StepEvidence(
                step=step,
                ok=False,
                output=(
                    "[VERIFY: no semantic target match. No click was made. "
                    "Current controls: Back from sign in.]"
                ),
            )

    executor = _RefusingExecutor()
    result = TaskLoop(_RepeatingClickPlanner(), executor).run("navigate to Chat")

    assert result.state is TaskState.WAITING_FOR_USER
    assert "same target was requested again" in result.question
    assert executor.clicks == 1


def test_repeatable_stepper_clicks_advance_until_stall() -> None:
    from fifi.core.task_loop import is_repeatable_click_label

    assert is_repeatable_click_label("Forward 5s")
    assert is_repeatable_click_label("Back 5s")
    assert is_repeatable_click_label("Next Page")
    assert is_repeatable_click_label("Zoom +")
    assert not is_repeatable_click_label("Click Chat")
    assert not is_repeatable_click_label("Give Feedback")
    assert not is_repeatable_click_label("Sign Up")
    assert not is_repeatable_click_label("Fill")

    fwd = ActionStep("click_screen", {"x": 620, "y": 616, "label": "Forward 5s"})

    class _ScrubPlanner:
        def decide(
            self, goal: str, evidence: list[StepEvidence], user_answer: str | None
        ) -> PlannerDecision:
            if len(evidence) >= 4:
                return PlannerDecision("done", summary="Reached 00:20")
            return _steps(fwd)

    class _ProgressingExecutor:
        def __init__(self, stall_after: int = 99) -> None:
            self.clicks = 0
            self._stall_after = stall_after

        def execute(self, step: ActionStep) -> StepEvidence:
            self.clicks += 1
            if self.clicks >= self._stall_after:
                return StepEvidence(
                    step=step,
                    ok=True,
                    output="Clicked Forward 5s [WARN: no visual change]",
                )
            return StepEvidence(
                step=step,
                ok=True,
                output="Visual screen change detected (diff=1.5)",
            )

    ok_exec = _ProgressingExecutor()
    ok_res = TaskLoop(_ScrubPlanner(), ok_exec).run("scrub to 00:20")
    assert ok_res.state is TaskState.DONE
    assert ok_exec.clicks == 4

    stall_exec = _ProgressingExecutor(stall_after=2)
    stall_res = TaskLoop(_ScrubPlanner(), stall_exec).run("scrub past end")
    assert stall_res.state is TaskState.FAILED
    assert "repeated a successful click" in stall_res.summary
    assert stall_exec.clicks == 2


def test_repeated_ungrounded_clicks_pause_when_controls_stay_the_same() -> None:
    clicks = [
        ActionStep("click_screen", {"x": 114, "y": 314, "label": "Navigate to Gmail"}),
        ActionStep("click_screen", {"x": 70, "y": 650, "label": "Click Chat"}),
        ActionStep("click_screen", {"x": 70, "y": 254, "label": "Select Chat"}),
    ]

    class _ChangingCoordinatePlanner:
        def decide(
            self, goal: str, evidence: list[StepEvidence], user_answer: str | None
        ) -> PlannerDecision:
            return _steps(clicks[min(len(evidence), len(clicks) - 1)])

    class _UnmatchedControlsExecutor:
        def __init__(self) -> None:
            self.clicks = 0

        def execute(self, step: ActionStep) -> StepEvidence:
            self.clicks += 1
            return StepEvidence(
                step=step,
                ok=False,
                output=(
                    "[VERIFY: no semantic target match. No click was made. "
                    "Current controls: New tab; Search tabs; Close.]"
                ),
            )

    executor = _UnmatchedControlsExecutor()
    result = TaskLoop(_ChangingCoordinatePlanner(), executor).run("navigate to Chat")

    assert result.state is TaskState.WAITING_FOR_USER
    assert executor.clicks == 2


class _ChangingPlanner:
    def __init__(self) -> None:
        self.calls = 0

    def decide(
        self, goal: str, evidence: list[StepEvidence], user_answer: str | None
    ) -> PlannerDecision:
        self.calls += 1
        if evidence and not evidence[-1].ok:
            return _steps(ActionStep("retry-differently", {"attempt": 2}))
        if self.calls == 1:
            return _steps(ActionStep("flaky", {"attempt": 1}))
        return PlannerDecision("done", summary="Recovered.")


class _FlakyExecutor:
    def execute(self, step: ActionStep) -> StepEvidence:
        if step.tool == "flaky":
            return StepEvidence(step=step, ok=False, output="[WARN: missed]")
        return StepEvidence(step=step, ok=True, output="recovered")


def test_failure_triggers_replan_with_evidence() -> None:
    planner = _ChangingPlanner()
    loop = TaskLoop(planner, _FlakyExecutor())
    result = loop.run("recover from a failure")
    assert result.state is TaskState.DONE
    assert result.summary == "Recovered."
    assert planner.calls >= 3


def test_cancel_stops_the_loop() -> None:
    desktop = SimPaint()
    loop = TaskLoop(SimPaintPlanner(desktop), SimPaintExecutor(desktop))
    loop.run("draw")
    result = loop.cancel()
    assert result.state is TaskState.CANCELLED


def test_harness_step_executor_reports_truth() -> None:
    def capture() -> ViewportCapture:
        return ViewportCapture(
            jpeg_bytes=b"\xff\xd8\xff\xe0screen",
            origin_x=0,
            origin_y=0,
            width=1280,
            height=720,
        )

    harness = FifiHarness(
        capture_fn=capture,
        fg_fn=lambda: (1, "Desktop", "explorer.exe", (0, 0, 1280, 720)),
        windows_fn=lambda _own, _limit: ["Desktop"],
        uia_target_fn=lambda *_args: None,
        focus_label_fn=lambda: "",
    )
    executor = HarnessStepExecutor(harness)

    good = executor.execute(ActionStep("inspect_screen", {}))
    assert good.ok
    assert "VIEWPORT RIGHT NOW" in good.output
    assert "FOREGROUND" in good.world_summary

    bad = executor.execute(
        ActionStep("window_control", {"action": "close", "app_name": "definitely-not-an-app"})
    )
    assert not bad.ok
    assert "doesn't appear to be open" in bad.output


def test_harness_step_executor_refocuses_before_required_browser_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def capture() -> ViewportCapture:
        return ViewportCapture(
            jpeg_bytes=b"\xff\xd8\xff\xe0screen",
            origin_x=0,
            origin_y=0,
            width=1280,
            height=720,
        )

    harness = FifiHarness(
        capture_fn=capture,
        fg_fn=lambda: (1, "GitHub Copilot", "github.exe", (0, 0, 1280, 720)),
        windows_fn=lambda _own, _limit: ["GitHub Copilot"],
    )
    foreground = ["github.exe"]
    calls: list[str] = []
    clicked_in: list[str] = []

    def execute_tool(name: str, args: dict[str, object] | None = None) -> HarnessToolOutcome:
        calls.append(name)
        if name == "window_control":
            foreground[0] = "chrome.exe"
            return HarnessToolOutcome("[VERIFIED: chrome is in the foreground]")
        clicked_in.append(foreground[0])
        return HarnessToolOutcome("Clicked Chat.")

    monkeypatch.setattr(harness, "foreground_process_name", lambda: foreground[0])
    monkeypatch.setattr(harness, "execute_tool", execute_tool)
    monkeypatch.setattr(harness, "world_summary", lambda: f"FOREGROUND: {foreground[0]}")

    evidence = HarnessStepExecutor(harness).execute(
        ActionStep("click_screen", {"x": 70, "y": 250}, required_foreground="chrome")
    )

    assert evidence.ok
    assert calls == ["window_control", "click_screen"]
    assert clicked_in == ["chrome.exe"]


def test_harness_step_executor_skips_action_if_refocus_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def capture() -> ViewportCapture:
        return ViewportCapture(
            jpeg_bytes=b"\xff\xd8\xff\xe0screen",
            origin_x=0,
            origin_y=0,
            width=1280,
            height=720,
        )

    harness = FifiHarness(
        capture_fn=capture,
        fg_fn=lambda: (1, "GitHub Copilot", "github.exe", (0, 0, 1280, 720)),
        windows_fn=lambda _own, _limit: ["GitHub Copilot"],
    )
    calls: list[str] = []

    def execute_tool(name: str, args: dict[str, object] | None = None) -> HarnessToolOutcome:
        calls.append(name)
        return HarnessToolOutcome("Chrome is not in the foreground.")

    monkeypatch.setattr(harness, "foreground_process_name", lambda: "github.exe")
    monkeypatch.setattr(harness, "execute_tool", execute_tool)
    monkeypatch.setattr(harness, "world_summary", lambda: "FOREGROUND: github.exe")

    evidence = HarnessStepExecutor(harness).execute(
        ActionStep("click_screen", {"x": 70, "y": 250}, required_foreground="chrome")
    )

    assert not evidence.ok
    assert "action not executed" in evidence.output
    assert calls == ["window_control"]


def test_planner_decision_serializes_for_logging() -> None:
    decision = PlannerDecision(
        "steps", steps=(ActionStep("click_screen", {"x": 1, "y": 2}),), summary="go"
    )
    payload: Any = {
        "kind": decision.kind,
        "steps": [s.tool for s in decision.steps],
        "summary": decision.summary,
    }
    assert json.loads(json.dumps(payload))["steps"] == ["click_screen"]


def test_task_loop_inject_nudge_interrupts_batch_and_forwards_feedback() -> None:
    from fifi.core.cu_planner import _build_opencode_delta_prompt

    seen_answers: list[str | None] = []
    ran_tools: list[str] = []

    class _NudgeAwarePlanner:
        def decide(
            self, goal: str, evidence: list[StepEvidence], user_answer: str | None
        ) -> PlannerDecision:
            seen_answers.append(user_answer)
            if user_answer and "[LIVE OBSERVER FEEDBACK]" in user_answer:
                return PlannerDecision("done", summary="Adjusted from observer feedback")
            return _steps(
                ActionStep("click_screen", {"x": 100, "y": 100, "label": "Step 1"}),
                ActionStep("click_screen", {"x": 200, "y": 200, "label": "Stale Step 2"}),
            )

    loop_holder: list[TaskLoop] = []

    class _NudgeInjectingExecutor:
        def execute(self, step: ActionStep) -> StepEvidence:
            ran_tools.append(str(step.args.get("label")))
            loop_holder[0].inject_nudge("Popup modal is covering the form; close it first")
            return StepEvidence(step=step, ok=True, output="clicked step 1")

    loop = TaskLoop(_NudgeAwarePlanner(), _NudgeInjectingExecutor())
    loop_holder.append(loop)
    res = loop.run("Submit form")
    assert res.state is TaskState.DONE
    assert ran_tools == ["Step 1"]
    assert seen_answers[-1] is not None
    assert "Popup modal is covering the form" in seen_answers[-1]
    rendered = _build_opencode_delta_prompt(
        goal="Submit form",
        evidence=[],
        user_answer=seen_answers[-1],
        memory_context="",
        plan_note="",
        turn_number=2,
    )
    assert "LIVE SCREEN OBSERVER FEEDBACK" in rendered


def test_coordinate_only_escalation_after_ungrounded_click_does_not_pause() -> None:
    seen_steps: list[dict[str, object]] = []

    class _EscalatingPlanner:
        def decide(
            self, goal: str, evidence: list[StepEvidence], user_answer: str | None
        ) -> PlannerDecision:
            if not evidence:
                return _steps(
                    ActionStep("click_screen", {"x": 198, "y": 156, "label": "Add Node"})
                )
            if len(evidence) == 1 and not evidence[0].ok:
                return _steps(
                    ActionStep(
                        "click_screen",
                        {"x": 198, "y": 156, "label": "Add Node button", "coordinate_only": True},
                    )
                )
            return PlannerDecision("done", summary="Clicked Add Node via coordinate_only")

    class _DomFallbackExecutor:
        def execute(self, step: ActionStep) -> StepEvidence:
            seen_steps.append(dict(step.args))
            if step.args.get("coordinate_only"):
                return StepEvidence(step=step, ok=True, output="coordinate click ok")
            return StepEvidence(
                step=step,
                ok=False,
                output="[VERIFY: No semantic target matched 'Add Node'; no click was made.]",
            )

    res = TaskLoop(_EscalatingPlanner(), _DomFallbackExecutor()).run("Add flowchart node")
    assert res.state is TaskState.DONE
    assert len(seen_steps) == 2
    assert seen_steps[1].get("coordinate_only") is True
