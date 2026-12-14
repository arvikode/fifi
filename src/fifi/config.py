"""Configuration models and loader for Fifi."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class GeminiLiveConfig(BaseModel):
    """Settings for voice provider (Gemini Live by default)."""

    enabled: bool = True
    api_key: str = ""
    model: str = "gemini-4-live"
    fallback_models: list[str] = Field(
        default_factory=lambda: [
            "gemini-3.1-flash-live-preview",
            "gemini-2.5-flash-native-audio-latest",
            "gemini-3.8-live",
        ]
    )
    vision_model: str = "gemini-3.6-flash"
    voice_name: str = "Aoede"
    stream_vision_fps: float = Field(default=1.0, gt=0.1, le=2.0)
    vision_max_width: int = Field(default=1024, ge=480, le=1920)
    vision_jpeg_quality: int = Field(default=75, ge=40, le=95)


class AudioConfig(BaseModel):
    """Settings for microphone capture and wake-word detection."""

    sample_rate: int = 16000
    chunk_samples: int = 640
    device_index: int | None = None
    wake_word: str = "hey_fifi"
    wake_phrases: list[str] = Field(default_factory=lambda: ["hey fifi", "fifi"])
    wake_threshold: float = Field(default=0.45, ge=0.0, le=1.0)
    vad_threshold: float = Field(default=0.42, ge=0.0, le=1.0)
    activation_mode: Literal["wake_word", "continuous", "push_to_talk"] = "continuous"
    speech_rms_threshold: float = Field(default=0.0021, ge=0.0, le=1.0)
    barge_in_enabled: bool = True
    barge_in_rms_threshold: float = Field(default=0.0075, ge=0.002, le=1.0)
    silence_timeout_sec: float = Field(default=1.25, gt=0.1)
    extended_silence_timeout_sec: float = Field(default=2.6, gt=0.2)
    max_utterance_sec: float = Field(default=18.0, gt=1.0)
    followup_window_sec: float = Field(default=10.0, ge=0.0)
    pre_roll_sec: float = Field(default=0.60, ge=0.0)
    wake_chime: bool = True
    speaker_verify_enabled: bool = True
    speaker_verify_threshold: float = Field(default=0.30, ge=0.1, le=0.95)
    speaker_verify_mode: Literal["always", "permissive", "when_media_playing", "off"] = "permissive"


class OverlayConfig(BaseModel):
    """Settings for the always-on-top animated desktop overlay."""

    anchor: Literal["top_center", "bottom_center"] = "top_center"
    margin_px: int = Field(default=16, ge=0)
    transcript_hold_sec: float = Field(default=8.0, ge=0.5)
    opacity: float = Field(default=0.96, ge=0.2, le=1.0)
    expanded_by_default: bool = False


class GestureConfig(BaseModel):
    """Settings for toggleable CPU-only 2-hand webcam gesture controls."""

    enabled: bool = False
    camera_index: int = Field(default=0, ge=0)
    num_hands: int = Field(default=2, ge=1, le=2)
    fps: float = Field(default=8.0, gt=0.5, le=30.0)
    adaptive_fps: bool = True
    idle_fps: float = Field(default=4.0, gt=0.5, le=30.0)
    priority_fps: float = Field(default=12.0, gt=0.5, le=30.0)
    min_confidence: float = Field(default=0.50, ge=0.2, le=0.95)
    near_miss_confidence: float = Field(default=0.32, ge=0.1, le=0.9)
    confirm_frames: int = Field(default=2, ge=1, le=10)
    cooldown_sec: float = Field(default=1.6, ge=0.2)
    pointer_enabled: bool = True
    scroll_enabled: bool = True
    pinch_ratio_threshold: float = Field(default=0.38, ge=0.15, le=0.8)
    swipe_distance_threshold: float = Field(default=0.095, ge=0.04, le=0.45)
    push_scale_threshold: float = Field(default=1.13, ge=1.04, le=1.6)
    click_cooldown_sec: float = Field(default=0.85, ge=0.2)
    scroll_cooldown_sec: float = Field(default=0.42, ge=0.15)
    window_gesture_cooldown_sec: float = Field(default=1.1, ge=0.3)
    app_switch_cooldown_sec: float = Field(default=0.85, ge=0.25)
    low_light_luma: float = Field(default=35.0, ge=0.0, le=255.0)
    model_path: Path | None = None


class SafetyConfig(BaseModel):
    """Guardrails for destructive OS and filesystem actions."""

    allow_delete: bool = False
    confirm_destructive: bool = True


class MCPConfig(BaseModel):
    """Settings for Playwright MCP and Windows UIA MCP automation servers."""

    enabled: bool = True
    playwright_enabled: bool = True
    windows_enabled: bool = True
    playwright_command: str | None = None
    playwright_browser: Literal["chrome", "msedge"] = "chrome"
    playwright_user_data_dir: Path | None = None
    playwright_output_dir: Path | None = None
    playwright_cdp_url: str | None = "http://127.0.0.1:9222"
    playwright_use_extension: bool = False
    playwright_window_mode: Literal["fullscreen", "maximized", "normal"] = "fullscreen"
    playwright_headless: bool = False
    search_engine: Literal["duckduckgo", "google", "bing"] = "duckduckgo"
    windows_tools: list[str] = Field(
        default_factory=lambda: [
            "Snapshot",
            "App",
            "Click",
            "Type",
            "Scroll",
            "Shortcut",
            "WaitFor",
        ]
    )
    snapshot_max_chars: int = Field(default=1800, ge=400, le=8000)
    call_timeout_seconds: float = Field(default=30.0, gt=1.0)


class ComputerUseConfig(BaseModel):
    """Gemini Computer Use settings for spatial/unlabeled UI tasks."""

    enabled: bool = True
    provider: str = "gemini"
    # The planner currently shares the Live model.  A dedicated Computer Use
    # model can be swapped in here later without touching the architecture.
    model: str = "gemini-4-live"
    api_key: str = ""  # Optional separate key; falls back to GEMINI_API_KEY
    environment: Literal["browser", "desktop", "mobile"] = "desktop"
    safety_policy: str = "default"
    fallback_enabled: bool = True
    confidence_threshold: float = 0.75
    intent_confidence_threshold: float = Field(default=0.80, ge=0.0, le=1.0)
    max_turns: int = 50
    timeout_seconds: float = 30.0


class FifiConfig(BaseSettings):
    """Top-level Fifi configuration loaded from config.yaml and .env."""

    model_config = SettingsConfigDict(
        env_prefix="FIFI_",
        env_nested_delimiter="__",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    live: GeminiLiveConfig = Field(default_factory=GeminiLiveConfig)
    audio: AudioConfig = Field(default_factory=AudioConfig)
    overlay: OverlayConfig = Field(default_factory=OverlayConfig)
    gestures: GestureConfig = Field(default_factory=GestureConfig)
    mcp: MCPConfig = Field(default_factory=MCPConfig)
    safety: SafetyConfig = Field(default_factory=SafetyConfig)
    computer_use: ComputerUseConfig = Field(default_factory=ComputerUseConfig)
    debug: bool = False
    memory_path: Path | None = None

    @classmethod
    def load(cls, config_path: Path | None = None) -> FifiConfig:
        """Load from config.yaml plus .env / environment overrides."""
        resolved = config_path if config_path is not None else Path("config.yaml")
        yaml_data: dict[str, Any] = {}
        if resolved.exists():
            raw = yaml.safe_load(resolved.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                yaml_data = raw
        cfg = cls(**yaml_data)
        
        # Load API key for voice provider
        if not cfg.live.api_key:
            # Try generic VOICE_API_KEY first
            env_key = os.environ.get("VOICE_API_KEY", "").strip()
            if not env_key:
                env_file = Path(".env")
                if env_file.is_file():
                    for ln in env_file.read_text(encoding="utf-8").splitlines():
                        s = ln.strip()
                        if s.startswith("VOICE_API_KEY="):
                            env_key = s.split("=", 1)[1].strip().strip("\"'")
                            break
            
            # Fall back to GEMINI_API_KEY (backward compatibility + provider-specific)
            if not env_key:
                env_key = os.environ.get("GEMINI_API_KEY", "").strip()
                if not env_key:
                    env_file = Path(".env")
                    if env_file.is_file():
                        for ln in env_file.read_text(encoding="utf-8").splitlines():
                            s = ln.strip()
                            if s.startswith("GEMINI_API_KEY="):
                                env_key = s.split("=", 1)[1].strip().strip("\"'")
                                break
            
            if env_key:
                cfg.live.api_key = env_key
        
        # Load COMPUTER_USE_API_KEY (or provider-specific key, or fall back to GEMINI_API_KEY)
        if not cfg.computer_use.api_key:
            cu_key = ""
            
            # Check provider-specific key first (for backward compatibility and explicit usage)
            if cfg.computer_use.provider == "claude":
                # Try ANTHROPIC_API_KEY for Claude
                cu_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
                if not cu_key:
                    env_file = Path(".env")
                    if env_file.is_file():
                        for ln in env_file.read_text(encoding="utf-8").splitlines():
                            s = ln.strip()
                            if s.startswith("ANTHROPIC_API_KEY="):
                                cu_key = s.split("=", 1)[1].strip().strip("\"'")
                                break
            
            # Try generic COMPUTER_USE_API_KEY
            if not cu_key:
                cu_key = os.environ.get("COMPUTER_USE_API_KEY", "").strip()
                if not cu_key:
                    env_file = Path(".env")
                    if env_file.is_file():
                        for ln in env_file.read_text(encoding="utf-8").splitlines():
                            s = ln.strip()
                            if s.startswith("COMPUTER_USE_API_KEY="):
                                cu_key = s.split("=", 1)[1].strip().strip("\"'")
                                break
            
            # Try legacy GEMINI_COMPUTER_USE_API_KEY (backward compatibility)
            if not cu_key:
                cu_key = os.environ.get("GEMINI_COMPUTER_USE_API_KEY", "").strip()
                if not cu_key:
                    env_file = Path(".env")
                    if env_file.is_file():
                        for ln in env_file.read_text(encoding="utf-8").splitlines():
                            s = ln.strip()
                            if s.startswith("GEMINI_COMPUTER_USE_API_KEY="):
                                cu_key = s.split("=", 1)[1].strip().strip("\"'")
                                break
            
            # Fall back to shared GEMINI_API_KEY if no dedicated key
            if not cu_key:
                cu_key = cfg.live.api_key or os.environ.get("GEMINI_API_KEY", "").strip()
                if not cu_key:
                    env_file = Path(".env")
                    if env_file.is_file():
                        for ln in env_file.read_text(encoding="utf-8").splitlines():
                            s = ln.strip()
                            if s.startswith("GEMINI_API_KEY="):
                                cu_key = s.split("=", 1)[1].strip().strip("\"'")
                                break
            
            if cu_key:
                cfg.computer_use.api_key = cu_key
        
        return cfg
