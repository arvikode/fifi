"""Tests for the replay/eval harness."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fifi import cli
from fifi.core.replay import (
    ReplayScenario,
    ReplayStep,
    SimulatedPaintExecutor,
    load_scenario,
    load_scenarios,
    render_report,
    run_scenario,
    run_scenarios,
)

_SCENARIOS = Path(__file__).resolve().parents[1] / "evals" / "scenarios"


def test_repo_scenarios_all_pass() -> None:
    scenarios = load_scenarios(_SCENARIOS)
    assert {scenario.name for scenario in scenarios} >= {
        "paint_dog",
        "paint_unsaved_close",
    }
    reports = run_scenarios(scenarios, SimulatedPaintExecutor)
    assert all(report.ok for report in reports)
    text = render_report(reports)
    assert "100%" in text
    assert "Overall step pass rate" in text


def test_wrong_expectation_lowers_pass_rate() -> None:
    scenario = ReplayScenario(
        "bad",
        steps=(
            ReplayStep("window_control", {"action": "open", "app_name": "mspaint"}),
            ReplayStep("drag_screen", {"path": "x"}, expect_text="this never appears"),
        ),
    )
    report = run_scenario(scenario, SimulatedPaintExecutor())
    assert report.total == 2
    assert report.passed == 1
    assert report.pass_rate == 0.5
    assert not report.ok


def test_expected_failure_step_counts_as_pass() -> None:
    scenario = ReplayScenario(
        "honest-failure",
        steps=(
            ReplayStep("window_control", {"action": "open", "app_name": "mspaint"}),
            ReplayStep("drag_screen", {"path": "stroke"}),
            ReplayStep(
                "window_control",
                {"action": "close", "app_name": "mspaint"},
                expect_ok=False,
                expect_text="still open",
            ),
        ),
    )
    report = run_scenario(scenario, SimulatedPaintExecutor())
    assert report.ok
    assert report.pass_rate == 1.0


def test_load_scenario_rejects_malformed(tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"steps": [{"args": {}}]}), encoding="utf-8")
    with pytest.raises(ValueError):
        load_scenario(bad)

    not_object = tmp_path / "list.json"
    not_object.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError):
        load_scenario(not_object)


def test_load_scenarios_missing_dir() -> None:
    assert load_scenarios(Path("does-not-exist-anywhere")) == []


def test_cli_eval_passes_and_reports(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["eval", "--scenarios", str(_SCENARIOS)]) == 0
    out = capsys.readouterr().out
    assert "paint_dog" in out
    assert "REPLAY:" in out


def test_cli_eval_missing_dir(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["eval", "--scenarios", str(tmp_path / "none")]) == 1
    assert "No replay scenarios" in capsys.readouterr().out
