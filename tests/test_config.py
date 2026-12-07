"""Tests for Fifi configuration loading and overrides."""

from __future__ import annotations

from pathlib import Path

from fifi.config import FifiConfig


def test_default_config_is_thermal_and_safety_conservative() -> None:
    cfg = FifiConfig.load(Path("nonexistent_config.yaml"))
    assert cfg.llm.model == "gemma4:e2b"
    assert cfg.llm.num_ctx <= 4096
    assert cfg.llm.think is False
    assert cfg.deep_llm.model == "gemma4:e2b"
    assert cfg.deep_llm.think is True
    assert cfg.deep_llm.max_tokens == 768
    assert cfg.stt.provider == "faster_whisper"
    assert cfg.live.model == "gemini-3.1-flash-live-preview"
    assert cfg.live.vision_model == "gemini-3.6-flash"
    assert cfg.gestures.enabled is False
    assert cfg.overlay.expanded_by_default is False
    assert cfg.stt.device == "cpu"
    assert cfg.stt.compute_type == "int8"
    assert cfg.stt.model_size == "small.en"
    assert cfg.stt.beam_size == 2
    assert cfg.audio.barge_in_rms_threshold == 0.0075
    assert cfg.audio.speech_rms_threshold == 0.0021
    assert cfg.tts.enabled is True
    assert cfg.tts.fillers_enabled is True
    assert cfg.tts.filler_delay_ms == 650
    assert cfg.llm.timeout_seconds <= 25.0
    assert cfg.audio.activation_mode == "continuous"
    assert cfg.audio.silence_timeout_sec >= 1.0
    assert cfg.audio.wake_engine == "phrase_vad"
    assert cfg.audio.wake_word == "hey_fifi"
    assert cfg.safety.allow_delete is False
    assert cfg.safety.confirm_destructive is True
    assert cfg.mcp.enabled is True
    assert cfg.mcp.playwright_enabled is True
    assert cfg.mcp.windows_enabled is True
    assert cfg.mcp.playwright_cdp_url == "http://127.0.0.1:9222"
    assert cfg.mcp.playwright_window_mode == "fullscreen"
    assert cfg.mcp.snapshot_max_chars == 1800
    assert "Snapshot" in cfg.mcp.windows_tools
    assert "PowerShell" not in cfg.mcp.windows_tools


def test_yaml_and_env_overrides(tmp_path: Path, monkeypatch: object) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        "llm:\n  model: qwen3:4b\naudio:\n  activation_mode: continuous\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("FIFI_SAFETY__ALLOW_DELETE", "true")  # type: ignore[attr-defined]

    cfg = FifiConfig.load(cfg_file)
    assert cfg.llm.model == "qwen3:4b"
    assert cfg.audio.activation_mode == "continuous"
    assert cfg.safety.allow_delete is True
