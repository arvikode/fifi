"""Replay scenario scripts against a scripted or simulated desktop executor.

A scenario is a small JSON script of tool calls with expected outcomes.  The
runner executes each step through the same ``StepExecutor`` protocol as the
task loop and reports a per-scenario pass rate, so regressions in the action
layer are visible without taking over the real desktop.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fifi.core.task_loop import ActionStep, StepEvidence, StepExecutor


@dataclass(frozen=True, slots=True)
class ReplayStep:
    """One scripted tool call plus what its outcome should look like."""

    tool: str
    args: dict[str, object] = field(default_factory=dict)
    expect_ok: bool = True
    expect_text: str = ""

    def to_action(self) -> ActionStep:
        """Convert to the task-loop step shape."""
        return ActionStep(self.tool, dict(self.args), expect=self.expect_text)


@dataclass(frozen=True, slots=True)
class ReplayScenario:
    """A named sequence of replayable steps."""

    name: str
    goal: str = ""
    steps: tuple[ReplayStep, ...] = ()


@dataclass(frozen=True, slots=True)
class StepReport:
    """Outcome of one scripted step."""

    step: ReplayStep
    ok: bool
    output: str = ""


@dataclass(frozen=True, slots=True)
class ScenarioReport:
    """Per-step results for one scenario."""

    name: str
    steps: tuple[StepReport, ...]

    @property
    def total(self) -> int:
        """Number of scripted steps."""
        return len(self.steps)

    @property
    def passed(self) -> int:
        """Number of steps that matched their expectation."""
        return sum(1 for item in self.steps if item.ok)

    @property
    def pass_rate(self) -> float:
        """Fraction of steps that matched, 0.0 when empty."""
        return self.passed / float(self.total) if self.total else 0.0

    @property
    def ok(self) -> bool:
        """Whether every scripted step matched."""
        return self.total > 0 and self.passed == self.total


def _parse_step(raw: Any, index: int) -> ReplayStep:
    if not isinstance(raw, dict):
        raise ValueError(f"step {index}: expected an object")
    tool = str(raw.get("tool") or "").strip()
    if not tool:
        raise ValueError(f"step {index}: missing tool")
    raw_args = raw.get("args") or {}
    if not isinstance(raw_args, dict):
        raise ValueError(f"step {index}: args must be an object")
    return ReplayStep(
        tool=tool,
        args={str(key): value for key, value in raw_args.items()},
        expect_ok=bool(raw.get("expect_ok", True)),
        expect_text=str(raw.get("expect_text") or ""),
    )


def load_scenario(path: Path | str) -> ReplayScenario:
    """Read one scenario JSON file, raising ValueError on malformed input."""
    source = Path(path)
    data: Any = json.loads(source.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{source}: scenario must be a JSON object")
    raw_steps = data.get("steps") or []
    if not isinstance(raw_steps, list):
        raise ValueError(f"{source}: steps must be a list")
    return ReplayScenario(
        name=str(data.get("name") or source.stem),
        goal=str(data.get("goal") or ""),
        steps=tuple(_parse_step(raw, index) for index, raw in enumerate(raw_steps)),
    )


def load_scenarios(directory: Path | str) -> list[ReplayScenario]:
    """Load every ``*.json`` scenario in a directory (sorted, empty when absent)."""
    root = Path(directory)
    if not root.is_dir():
        return []
    return [load_scenario(path) for path in sorted(root.glob("*.json"))]


def run_scenario(scenario: ReplayScenario, executor: StepExecutor) -> ScenarioReport:
    """Execute a scenario and compare each outcome to its expectation."""
    reports: list[StepReport] = []
    for step in scenario.steps:
        evidence = executor.execute(step.to_action())
        text_ok = (
            not step.expect_text or step.expect_text.lower() in evidence.output.lower()
        )
        reports.append(
            StepReport(
                step=step,
                ok=evidence.ok == step.expect_ok and text_ok,
                output=evidence.output,
            )
        )
    return ScenarioReport(scenario.name, tuple(reports))


def run_scenarios(
    scenarios: Iterable[ReplayScenario],
    executor_factory: Callable[[], StepExecutor],
) -> list[ScenarioReport]:
    """Run each scenario with a fresh executor so state never leaks between them."""
    return [run_scenario(scenario, executor_factory()) for scenario in scenarios]


def render_report(reports: Iterable[ScenarioReport]) -> str:
    """Render per-scenario pass rates plus an overall step pass rate."""
    items = list(reports)
    if not items:
        return "REPLAY: no scenarios."
    lines = [f"REPLAY: {len(items)} scenario(s), {sum(1 for r in items if r.ok)} passed"]
    for report in items:
        flag = "PASS" if report.ok else "FAIL"
        lines.append(
            f"  {flag} {report.name:<24} {report.passed}/{report.total} steps "
            f"({report.pass_rate:.0%})"
        )
    steps_total = sum(report.total for report in items)
    steps_passed = sum(report.passed for report in items)
    overall = steps_passed / float(steps_total) if steps_total else 0.0
    lines.append(
        f"Overall step pass rate: {steps_passed}/{steps_total} ({overall:.0%})"
    )
    return "\n".join(lines)


class SimulatedPaintExecutor:
    """Stateful Paint simulation for deterministic replay scenarios."""

    def __init__(self) -> None:
        self.opened = False
        self.components = 0
        self.saved = False
        self.pending_save = False
        self.closed = False
        self.reopened = False

    def execute(self, step: ActionStep) -> StepEvidence:
        """Run one Paint-like step and report honest state."""
        tool = step.tool
        args = step.args
        ok = True
        output = ""
        if tool == "window_control" and args.get("action") == "open":
            if args.get("file"):
                self.reopened = True
                output = "Reopened the saved drawing."
            else:
                self.opened = True
                output = "Opened Mspaint."
        elif tool == "press_hotkey" and args.get("keys") == "ctrl+n":
            self.components = 0
            self.saved = False
            output = "Blank canvas."
        elif tool == "drag_screen":
            self.components += 1
            self.saved = False
            output = f"Drew component {self.components}."
        elif tool == "press_hotkey" and args.get("keys") == "ctrl+s":
            self.saved = True
            self.pending_save = False
            output = "Saved drawing."
        elif tool == "window_control" and args.get("action") == "close":
            if self.components > 0 and not self.saved and not args.get("force"):
                ok = False
                output = "mspaint is still open: unsaved changes prompt."
            else:
                self.closed = True
                self.pending_save = False
                output = "Closed mspaint."
        elif tool == "window_control" and args.get("action") == "switch":
            output = "Switched to mspaint."
        else:
            ok = False
            output = f"Unknown simulated step: {tool} {args}"
        if tool == "window_control" and args.get("action") == "close" and not ok:
            self.pending_save = True
        return StepEvidence(step=step, ok=ok, output=output)
