"""Tests for the plan/act/verify/re-plan primitives."""

from __future__ import annotations

from fifi.core.planner import ActionLedger, PlanExecutor, PlannedStep


def test_ledger_blocks_same_action_in_same_state() -> None:
    ledger = ActionLedger()
    assert ledger.should_block("click:save", "state-1") is None
    ledger.record("click:save", "state-1", "clicked")
    assert ledger.should_block("click:save", "state-1") is not None
    assert ledger.should_block("click:save", "state-2") is None
    assert ledger.should_block("click:cancel", "state-1") is None


def test_ledger_is_bounded_and_resettable() -> None:
    ledger = ActionLedger(max_entries=3)
    for index in range(5):
        ledger.record(f"action-{index}", "state")
    assert len(ledger) == 3
    assert ledger.should_block("action-0", "state") is None
    assert ledger.should_block("action-4", "state") is not None
    ledger.reset()
    assert len(ledger) == 0


def test_executor_runs_verified_steps_in_order() -> None:
    executed: list[str] = []

    def run(label: str) -> str:
        executed.append(label)
        return f"ran {label}"

    plan = [
        PlannedStep("first", "a", lambda: run("first"), lambda detail: "ran" in detail),
        PlannedStep("second", "b", lambda: run("second"), lambda detail: "ran" in detail),
    ]
    result = PlanExecutor().execute(plan, "state-1")
    assert result.success
    assert executed == ["first", "second"]
    assert [step.attempts for step in result.steps] == [1, 1]
    assert result.summary() == "Completed 2 step(s)."


def test_executor_stops_when_verification_fails() -> None:
    plan = [
        PlannedStep("bad", "a", lambda: "still open", lambda _detail: False, max_attempts=1),
        PlannedStep("never", "b", lambda: "ok", lambda _detail: True),
    ]
    result = PlanExecutor().execute(plan, "state-1")
    assert not result.success
    assert len(result.steps) == 1
    assert result.steps[0].intent == "bad"
    assert "Stopped at 'bad'" in result.summary()


def test_executor_replans_after_failure() -> None:
    attempts: list[str] = []

    def replan(step: PlannedStep, detail: str) -> PlannedStep | None:
        attempts.append(detail)
        return PlannedStep(
            f"{step.intent}-retry",
            "retry-key",
            lambda: "recovered",
            lambda value: value == "recovered",
            max_attempts=1,
        )

    plan = [
        PlannedStep(
            "open paint",
            "open",
            lambda: "dialog in explorer",
            lambda _detail: False,
            max_attempts=1,
        )
    ]
    result = PlanExecutor(replan=replan).execute(plan, "state-1")
    assert result.success
    assert attempts == ["dialog in explorer"]
    assert result.steps[0].intent == "open paint-retry"


def test_executor_blocks_repeated_action_against_unchanged_state() -> None:
    ledger = ActionLedger()
    ledger.record("noop", "state-1", "done")
    result = PlanExecutor(ledger).execute(
        [PlannedStep("repeat", "noop", lambda: "should not run")], "state-1"
    )
    assert not result.success
    assert "blocked" in result.steps[0].detail
