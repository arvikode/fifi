"""Tests for the explicit plan/act/verify/re-plan task loop."""

from __future__ import annotations

import json
from typing import Any

from fifi.core.task_loop import (
    ActionStep,
    PlannerDecision,
    StepEvidence,
    TaskLoop,
    TaskState,
)
from fifi.tools.fifi_harness import FifiHarness, HarnessStepExecutor, ViewportCapture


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
