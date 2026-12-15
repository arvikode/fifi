"""Explicit task loop: intent -> plan -> act -> verify -> re-plan.

The Live model stays the conversational front-end.  This module is the action
brain boundary: a Planner decides what to do next from the goal plus evidence,
an Executor performs exactly one step and reports the truth, and the loop keeps
going until the task is done, needs the user, or runs out of budget.
"""

from __future__ import annotations

import contextlib
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import Literal, Protocol, runtime_checkable

from fifi.core.planner_trace import (
    PlannerActionTrace,
    PlannerImageArtifact,
    PlannerTraceEvent,
    PlannerTraceSink,
    compact_text,
)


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
    screenshot_jpeg: bytes | None = None
    screenshot_width: int = 0
    screenshot_height: int = 0
    duration_ms: float = 0.0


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


@runtime_checkable
class TraceablePlanner(Protocol):
    """Optional hook allowing a planner to stream live debug trace events."""

    def set_trace_context(
        self,
        task_id: str,
        turn_index: int,
        on_trace: PlannerTraceSink | None = None,
    ) -> None:
        """Bind the active task/turn metadata and optional trace sink."""
        ...


class StepExecutor(Protocol):
    """Runs exactly one step and reports verified evidence."""

    def execute(self, step: ActionStep) -> StepEvidence:
        """Execute a step."""
        ...


_REPEATABLE_CLICK_WORDS: frozenset[str] = frozenset(
    {
        "forward",
        "backward",
        "rewind",
        "next",
        "prev",
        "previous",
        "skip",
        "seek",
        "scrub",
        "step",
        "zoom",
        "scroll",
        "page",
        "undo",
        "redo",
        "increment",
        "decrement",
        "faster",
        "slower",
    }
)
_REPEATABLE_CLICK_EXACT: frozenset[str] = frozenset(
    {"+", "-", ">", "<", ">>", "<<", "up", "down", "left", "right", "back"}
)
_REPEATABLE_TIMED_RE = re.compile(r"\b(?:back|forward|skip|seek|step)\s*\d+\s*s?\b")


