"""Plan, act, verify, and re-plan primitives for multi-step agent tasks.

The executor is intentionally provider-agnostic: callers supply small callables
for each step, so the same machinery works for desktop tools, browser tools, or
tests.  ``ActionLedger`` is the idempotency guard that stops an agent from
repeating an action against an unchanged world state.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class ActionRecord:
    """One action attempt remembered by the ledger."""

    action_key: str
    state_fingerprint: str
    outcome: str
    at: float


class ActionLedger:
    """Bounded record of executed actions for loop prevention."""

    def __init__(self, max_entries: int = 128) -> None:
        self._max_entries = max_entries
        self._records: list[ActionRecord] = []

    def should_block(self, action_key: str, state_fingerprint: str) -> ActionRecord | None:
        """Return the prior record when the same action ran against the same state."""
        for record in reversed(self._records):
            if (
                record.action_key == action_key
                and record.state_fingerprint == state_fingerprint
            ):
                return record
        return None

    def record(
        self, action_key: str, state_fingerprint: str, outcome: str = "dispatched"
    ) -> None:
        """Remember an action attempt, pruning the oldest entries."""
        self._records.append(
            ActionRecord(action_key, state_fingerprint, outcome, time.monotonic())
        )
        if len(self._records) > self._max_entries:
            del self._records[: len(self._records) - self._max_entries]

    def reset(self) -> None:
        """Forget all records (called at the start of a new user turn)."""
        self._records.clear()

    def __len__(self) -> int:
        return len(self._records)


@dataclass(frozen=True, slots=True)
class PlannedStep:
    """A single verifiable unit of work."""

    intent: str
    action_key: str
    run: Callable[[], str]
    verify: Callable[[str], bool] = field(default=lambda _detail: True)
    max_attempts: int = 2


@dataclass(frozen=True, slots=True)
class StepResult:
    """Outcome of executing one planned step."""

    intent: str
    success: bool
    detail: str
    attempts: int


@dataclass(frozen=True, slots=True)
class PlanResult:
    """Outcome of executing a whole plan."""

    success: bool
    steps: list[StepResult]

    def summary(self) -> str:
        """One-line status for logs and spoken replies."""
        if self.success:
            return f"Completed {len(self.steps)} step(s)."
        failed = next((s for s in self.steps if not s.success), None)
        if failed is None:
            return "Plan completed with no steps."
        return f"Stopped at '{failed.intent}': {failed.detail}"


class PlanExecutor:
    """Runs steps with verification, retry limits, and re-planning."""

    def __init__(
        self,
        ledger: ActionLedger | None = None,
        *,
        replan: Callable[[PlannedStep, str], PlannedStep | None] | None = None,
    ) -> None:
        self._ledger = ledger if ledger is not None else ActionLedger()
        self._replan = replan

    def execute(
        self, steps: Iterable[PlannedStep], state_fingerprint: str
    ) -> PlanResult:
        """Execute steps in order until one cannot be verified."""
        results: list[StepResult] = []
        for step in steps:
            result = self._run_step(step, state_fingerprint)
            results.append(result)
            if not result.success:
                return PlanResult(False, results)
        return PlanResult(True, results)

    def _run_step(self, step: PlannedStep, state_fingerprint: str) -> StepResult:
        current = step
        detail = ""
        attempts = 0
        replans = 0
        while attempts < current.max_attempts:
            attempts += 1
            prior = self._ledger.should_block(current.action_key, state_fingerprint)
            if prior is not None:
                detail = (
                    "blocked: this action already ran and the screen state has not "
                    f"changed (last outcome: {prior.outcome})"
                )
                break
            detail = current.run()
            self._ledger.record(current.action_key, state_fingerprint, detail[:160])
            if current.verify(detail):
                return StepResult(current.intent, True, detail, attempts)
            if self._replan is None or replans >= 4:
                continue
            replacement = self._replan(current, detail)
            if replacement is None:
                break
            replans += 1
            current = replacement
            attempts = 0
        return StepResult(current.intent, False, detail, attempts)
