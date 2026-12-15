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
    stream_vision_fps: float = Field(default=2.0, gt=0.1, le=5.0)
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


_GEMINI_PLANNER_PROVIDERS = frozenset(
    {"gemini", "gemini-live", "gemini_live", "gemini-chat", "gemini_chat"}
)

_PROVIDER_KEY_ENV: dict[str, tuple[str, ...]] = {
    "claude": ("ANTHROPIC_API_KEY",),
    "anthropic": ("ANTHROPIC_API_KEY",),
    "opencode": ("OPENCODE_API_KEY", "OPEN_CODE"),
    "openai": ("OPENAI_API_KEY",),
    "nvidia": ("NVIDIA_API_KEY", "NVIDIA"),
    "openrouter": ("OPENROUTER_API_KEY", "OPEN_ROUTER"),
}


def _strip_dotenv_value(raw: str) -> str:
    """Unquote a `.env` value while discarding unquoted whitespace-preceded `# comments`."""
    val = raw.strip()
    if not val:
        return ""
    if val[0] in {'"', "'"} and len(val) >= 2:
        quote = val[0]
        end = val.find(quote, 1)
        if end != -1:
            return val[1:end].strip()
    for idx, ch in enumerate(val):
        if ch == "#" and idx > 0 and val[idx - 1].isspace():
            val = val[:idx].strip()
            break
    return val.strip("\"'").strip()


def _parse_dotenv(env_file: Path) -> dict[str, str]:
    """Read key=value entries from a `.env` file cleanly."""
    if not env_file.is_file():
        return {}
    entries: dict[str, str] = {}
    for line in env_file.read_text(encoding="utf-8-sig").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[len("export ") :].strip()
        if "=" not in stripped:
            continue
        key, raw_val = stripped.split("=", 1)
        clean_key = key.lstrip("\ufeff").strip()
        clean_val = _strip_dotenv_value(raw_val)
        if clean_key and clean_val:
            entries[clean_key] = clean_val
    return entries


def _resolve_dotenv_path(config_path: Path | None = None) -> Path:
    """Locate `.env` in CWD, config directory, or repository root outside tests."""
    cwd_env = Path(".env")
    if cwd_env.is_file():
        return cwd_env
    if config_path is not None:
        sibling = config_path.parent / ".env"
        if sibling.is_file():
            return sibling
    if "PYTEST_CURRENT_TEST" not in os.environ:
        repo_env = Path(__file__).resolve().parents[2] / ".env"
        if repo_env.is_file():
            return repo_env
    return cwd_env


def _infer_planner_provider(planner_model: str, provider_env: str) -> str:
    """Derive effective planner provider when editing `PLANNER_MODEL` in `.env`."""
    prov = provider_env.strip().lower()
    low = planner_model.strip().lower()
    if low.startswith("opencode/"):
        return "opencode"
    if low.startswith("ollama/"):
        return "ollama"
    if low in {"external", "antigravity", "agent"}:
        return "external"
    if low.startswith("openrouter/") and prov != "custom":
        return "openrouter"
    if low.startswith("nvidia/") and prov not in {"openrouter", "custom"}:
        return "nvidia"
    if (low.startswith(("gpt-", "o1", "o3", "o4")) or low.startswith("openai/")) and prov not in {
        "openrouter",
        "custom",
    }:
        return "openai"
    if low.startswith("gemini") and prov not in {"gemini-chat", "openrouter", "custom"}:
        return "gemini"
    return provider_env


def _read_env_setting(*names: str, dotenv: dict[str, str] | None = None) -> str:
    """Return the first non-empty setting from process env or `.env`."""
    for name in names:
        env_val = os.environ.get(name, "").strip()
        if env_val:
            return env_val
    file_vals = dotenv if dotenv is not None else _parse_dotenv(_resolve_dotenv_path())
    for name in names:
        file_val = file_vals.get(name, "").strip()
        if file_val:
            return file_val
    return ""


class ComputerUseConfig(BaseModel):
    """Model-agnostic desktop task planner settings."""

    enabled: bool = True
    provider: str = "gemini"
    model: str = "gemini-4-live"
    base_url: str = ""
    api_key: str = ""  # Optional dedicated key; Gemini falls back to GEMINI_API_KEY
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
        dotenv = _parse_dotenv(_resolve_dotenv_path(resolved))

        # Simple `.env` / environment overrides for voice (STT/TTS) and planner models.
        voice_model = _read_env_setting("VOICE_MODEL", dotenv=dotenv)
        if voice_model:
            cfg.live.model = voice_model
        voice_vision = _read_env_setting("VOICE_VISION_MODEL", dotenv=dotenv)
        if voice_vision:
            cfg.live.vision_model = voice_vision
        voice_name = _read_env_setting("VOICE_NAME", dotenv=dotenv)
        if voice_name:
            cfg.live.voice_name = voice_name

        planner_provider_env = _read_env_setting(
            "PLANNER_PROVIDER", "COMPUTER_USE_PROVIDER", dotenv=dotenv
        )
        if planner_provider_env:
            cfg.computer_use.provider = planner_provider_env
            yaml_cu = yaml_data.get("computer_use")
            has_yaml_model = isinstance(yaml_cu, dict) and bool(yaml_cu.get("model"))
            if not has_yaml_model:
                cfg.computer_use.model = ""

        planner_model = _read_env_setting(
            "PLANNER_MODEL", "COMPUTER_USE_MODEL", dotenv=dotenv
        )
        if planner_model:
            cfg.computer_use.model = planner_model
            inferred = _infer_planner_provider(planner_model, planner_provider_env)
            if inferred:
                cfg.computer_use.provider = inferred

        planner_base_url = _read_env_setting(
            "PLANNER_BASE_URL", "COMPUTER_USE_BASE_URL", dotenv=dotenv
        )
        if planner_base_url:
            cfg.computer_use.base_url = planner_base_url

        if not cfg.live.api_key:
            voice_key = _read_env_setting("VOICE_API_KEY", "GEMINI_API_KEY", dotenv=dotenv)
            if voice_key:
                cfg.live.api_key = voice_key

        if not cfg.computer_use.api_key:
            provider_key_names = _PROVIDER_KEY_ENV.get(
                cfg.computer_use.provider.strip().lower(), ()
            )
            planner_keys: list[str] = [
                *provider_key_names,
                "PLANNER_API_KEY",
                "COMPUTER_USE_API_KEY",
            ]
            cu_prov = cfg.computer_use.provider.strip().lower()
            if cu_prov in _GEMINI_PLANNER_PROVIDERS:
                planner_keys.extend(["GEMINI_COMPUTER_USE_API_KEY", "GEMINI_API_KEY"])
            cu_key = _read_env_setting(*planner_keys, dotenv=dotenv)
            if not cu_key and cu_prov in _GEMINI_PLANNER_PROVIDERS:
                cu_key = cfg.live.api_key
            if cu_key:
                cfg.computer_use.api_key = cu_key

        return cfg
