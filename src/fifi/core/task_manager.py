"""Background task runner that exposes the task loop to the Live conversation layer.

`TaskLoop` blocks while it plans and executes.  The Live voice session must stay
responsive, so `TaskManager` owns at most one loop on a daemon thread and answers
`status`/`resume`/`cancel` requests from the harness tools with compact text.
"""

from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Callable

from fifi.core.planner_trace import PlannerTraceEvent, PlannerTraceSink
from fifi.core.task_loop import (
    Planner,
    StepExecutor,
    TaskLoop,
    TaskResult,
    TaskState,
)

_TERMINAL_STATES: frozenset[TaskState] = frozenset(
    {TaskState.DONE, TaskState.FAILED, TaskState.CANCELLED}
)


class TaskManager:
    """Runs one `TaskLoop` at a time on a background thread with status polling."""

    def __init__(
        self,
        planner_factory: Callable[[], Planner],
        executor: StepExecutor,
        *,
        max_steps: int = 24,
        max_replans: int = 6,
        log: Callable[[str], None] | None = None,
        on_trace: PlannerTraceSink | None = None,
        mouse_takeover_fn: Callable[[], str | None] | None = None,
        on_task_reset: Callable[[], None] | None = None,
    ) -> None:
        self._planner_factory = planner_factory
        self._executor = executor
        self._max_steps = max_steps
        self._max_replans = max_replans
        self._log = log or (lambda _message: None)
        self._lock = threading.Lock()
        self._trace_listeners: list[PlannerTraceSink] = []
        if on_trace is not None:
            self._trace_listeners.append(on_trace)
        self._mouse_takeover_fn = mouse_takeover_fn
        self._on_task_reset = on_task_reset
        self._thread: threading.Thread | None = None
        self._loop: TaskLoop | None = None
        self._result: TaskResult | None = None
        self._goal = ""
        self._task_id = ""
        self._seq = 0
        self._cancel_wanted = False
        self._last_nudge_at = 0.0

    def add_trace_listener(self, listener: PlannerTraceSink) -> Callable[[], None]:
        """Subscribe to live ``PlannerTraceEvent`` notifications and return unsubscribe."""
        with self._lock:
            if listener not in self._trace_listeners:
                self._trace_listeners.append(listener)

        def _unsubscribe() -> None:
            self.remove_trace_listener(listener)

        return _unsubscribe

    def remove_trace_listener(self, listener: PlannerTraceSink) -> None:
        """Remove a previously registered trace listener."""
        with self._lock:
            if listener in self._trace_listeners:
                self._trace_listeners.remove(listener)

    @property
    def is_running(self) -> bool:
        """Whether a task loop is currently executing."""
        with self._lock:
            return self._running_unlocked()

    @property
    def is_waiting_for_user(self) -> bool:
        """Whether the latest task paused for user input."""
        with self._lock:
            return (
                not self._running_unlocked()
                and self._result is not None
                and self._result.state is TaskState.WAITING_FOR_USER
            )

    @property
    def current_task_id(self) -> str:
        """Identifier of the active or most recent task."""
        with self._lock:
            return self._task_id

    def submit_input(self, text: str) -> str:
        """Resume a paused task or start a new goal from direct user input."""
        if self.is_waiting_for_user:
            return self.resume(text)
        return self.start(text)

    # -- public API -------------------------------------------------------
    def start(self, goal: str) -> str:
        """Begin a new task in the background."""
        cleaned = " ".join(goal.split()).strip()
        if not cleaned:
            return "Tell me what task to run."
        with self._lock:
            if self._running_unlocked():
                return (
                    f"{self._task_id} is still running. Ask for task_status or "
                    "say cancel to stop it."
                )
            self._seq += 1
            self._task_id = f"task-{self._seq}"
            try:
                planner = self._planner_factory()
            except Exception as exc:
                return f"I couldn't set up the task planner: {exc}"
            loop = TaskLoop(
                planner,
                self._executor,
                task_id=self._task_id,
                max_steps=self._max_steps,
                max_replans=self._max_replans,
                on_trace=self._dispatch_trace,
                mouse_takeover_fn=self._mouse_takeover_fn,
            )
            self._loop = loop
            self._goal = cleaned
            self._result = None
            self._cancel_wanted = False
            self._last_nudge_at = 0.0
            if self._on_task_reset is not None:
                with contextlib.suppress(Exception):
                    self._on_task_reset()
            self._thread = threading.Thread(
                target=self._run_loop,
                args=(loop, cleaned),
                name=f"fifi-{self._task_id}",
                daemon=True,
            )
            self._thread.start()
        self._log(f"[TASK] started {self._task_id}: {cleaned}")
        return f"Started {self._task_id}: {cleaned}"

    def status(self) -> str:
        """Report what the current task is doing or how it ended."""
        with self._lock:
            task_id, goal, result, running = self._snapshot_unlocked()
        if not task_id:
            return "No task has been started."
        if running:
            return f"{task_id} is RUNNING: {goal}"
        if result is None:
            return f"{task_id} is starting: {goal}"
        return self._render_result(result)

    def resume(self, answer: str) -> str:
        """Continue a task that paused for the user's answer."""
        cleaned = " ".join(answer.split()).strip()
        with self._lock:
            if self._running_unlocked():
                return f"{self._task_id} is still running; wait for it to pause."
            loop = self._loop
            result = self._result
            if loop is None or result is None or result.state is not TaskState.WAITING_FOR_USER:
                return "No task is waiting for an answer."
            if self._on_task_reset is not None:
                with contextlib.suppress(Exception):
                    self._on_task_reset()
            self._thread = threading.Thread(
                target=self._resume_loop,
                args=(loop, cleaned or "yes"),
                name=f"fifi-{self._task_id}-resume",
                daemon=True,
            )
            self._thread.start()
        self._log(f"[TASK] resume {self._task_id}: {cleaned or 'yes'}")
        return f"Resuming {self._task_id} with: {cleaned or 'yes'}"

    def cancel(self) -> str:
        """Request cancellation of the current task."""
        with self._lock:
            loop = self._loop
            task_id = self._task_id
            self._cancel_wanted = True
        if loop is None:
            return "No task has been started."
        loop.cancel()
        self._log(f"[TASK] cancel requested for {task_id}")
        return f"Cancel requested for {task_id}."

    def nudge(self, feedback: str) -> str:
        """Forward real-time observer feedback into the currently running task loop."""
        cleaned = " ".join(str(feedback or "").split()).strip()
        if not cleaned:
            return "No observation provided."
        now = time.monotonic()
        with self._lock:
            loop = self._loop
            running = self._running_unlocked()
            task_id = self._task_id
            if loop is None or not running:
                return "No task is currently running."
            if self._last_nudge_at > 0.0 and (now - self._last_nudge_at) < 15.0:
                return (
                    f"Recent observation already queued for {task_id}; wait for the "
                    "planner turn to complete."
                )
            self._last_nudge_at = now
        loop.inject_nudge(cleaned)
        self._log(f"[TASK] nudge {task_id}: {cleaned[:180]}")
        return f"Queued observation for {task_id}."

    def wait(self, timeout: float | None = None) -> TaskResult | None:
        """Block until the background task finishes (used by tests and shutdown)."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            with self._lock:
                thread = self._thread
                result = self._result
                running = self._running_unlocked()
            if not running:
                return result
            if deadline is not None and time.monotonic() >= deadline:
                return None
            if thread is not None:
                thread.join(timeout=0.05)
            else:
                time.sleep(0.05)

    # -- internals --------------------------------------------------------
    def _dispatch_trace(self, event: PlannerTraceEvent) -> None:
        with self._lock:
            listeners = list(self._trace_listeners)
        for listener in listeners:
            with contextlib.suppress(Exception):
                listener(event)

    def _running_unlocked(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _snapshot_unlocked(self) -> tuple[str, str, TaskResult | None, bool]:
        return self._task_id, self._goal, self._result, self._running_unlocked()

    def _run_loop(self, loop: TaskLoop, goal: str) -> None:
        with self._lock:
            cancelled = self._cancel_wanted
        if cancelled:
            self._store(TaskResult(loop.task_id, TaskState.CANCELLED, "Cancelled."))
            return
        try:
            result = loop.run(goal)
        except Exception as exc:
            result = TaskResult(loop.task_id, TaskState.FAILED, f"Task crashed: {exc}")
        self._store(result)

    def _resume_loop(self, loop: TaskLoop, answer: str) -> None:
        try:
            result = loop.resume(answer)
        except Exception as exc:
            result = TaskResult(loop.task_id, TaskState.FAILED, f"Resume failed: {exc}")
        self._store(result)

    def _store(self, result: TaskResult) -> None:
        with self._lock:
            self._result = result
        self._log(f"[TASK] {result.task_id} {result.state.value}: {result.summary[:180]}")

    @staticmethod
    def _render_result(result: TaskResult) -> str:
        head = f"{result.task_id} {result.state.value.upper()}: {result.summary}"
        extra = f" ({result.verified_steps} step(s) without a reported failure)"
        if result.question:
            options = f" options: {', '.join(result.options)}" if result.options else ""
            return f"{head}{extra}\nQuestion: {result.question}{options}"
        return f"{head}{extra}"
