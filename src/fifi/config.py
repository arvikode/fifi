"""Configuration models and YAML/environment loader for Fifi."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class LLMConfig(BaseModel):
    """Settings for a model-independent LLM provider."""

    provider: Literal["openai_compatible"] = "openai_compatible"
    base_url: str = "http://127.0.0.1:11434/v1"
    model: str = "gemma4:e2b"
    api_key: str = "ollama"
    temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    max_tokens: int = Field(default=256, ge=1)
    num_ctx: int = Field(default=4096, ge=512)
    keep_alive: str = "10m"
    think: bool | None = False
    timeout_seconds: float = Field(default=25.0, gt=0.0)


def _default_deep_llm() -> LLMConfig:
    return LLMConfig(
        model="gemma4:e2b",
        temperature=0.2,
        max_tokens=768,
        num_ctx=4096,
        keep_alive="10m",
        think=True,
        timeout_seconds=60.0,
    )


class GeminiLiveConfig(BaseModel):
    """Settings for real-time Project Astra Gemini Live voice and screen vision."""

    enabled: bool = True
    api_key: str = ""
    model: str = "gemini-3.1-flash-live-preview"
    fallback_models: list[str] = Field(
        default_factory=lambda: [
            "gemini-4-live",
            "gemini-2.5-flash-native-audio-latest",
            "gemini-3.8-live",
        ]
    )
    vision_model: str = "gemini-3.6-flash"
    voice_name: str = "Aoede"
    stream_vision_fps: float = Field(default=1.0, gt=0.1, le=2.0)
    vision_max_width: int = Field(default=1024, ge=480, le=1920)
    vision_jpeg_quality: int = Field(default=75, ge=40, le=95)


class STTConfig(BaseModel):
    """Settings for local offline speech-to-text fallback."""

    provider: Literal["faster_whisper"] = "faster_whisper"
    model_size: str = "small.en"
    device: str = "cpu"
    compute_type: str = "int8"
    cpu_threads: int = Field(default=6, ge=0)
    language: str | None = "en"
    beam_size: int = Field(default=2, ge=1)
    vad_filter: bool = True
    initial_prompt: str | None = None
    hotwords: str | None = "Fifi, Hey Fifi"
    download_root: Path | None = None


class TTSConfig(BaseModel):
    """Settings for local low-latency offline text-to-speech playback."""

    enabled: bool = True
    provider: Literal["kokoro", "sapi", "auto"] = "auto"
    voice: str = "af_heart+af_bella"
    kokoro_model_file: str = "kokoro-v1.0.onnx"
    length_scale: float = Field(default=0.98, ge=0.5, le=2.0)
    fillers_enabled: bool = True
    filler_delay_ms: int = Field(default=650, ge=0, le=10000)
    download_root: Path | None = None


class AudioConfig(BaseModel):
    """Settings for microphone capture, VAD gating, and wake-word detection."""

    sample_rate: int = 16000
    chunk_samples: int = 640
    device_index: int | None = None
    wake_engine: Literal["phrase_vad", "openwakeword"] = "phrase_vad"
    wake_word: str = "hey_fifi"
    wake_phrases: list[str] = Field(default_factory=lambda: ["hey fifi", "fifi"])
    wake_model_path: Path | None = None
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
    interim_interval_sec: float = Field(default=0.0, ge=0.0)
    pre_roll_sec: float = Field(default=0.60, ge=0.0)
    wake_chime: bool = True
    speaker_verify_enabled: bool = True
    speaker_verify_threshold: float = Field(default=0.40, ge=0.1, le=0.95)
    speaker_verify_mode: Literal["always", "when_media_playing", "off"] = "when_media_playing"


class OverlayConfig(BaseModel):
    """Settings for the always-on-top animated desktop overlay."""

    anchor: Literal["top_center", "bottom_center"] = "top_center"
    margin_px: int = Field(default=16, ge=0)
    transcript_hold_sec: float = Field(default=8.0, ge=0.5)
    opacity: float = Field(default=0.96, ge=0.2, le=1.0)
    expanded_by_default: bool = False


class GestureConfig(BaseModel):
    """Settings for toggleable CPU-only 2-hand webcam gesture controls (0 MB VRAM)."""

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


class FifiConfig(BaseSettings):
    """Top-level Fifi configuration loaded from YAML, .env, and env vars."""

    model_config = SettingsConfigDict(
        env_prefix="FIFI_",
        env_nested_delimiter="__",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    live: GeminiLiveConfig = Field(default_factory=GeminiLiveConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    deep_llm: LLMConfig = Field(default_factory=_default_deep_llm)
    stt: STTConfig = Field(default_factory=STTConfig)
    tts: TTSConfig = Field(default_factory=TTSConfig)
    audio: AudioConfig = Field(default_factory=AudioConfig)
    overlay: OverlayConfig = Field(default_factory=OverlayConfig)
    gestures: GestureConfig = Field(default_factory=GestureConfig)
    mcp: MCPConfig = Field(default_factory=MCPConfig)
    safety: SafetyConfig = Field(default_factory=SafetyConfig)
    debug: bool = False
    memory_path: Path | None = None

    @classmethod
    def load(cls, config_path: Path | None = None) -> FifiConfig:
        """Load settings from an explicit YAML file (or ./config.yaml) plus env overrides."""
        resolved = config_path if config_path is not None else Path("config.yaml")
        yaml_data: dict[str, Any] = {}
        if resolved.exists():
            raw = yaml.safe_load(resolved.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                yaml_data = raw
        cfg = cls(**yaml_data)
        if not cfg.live.api_key:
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
        return cfg