def is_repeatable_click_label(label: str) -> bool:
    """Return True when a button label identifies a repeatable stepper or seek control."""
    low = " ".join(label.strip().lower().split())
    if not low:
        return False
    if low in _REPEATABLE_CLICK_EXACT or _REPEATABLE_TIMED_RE.search(low):
        return True
    tokens = re.findall(r"(?<![a-z0-9])[+\-><]{1,2}(?![a-z0-9])|[a-z]+", low)
    return any(
        tok in _REPEATABLE_CLICK_WORDS or tok in {"+", "-", ">", "<", ">>", "<<"}
        for tok in tokens
    )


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
        on_trace: PlannerTraceSink | None = None,
        mouse_takeover_fn: Callable[[], str | None] | None = None,
    ) -> None:
        self._planner = planner
        self._executor = executor
        self._task_id = task_id
        self._max_steps = max_steps
        self._max_replans = max_replans
        self._on_trace = on_trace
        self._mouse_takeover_fn = mouse_takeover_fn
        self._goal = ""
        self._evidence: list[StepEvidence] = []
        self._decision: PlannerDecision | None = None
        self._steps_run = 0
        self._replans = 0
        self._turn_index = 0
        self._cancel_requested = False
        self._nudge_lock = threading.Lock()
        self._pending_nudges: list[str] = []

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
        self._turn_index = 0
        self._cancel_requested = False
        with self._nudge_lock:
            self._pending_nudges.clear()
        self._emit_trace(
            PlannerTraceEvent(
                task_id=self._task_id,
                turn_index=0,
                phase="task_started",
                goal=goal,
                task_state=TaskState.PLANNING.value,
            )
        )
        self._decision = self._decide(goal, [], None)
        return self._drive()

    def resume(self, user_answer: str) -> TaskResult:
        """Continue a task that was waiting for the user's answer."""
        if self._decision is None or self._decision.kind != "needs_user":
            raise RuntimeError("no task is waiting for a user answer")
        self._emit_trace(
            PlannerTraceEvent(
                task_id=self._task_id,
                turn_index=self._turn_index,
                phase="task_started",
                goal=self._goal,
                user_answer=user_answer,
                task_state=TaskState.PLANNING.value,
            )
        )
        self._decision = self._decide(self._goal, self._evidence, user_answer)
        return self._drive()

    def cancel(self, reason: str = "Cancelled by user.") -> TaskResult:
        """Abort the current task (the drive loop stops at the next safe point)."""
        self._cancel_requested = True
        self._decision = None
        notify_cancel = getattr(self._planner, "notify_cancel", None)
        if callable(notify_cancel):
            with contextlib.suppress(Exception):
                notify_cancel()
        return TaskResult(
            self._task_id,
            TaskState.CANCELLED,
            reason,
            evidence=list(self._evidence),
        )

    def inject_nudge(self, feedback: str) -> None:
        """Queue an asynchronous live-observer note for the planner's next decision."""
        cleaned = " ".join(str(feedback or "").split()).strip()
        if not cleaned:
            return
        clipped = compact_text(cleaned, 320)
        with self._nudge_lock:
            if not self._pending_nudges or self._pending_nudges[-1] != clipped:
                self._pending_nudges.append(clipped)
                if len(self._pending_nudges) > 4:
                    self._pending_nudges = self._pending_nudges[-4:]
        notify_nudge = getattr(self._planner, "notify_nudge", None)
        if callable(notify_nudge):
            with contextlib.suppress(Exception):
                notify_nudge(clipped)

    def _has_pending_nudges(self) -> bool:
        with self._nudge_lock:
            return bool(self._pending_nudges)

    def _drain_nudges(self) -> list[str]:
        with self._nudge_lock:
            if not self._pending_nudges:
                return []
            items = list(self._pending_nudges)
            self._pending_nudges.clear()
            return items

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
    def _emit_trace(self, event: PlannerTraceEvent) -> None:
        if self._on_trace is None:
            return
        with contextlib.suppress(Exception):
            self._on_trace(event)

    def _decide(
        self,
        goal: str,
        evidence: list[StepEvidence],
        user_answer: str | None,
    ) -> PlannerDecision:
        self._turn_index += 1
        nudges = self._drain_nudges()
        effective_answer = user_answer
        if nudges:
            nudge_note = f"[LIVE OBSERVER FEEDBACK] {'; '.join(nudges)}"
            effective_answer = (
                f"{user_answer}\n{nudge_note}" if user_answer else nudge_note
            )
        if isinstance(self._planner, TraceablePlanner):
            self._planner.set_trace_context(
                self._task_id,
                self._turn_index,
                self._on_trace,
            )
        decision = self._planner.decide(goal, evidence, effective_answer)
        if not isinstance(self._planner, TraceablePlanner):
            actions = tuple(
                PlannerActionTrace(
                    tool=step.tool,
                    args=dict(step.args),
                    expect=step.expect,
                    status="planned",
                )
                for step in decision.steps
            )
            self._emit_trace(
                PlannerTraceEvent(
                    task_id=self._task_id,
                    turn_index=self._turn_index,
                    phase="planned",
                    goal=goal,
                    user_answer=effective_answer,
                    sent_summary=f"Goal: {compact_text(goal, 120)} | evidence={len(evidence)}",
                    thinking_short=compact_text(decision.summary, 160),
                    thinking_full=decision.summary,
                    received_short=f"{decision.kind}: {compact_text(decision.summary, 140)}",
                    received_raw=decision.summary,
                    decision_kind=decision.kind,
                    decision_summary=decision.summary,
                    question=decision.question,
                    options=decision.options,
                    actions=actions,
                    task_state=TaskState.PLANNING.value,
                )
            )
        return decision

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
                if self._has_pending_nudges():
                    break
                if self._mouse_takeover_fn is not None:
                    takeover_reason = self._mouse_takeover_fn()
                    if takeover_reason:
                        q = "I noticed you moved the mouse — should I continue or cancel?"
                        opts = ("continue", "cancel")
                        self._decision = PlannerDecision(
                            "needs_user",
                            summary=takeover_reason,
                            question=q,
                            options=opts,
                        )
                        return self._result(
                            TaskState.WAITING_FOR_USER,
                            takeover_reason,
                            q,
                            opts,
                        )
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
                self._emit_trace(
                    PlannerTraceEvent(
                        task_id=self._task_id,
                        turn_index=self._turn_index,
                        phase="action_started",
                        goal=self._goal,
                        actions=(
                            PlannerActionTrace(
                                tool=step.tool,
                                args=dict(step.args),
                                expect=step.expect,
                                status="running",
                            ),
                        ),
                        task_state=TaskState.RUNNING.value,
                    )
                )
                evidence = self._executor.execute(step)
                self._evidence.append(evidence)
                self._steps_run += 1
                after_image = (
                    PlannerImageArtifact(
                        label=f"After {step.tool}",
                        jpeg_bytes=evidence.screenshot_jpeg,
                        width=evidence.screenshot_width,
                        height=evidence.screenshot_height,
                    )
                    if evidence.screenshot_jpeg
                    else None
                )
                self._emit_trace(
                    PlannerTraceEvent(
                        task_id=self._task_id,
                        turn_index=self._turn_index,
                        phase="action_finished",
                        goal=self._goal,
                        received_short=compact_text(evidence.output, 160),
                        received_raw=evidence.output,
                        actions=(
                            PlannerActionTrace(
                                tool=step.tool,
                                args=dict(step.args),
                                expect=step.expect,
                                status="ok" if evidence.ok else "failed",
                                ok=evidence.ok,
                                output=evidence.output,
                                world_summary=evidence.world_summary,
                                attempts=evidence.attempts,
                                duration_ms=evidence.duration_ms,
                                after_image=after_image,
                            ),
                        ),
                        task_state=TaskState.VERIFYING.value,
                        latency_ms=evidence.duration_ms,
                    )
                )
                if not evidence.ok:
                    failed = True
                    self._replans += 1
                    if self._replans > self._max_replans:
                        return self._result(
                            TaskState.FAILED,
                            f"Gave up after {self._replans} re-plans: {evidence.output[:160]}",
                        )
                    self._decision = self._decide(self._goal, self._evidence, None)
                    break
            if not failed:
                self._decision = self._decide(self._goal, self._evidence, None)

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
            # Allow repeated stepper/seek/pagination clicks while the previous step
            # produced progress rather than a stall warning or guard stop.
            if is_repeatable_click_label(step_label) and same_label:
                prev_low = previous.output.lower()
                if "no visual change" not in prev_low and "[stop:" not in prev_low:
                    return False
            # Canvas/pixel clicks with distinct coordinates are separate targets even if
            # they reuse a generic label like "canvas point" or "fill area".
            if bool(step.args.get("coordinate_only")) and bool(
                previous.step.args.get("coordinate_only")
            ):
                return same_position
            return same_label or same_position
        return False

    def _repeats_ungrounded_click(self, step: ActionStep) -> bool:
        """Pause when the planner repeats a click that was refused as ungrounded."""
        if step.tool != "click_screen" or bool(step.args.get("coordinate_only")):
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
            # Allow repeated stepper/seek/pagination clicks while the previous step
            # produced progress rather than a stall warning or guard stop.
            if is_repeatable_click_label(step_label) and same_label:
                prev_low = previous.output.lower()
                if "no visual change" not in prev_low and "[stop:" not in prev_low:
                    return False
            # Canvas/pixel clicks with distinct coordinates are separate targets even if
            # they reuse a generic label like "canvas point" or "fill area".
            if bool(step.args.get("coordinate_only")) and bool(
                previous.step.args.get("coordinate_only")
            ):
                return same_position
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
        res = TaskResult(
            self._task_id,
            state,
            summary,
            question,
            options,
            evidence=list(self._evidence),
        )
        self._emit_trace(
            PlannerTraceEvent(
                task_id=self._task_id,
                turn_index=self._turn_index,
                phase="task_finished",
                goal=self._goal,
                decision_summary=summary,
                question=question,
                options=options,
                task_state=state.value,
            )
        )
        return res
