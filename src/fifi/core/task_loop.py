"""Explicit task loop: intent -> plan -> act -> verify -> re-plan.

The Live model stays the conversational front-end.  This module is the action
brain boundary: a Planner decides what to do next from the goal plus evidence,
an Executor performs exactly one step and reports the truth, and the loop keeps
going until the task is done, needs the user, or runs out of budget.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Literal, Protocol


class TaskState(Enum):
    """Lifecycle states of one task session."""

    PLANNING = "planning"
    RUNNING = "running"
    VERIFYING = "verifying"
    REPLANNING = "replanning"
    WAITING_FOR_USER = "waiting_for_user"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


DecisionKind = Literal["steps", "needs_user", "done", "failed", "cancelled"]


@dataclass(frozen=True, slots=True)
class ActionStep:
    """One executable step with a machine-checkable expectation."""

    tool: str
    args: dict[str, object] = field(default_factory=dict)
    expect: str = ""
    max_attempts: int = 2
    required_foreground: str = ""


@dataclass(frozen=True, slots=True)
class StepEvidence:
    """What actually happened when a step ran."""

    step: ActionStep
    ok: bool
    output: str = ""
    world_summary: str = ""
    attempts: int = 1


@dataclass(frozen=True, slots=True)
class PlannerDecision:
    """What the Planner wants next."""

    kind: DecisionKind
    steps: tuple[ActionStep, ...] = ()
    summary: str = ""
    question: str = ""
    options: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class TaskEvent:
    """Compact status handed to the conversation layer."""

    task_id: str
    state: TaskState
    summary: str
    question: str = ""
    options: tuple[str, ...] = ()
    verified_steps: int = 0


@dataclass(slots=True)
class TaskResult:
    """Final or paused outcome of a task loop."""

    task_id: str
    state: TaskState
    summary: str
    question: str = ""
    options: tuple[str, ...] = ()
    evidence: list[StepEvidence] = field(default_factory=list)

    @property
    def needs_user(self) -> bool:
        """Whether the conversation layer should speak a question."""
        return self.state is TaskState.WAITING_FOR_USER

    @property
    def verified_steps(self) -> int:
        """Number of steps that returned without a detected failure."""
        return sum(1 for item in self.evidence if item.ok)


class Planner(Protocol):
    """Decides the next step(s) from the goal and accumulated evidence."""

    def decide(
        self,
        goal: str,
        evidence: list[StepEvidence],
        user_answer: str | None,
    ) -> PlannerDecision:
        """Return the next decision."""
        ...


class StepExecutor(Protocol):
    """Runs exactly one step and reports verified evidence."""

    def execute(self, step: ActionStep) -> StepEvidence:
        """Execute a step."""
        ...


class TaskLoop:
    """Drives a Planner/Executor pair with a bounded, resumable state machine."""

    def __init__(
        self,
        planner: Planner,
        executor: StepExecutor,
        *,
        task_id: str = "task",
        max_steps: int = 24,
        max_replans: int = 6,
    ) -> None:
        self._planner = planner
        self._executor = executor
        self._task_id = task_id
        self._max_steps = max_steps
        self._max_replans = max_replans
        self._goal = ""
        self._evidence: list[StepEvidence] = []
        self._decision: PlannerDecision | None = None
        self._steps_run = 0
        self._replans = 0
        self._cancel_requested = False

    @property
    def task_id(self) -> str:
        """Identifier of the current task session."""
        return self._task_id

    def run(self, goal: str) -> TaskResult:
        """Start a new task from a natural-language goal."""
        self._goal = goal
        self._evidence = []
        self._steps_run = 0
        self._replans = 0
        self._cancel_requested = False
        self._decision = self._planner.decide(goal, [], None)
        return self._drive()

    def resume(self, user_answer: str) -> TaskResult:
        """Continue a task that was waiting for the user's answer."""
        if self._decision is None or self._decision.kind != "needs_user":
            raise RuntimeError("no task is waiting for a user answer")
        self._decision = self._planner.decide(self._goal, self._evidence, user_answer)
        return self._drive()

    def cancel(self, reason: str = "Cancelled by user.") -> TaskResult:
        """Abort the current task (the drive loop stops at the next safe point)."""
        self._cancel_requested = True
        self._decision = None
        return TaskResult(
            self._task_id,
            TaskState.CANCELLED,
            reason,
            evidence=list(self._evidence),
        )

    def event(self, result: TaskResult) -> TaskEvent:
        """Convert a result into the compact event the Live layer speaks."""
        return TaskEvent(
            task_id=result.task_id,
            state=result.state,
            summary=result.summary,
            question=result.question,
            options=result.options,
            verified_steps=result.verified_steps,
        )

    # -- internals -------------------------------------------------------
    def _drive(self) -> TaskResult:
        while True:
            if self._cancel_requested:
                return self._result(TaskState.CANCELLED, "Cancelled.")
            decision = self._decision
            if decision is None:
                return self._result(TaskState.CANCELLED, "Cancelled.")
            if decision.kind == "needs_user":
                return self._result(
                    TaskState.WAITING_FOR_USER,
                    decision.summary or decision.question,
                    decision.question,
                    decision.options,
                )
            if decision.kind == "done":
                return self._result(TaskState.DONE, decision.summary or "Task complete.")
            if decision.kind == "failed":
                return self._result(TaskState.FAILED, decision.summary or "Task failed.")
            if decision.kind == "cancelled":
                return self._result(TaskState.CANCELLED, decision.summary or "Cancelled.")

            failed = False
            for step in decision.steps:
                if self._cancel_requested:
                    return self._result(TaskState.CANCELLED, "Cancelled.")
                if self._steps_run >= self._max_steps:
                    return self._result(
                        TaskState.FAILED,
                        f"Stopped after {self._steps_run} steps (budget exhausted).",
                    )
                if self._repeats_successful_click(step):
                    return self._result(
                        TaskState.FAILED,
                        "Stopped because the planner repeated a successful click; "
                        "the target state is still unconfirmed.",
                    )
                if self._repeats_ungrounded_click(step):
                    return self._result(
                        TaskState.WAITING_FOR_USER,
                        "The requested control is still not grounded in the current screen.",
                        "I couldn't match that click to a visible control, and the same "
                        "target was requested again. Please resolve the visible prerequisite "
                        "or tell me which control to use.",
                        ("retry", "cancel"),
                    )
                evidence = self._executor.execute(step)
                self._evidence.append(evidence)
                self._steps_run += 1
                if not evidence.ok:
                    failed = True
                    self._replans += 1
                    if self._replans > self._max_replans:
                        return self._result(
                            TaskState.FAILED,
                            f"Gave up after {self._replans} re-plans: {evidence.output[:160]}",
                        )
                    self._decision = self._planner.decide(self._goal, self._evidence, None)
                    break
            if not failed:
                self._decision = self._planner.decide(self._goal, self._evidence, None)

    def _repeats_successful_click(self, step: ActionStep) -> bool:
        """Block a repeated click after only read-only inspections intervened."""
        if step.tool != "click_screen":
            return False
        step_label = " ".join(str(step.args.get("label") or "").lower().split())
        for previous in reversed(self._evidence):
            if previous.step.tool == "inspect_screen":
                continue
            if previous.step.tool != "click_screen" or not previous.ok:
                return False
            previous_label = " ".join(
                str(previous.step.args.get("label") or "").lower().split()
            )
            same_label = bool(step_label) and step_label == previous_label
            same_position = (
                step.args.get("x") == previous.step.args.get("x")
                and step.args.get("y") == previous.step.args.get("y")
                and step.args.get("button", "left")
                == previous.step.args.get("button", "left")
                and step.args.get("clicks", 1) == previous.step.args.get("clicks", 1)
            )
            return same_label or same_position
        return False

    def _repeats_ungrounded_click(self, step: ActionStep) -> bool:
        """Pause when the planner repeats a click that was refused as ungrounded."""
        if step.tool != "click_screen":
            return False
        ungrounded = [
            item
            for item in self._evidence
            if item.step.tool == "click_screen"
            and not item.ok
            and "no click was made" in item.output.lower()
        ]
        if len(ungrounded) >= 2:
            previous_controls = self._available_controls(ungrounded[-2].output)
            latest_controls = self._available_controls(ungrounded[-1].output)
            if previous_controls and previous_controls == latest_controls:
                return True
        step_label = " ".join(str(step.args.get("label") or "").lower().split())
        for previous in reversed(self._evidence):
            if previous.step.tool == "inspect_screen":
                continue
            if (
                previous.step.tool != "click_screen"
                or previous.ok
                or "no click was made" not in previous.output.lower()
            ):
                return False
            previous_label = " ".join(
                str(previous.step.args.get("label") or "").lower().split()
            )
            same_label = bool(step_label) and step_label == previous_label
            same_position = (
                step.args.get("x") == previous.step.args.get("x")
                and step.args.get("y") == previous.step.args.get("y")
                and step.args.get("button", "left")
                == previous.step.args.get("button", "left")
                and step.args.get("clicks", 1) == previous.step.args.get("clicks", 1)
            )
            return same_label or same_position
        return False

    @staticmethod
    def _available_controls(output: str) -> str:
        """Extract the concise accessibility observation used for grounding."""
        marker = "current controls:"
        lowered = output.lower()
        if marker not in lowered:
            return ""
        start = lowered.index(marker) + len(marker)
        return " ".join(output[start:].splitlines()[0].lower().split())

    def _result(
        self,
        state: TaskState,
        summary: str,
        question: str = "",
        options: tuple[str, ...] = (),
    ) -> TaskResult:
        return TaskResult(
            self._task_id,
            state,
            summary,
            question,
            options,
            evidence=list(self._evidence),
        )
