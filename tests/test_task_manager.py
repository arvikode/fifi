"""Tests for the background task runner exposed to the Live conversation."""

from __future__ import annotations

import time

from fifi.core.task_loop import (
    ActionStep,
    PlannerDecision,
    StepEvidence,
    TaskLoop,
    TaskState,
)
from fifi.core.task_manager import TaskManager
from fifi.tools.fifi_harness import FifiHarness, HarnessStepExecutor, ViewportCapture


class _DonePlanner:
    def decide(
        self, goal: str, evidence: list[StepEvidence], user_answer: str | None
    ) -> PlannerDecision:
        return PlannerDecision("done", summary="All done.")


class _QuestionPlanner:
    def __init__(self) -> None:
        self.answers: list[str] = []

    def decide(
        self, goal: str, evidence: list[StepEvidence], user_answer: str | None
    ) -> PlannerDecision:
        if user_answer is None:
            return PlannerDecision(
                "needs_user",
                summary="Need input",
                question="Which option?",
                options=("a", "b"),
            )
        self.answers.append(user_answer)
        return PlannerDecision("done", summary=f"Got {user_answer}")


class _OkExecutor:
    def execute(self, step: ActionStep) -> StepEvidence:
        return StepEvidence(step=step, ok=True, output="ok")


class _SlowSteppingPlanner:
    def decide(
        self, goal: str, evidence: list[StepEvidence], user_answer: str | None
    ) -> PlannerDecision:
        return PlannerDecision(
            "steps",
            steps=(ActionStep("inspect_screen", {}),),
            summary="keep going",
        )


class _SleepyExecutor:
    def execute(self, step: ActionStep) -> StepEvidence:
        time.sleep(0.03)
        return StepEvidence(step=step, ok=True, output="observed")


def _capture() -> ViewportCapture:
    return ViewportCapture(
        jpeg_bytes=b"\xff\xd8\xff\xe0screen",
        origin_x=0,
        origin_y=0,
        width=1280,
        height=720,
    )


def _harness() -> FifiHarness:
    return FifiHarness(
        capture_fn=_capture,
        fg_fn=lambda: (1, "Desktop", "explorer.exe", (0, 0, 1280, 720)),
        windows_fn=lambda _own, _limit: ["Desktop"],
        uia_target_fn=lambda *_args: None,
        focus_label_fn=lambda: "",
    )


def test_task_manager_completes_in_background() -> None:
    manager = TaskManager(lambda: _DonePlanner(), _OkExecutor())
    message = manager.start("finish immediately")
    assert message.startswith("Started task-1")
    result = manager.wait(timeout=5)
    assert result is not None
    assert result.state is TaskState.DONE
    assert "DONE" in manager.status()


def test_task_manager_resumes_after_question() -> None:
    planner = _QuestionPlanner()
    manager = TaskManager(lambda: planner, _OkExecutor())
    manager.start("ask something")
    paused = manager.wait(timeout=5)
    assert paused is not None
    assert paused.state is TaskState.WAITING_FOR_USER
    assert "Which option?" in manager.status()

    manager.resume("a")
    final = manager.wait(timeout=5)
    assert final is not None
    assert final.state is TaskState.DONE
    assert planner.answers == ["a"]


def test_task_manager_cancel_stops_a_long_task() -> None:
    manager = TaskManager(
        lambda: _SlowSteppingPlanner(), _SleepyExecutor(), max_steps=100
    )
    manager.start("never ends")
    time.sleep(0.05)
    assert "Cancel requested" in manager.cancel()
    result = manager.wait(timeout=5)
    assert result is not None
    assert result.state is TaskState.CANCELLED


def test_task_loop_cancel_is_checked_between_steps() -> None:
    holder: list[TaskLoop] = []

    class _CancellingExecutor:
        def execute(self, step: ActionStep) -> StepEvidence:
            holder[0].cancel()
            return StepEvidence(step=step, ok=True, output="ran once")

    loop = TaskLoop(_SlowSteppingPlanner(), _CancellingExecutor(), max_steps=10)
    holder.append(loop)
    result = loop.run("cancel on first step")
    assert result.state is TaskState.CANCELLED


def test_harness_task_tools_without_manager() -> None:
    harness = _harness()
    outcome = harness.execute_tool("start_task", {"goal": "draw"})
    assert "not available" in outcome.text


def test_harness_task_tools_round_trip() -> None:
    harness = _harness()
    manager = TaskManager(lambda: _DonePlanner(), HarnessStepExecutor(harness))
    harness.attach_task_manager(manager)

    started = harness.execute_tool("start_task", {"goal": "open paint"})
    assert started.text.startswith("Started task-1")
    assert manager.wait(timeout=5) is not None

    status = harness.execute_tool("task_status", {})
    assert "DONE" in status.text
    assert "All done." in status.text
