"""Tests for Fifi configuration loading and overrides."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fifi.config import FifiConfig


def test_default_config_is_thermal_and_safety_conservative() -> None:
    cfg = FifiConfig.load(Path("nonexistent_config.yaml"))
    assert cfg.live.model == "gemini-4-live"
    assert cfg.live.vision_model == "gemini-3.6-flash"
    assert cfg.gestures.enabled is False
    assert cfg.overlay.expanded_by_default is False
    assert cfg.audio.barge_in_rms_threshold == 0.0075
    assert cfg.audio.speech_rms_threshold == 0.0021
    assert cfg.audio.activation_mode == "continuous"
    assert cfg.audio.silence_timeout_sec >= 1.0
    assert cfg.audio.wake_word == "hey_fifi"
    assert cfg.safety.allow_delete is False
    assert cfg.safety.confirm_destructive is True
    assert cfg.mcp.enabled is True
    assert cfg.mcp.playwright_enabled is True
    assert cfg.mcp.windows_enabled is True
    assert cfg.mcp.playwright_cdp_url == "http://127.0.0.1:9222"
    assert cfg.mcp.playwright_window_mode == "fullscreen"
    assert cfg.mcp.snapshot_max_chars == 1800
    assert cfg.computer_use.intent_confidence_threshold == 0.80
    assert "Snapshot" in cfg.mcp.windows_tools
    assert "PowerShell" not in cfg.mcp.windows_tools


def test_yaml_and_env_overrides(tmp_path: Path, monkeypatch: object) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        "live:\n  voice_name: Puck\naudio:\n  activation_mode: continuous\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("FIFI_SAFETY__ALLOW_DELETE", "true")  # type: ignore[attr-defined]

    cfg = FifiConfig.load(cfg_file)
    assert cfg.live.voice_name == "Puck"
    assert cfg.audio.activation_mode == "continuous"
    assert cfg.safety.allow_delete is True


def test_dotenv_is_single_source_of_truth_for_models(tmp_path: Path, monkeypatch: Any) -> None:
    from fifi.config import _resolve_dotenv_path

    for key in (
        "VOICE_MODEL",
        "PLANNER_PROVIDER",
        "PLANNER_MODEL",
        "COMPUTER_USE_PROVIDER",
        "COMPUTER_USE_MODEL",
    ):
        monkeypatch.delenv(key, raising=False)

    app_dir = tmp_path / "app"
    other_cwd = tmp_path / "elsewhere"
    app_dir.mkdir()
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)

    env_file = app_dir / ".env"
    # Even if a stale PLANNER_PROVIDER stays in .env, editing PLANNER_MODEL wins cleanly.
    env_file.write_text(
        "VOICE_MODEL=gemini-custom-voice\n"
        "PLANNER_PROVIDER=external\n"
        "PLANNER_MODEL=opencode/muse-ember-1.1-free#max\n",
        encoding="utf-8",
    )
    cfg = FifiConfig.load(app_dir / "config.yaml")
    assert cfg.live.model == "gemini-custom-voice"
    assert cfg.computer_use.provider == "opencode"
    assert cfg.computer_use.model == "opencode/muse-ember-1.1-free#max"

    env_file.write_text(
        "VOICE_MODEL=gemini-4-live\nPLANNER_MODEL=gemini-4-live\n",
        encoding="utf-8",
    )
    cfg2 = FifiConfig.load(app_dir / "config.yaml")
    assert cfg2.computer_use.provider == "gemini"
    assert cfg2.computer_use.model == "gemini-4-live"

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    assert _resolve_dotenv_path().name == ".env"
