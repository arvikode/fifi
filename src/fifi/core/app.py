"""Desktop orchestrator — Voice agent with 3-tier automation."""

from __future__ import annotations

import contextlib
import json
import os
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import numpy as np
from numpy.typing import NDArray
from PySide6.QtCore import QtMsgType, qInstallMessageHandler
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication, QSystemTrayIcon

from fifi.audio.capture import MicStream, list_input_devices, play_wake_chime
from fifi.audio.speaker import SpeakerVerifier, WindowsAudioMeter
from fifi.audio.voice_gate import enroll_from_recordings
from fifi.config import FifiConfig
from fifi.core.episodic_memory import EpisodicMemoryStore
from fifi.core.improvement import ImprovementEntry, ImprovementStore
from fifi.core.memory import UserMemoryStore
from fifi.core.notes import NoteManager
from fifi.core.planner_trace import PlannerTraceEvent, compact_text
from fifi.core.recorder import SessionRecorder
from fifi.core.session_log import SessionLogger
from fifi.core.skills import SkillKnowledgeStore
from fifi.core.task_manager import TaskManager
from fifi.core.vault import DpapiCipher, PiiVault, SessionConsent, message_box_consent
from fifi.core.winevent import WinEventWatcher
from fifi.core.world_state import WorldStateTracker
from fifi.events import (
    ActionEvent,
    AgentState,
    AudioLevelEvent,
    BargeInEvent,
    ErrorEvent,
    EventBus,
    GestureEvent,
    ResponseChunkEvent,
    ResponseEvent,
    StateChangedEvent,
    TranscriptEvent,
    WakeDetectedEvent,
)
from fifi.live import GeminiLiveAgent
from fifi.tools.cua_bridge import CuaDriverBridge
from fifi.tools.fifi_harness import FifiHarness
from fifi.tools.screen import ScreenAwarenessEngine

if TYPE_CHECKING:
    from fifi.providers.computer_use_gemini import GeminiComputerUseProvider
    from fifi.tools.mcp_bridge import MCPToolBridge
from fifi.ui.overlay import OverlayWindow, TargetIndicatorOverlay
from fifi.ui.planner_debug import PlannerDebugWindow
from fifi.ui.tray import FifiTray
from fifi.vision import (
    GestureObservation,
    GesturePipeline,
    move_cursor_normalized,
    pause_active_media,
    perform_mouse_click,
    perform_mouse_scroll,
    perform_window_gesture,
    render_gesture_debug_jpeg,
)

_MODES: tuple[Literal["wake_word", "continuous", "push_to_talk"], ...] = (
    "wake_word",
    "continuous",
    "push_to_talk",
)


def create_voice_task_trace_listener(
    live_agent: GeminiLiveAgent,
) -> Callable[[PlannerTraceEvent], None]:
    """Build trace listener keeping Gemini Live synced silently during active voice tasks."""
    watch_lock = threading.Lock()
    last_watch_prompt_at = -1000.0

    def _on_voice_task_trace(ev: PlannerTraceEvent) -> None:
        nonlocal last_watch_prompt_at
        if not live_agent.has_active_voice_task:
            return
        if ev.phase == "action_finished" and ev.actions:
            act = ev.actions[0]
            compact_args = compact_text(json.dumps(act.args, default=str), 80)
            step_line = (
                f"Turn {ev.turn_index}: {act.tool}({compact_args}) -> {ev.received_short}"
            )
            out_low = (act.output or "").lower()
            anomalous = (
                not act.ok
                or (
                    ev.turn_index >= 2
                    and (
                        "[warn:" in out_low
                        or "[stop:" in out_low
                        or "no click was made" in out_low
                    )
                )
            )
            now = time.monotonic()
            should_prompt = False
            if anomalous:
                with watch_lock:
                    if (now - last_watch_prompt_at) >= 18.0:
                        last_watch_prompt_at = now
                        should_prompt = True
            if should_prompt:
                live_agent.notify_background_event(
                    f"[TASK WATCH CHECKPOINT] {ev.task_id} hit an issue on {step_line}. "
                    "Check your live video stream: if a wrong window, modal, or missed target "
                    "is visible, call nudge_task(feedback=...) immediately to steer the planner."
                )
            else:
                live_agent.notify_background_context(step_line)
            return
        if ev.phase != "task_finished":
            return
        state = ev.task_state.lower()
        if state in {"done", "failed", "cancelled"}:
            live_agent.clear_active_voice_task()
        if state == "waiting_for_user":
            q = ev.question or ev.decision_summary
            msg = f"Task {ev.task_id} paused and needs the user: {q}"
        elif state == "done":
            msg = (
                f"Task {ev.task_id} DONE: {ev.decision_summary}. Sanity-check your latest live "
                "desktop frame before confirming to the user; only re-run start_task if the "
                "requested result is visibly missing."
            )
        else:
            msg = f"Task {ev.task_id} {state.upper()}: {ev.decision_summary}"
        live_agent.notify_background_event(msg)

    return _on_voice_task_trace


def _build_planner_context(
    *,
    config: FifiConfig,
    harness: FifiHarness,
    mcp_bridge: MCPToolBridge | None,
    memory: UserMemoryStore,
    episodic: EpisodicMemoryStore,
    skills: SkillKnowledgeStore,
    log: SessionLogger,
    goal: str,
) -> str:
    del memory  # Spoken voice persona context belongs to Live chat, not action planning.
    parts: list[str] = []
    screen_context = harness.planner_screen_context(max_chars=1800)
    if screen_context.strip():
        parts.append(
            "LIVE ACCESSIBILITY OBSERVATION (current foreground window):\n"
            f"{screen_context}"
        )
    foreground = harness.foreground_process_name().lower()
    target_browser = config.mcp.playwright_browser.lower()
    if (
        mcp_bridge is not None
        and mcp_bridge.playwright_enabled
        and target_browser in foreground
        and mcp_bridge.playwright_active
    ):
        try:
            browser_context = mcp_bridge.refresh_browser_context(force=False)
        except Exception as exc:
            log.log(f"[FIFI BROWSER] Planner context refresh failed: {exc}")
            browser_context = {}
        if browser_context:
            parts.append(
                "LIVE BROWSER STATE (Playwright observation): "
                + json.dumps(browser_context, ensure_ascii=True)[:1100]
            )
        else:
            log.log(
                "[FIFI BROWSER] Playwright is active but no page context was "
                "available to the task planner."
            )
            parts.append(
                "BROWSER OBSERVATION: the active Playwright session has no page "
                "context; do not assume the requested page or control is open."
            )
    elif target_browser in foreground:
        parts.append(
            "BROWSER OBSERVATION: Playwright is not attached to the visible "
            "browser. Use the screenshot and live accessibility observation; do "
            "not treat a separate managed browser page as the visible window."
        )
    win_titles = [
        line.split(": ", 1)[-1]
        for line in screen_context.splitlines()
        if line.startswith("OPEN WINDOWS:")
    ]
    with contextlib.suppress(Exception):
        skill_ctx = skills.select_prompt_context(
            goal,
            active_app=foreground,
            open_windows=win_titles,
            max_chars=700,
        )
        if "**Edit this file to describe your own environment.**" not in skill_ctx:
            parts.append(skill_ctx)
        else:
            # Drop unedited starter template block if other specific skills sit after it.
            kept_blocks = [
                blk
                for blk in skill_ctx.split("\n[")
                if "**Edit this file to describe your own environment.**" not in blk
            ]
            cleaned_skill_ctx = "\n[".join(kept_blocks).strip()
            if cleaned_skill_ctx and cleaned_skill_ctx != "Workflow skills & context:":
                parts.append(cleaned_skill_ctx)
    with contextlib.suppress(Exception):
        parts.append(episodic.render_prompt_context(goal, max_chars=450))
    return "\n".join(part for part in parts if part.strip())[:2800]


def _build_task_manager(
    *,
    config: FifiConfig,
    harness: FifiHarness,
    mcp_bridge: MCPToolBridge | None,
    computer_use: GeminiComputerUseProvider | None,
    memory: UserMemoryStore,
    episodic: EpisodicMemoryStore,
    skills: SkillKnowledgeStore,
    log: SessionLogger,
) -> TaskManager | None:
    """Create the background TaskManager from configured CU or chat planner."""
    from fifi.core.cu_planner import (
        PLANNER_PROVIDERS,
        CaptureLike,
        ChatCompletionsPlanner,
        ComputerUsePlanner,
        PlannerProvider,
        build_complete_fn,
        build_opencode_complete_fn,
        find_opencode_cli,
    )
    from fifi.core.task_loop import Planner
    from fifi.tools.fifi_harness import HarnessStepExecutor

    def _capture_for_planner() -> CaptureLike | None:
        return harness.capture_screen()

    def _planner_context(goal: str) -> str:
        return _build_planner_context(
            config=config,
            harness=harness,
            mcp_bridge=mcp_bridge,
            memory=memory,
            episodic=episodic,
            skills=skills,
            log=log,
            goal=goal,
        )

    provider_name = config.computer_use.provider.strip().lower()
    if not config.computer_use.enabled:
        return None
    planner_factory: Callable[[], Planner] | None = None
    external_mode = provider_name in {"external", "antigravity", "agent"}
    if external_mode:
        from fifi.core.external_bridge import ExternalBridgePlanner, clear_external_bridge

        clear_external_bridge()
        model_label = config.computer_use.model.strip() or "antigravity"

        def _check_external_abort() -> bool:
            if os.environ.get("FIFI_DISABLE_MOUSE_TAKEOVER") == "1":
                return False
            return harness.check_user_escape_abort()

        def _make_external_planner() -> Planner:
            return ExternalBridgePlanner(
                context_fn=_planner_context,
                cancel_poll_fn=_check_external_abort,
                model_label=model_label,
            )

        planner_factory = _make_external_planner
    elif (
        provider_name in {"gemini", "gemini-live", "gemini_live"}
        and not config.computer_use.base_url.strip()
        and computer_use is not None
    ):
        planner_provider = computer_use

        def _make_gemini_planner() -> Planner:
            return ComputerUsePlanner(
                planner_provider,
                _capture_for_planner,
                context_fn=_planner_context,
                foreground_fn=harness.foreground_process_name,
                foreground_title_fn=harness.foreground_window_title,
                gmail_chat_active_fn=harness.gmail_chat_active_state,
                target_browser=config.mcp.playwright_browser,
                intent_confidence_threshold=config.computer_use.intent_confidence_threshold,
                model_name=config.computer_use.model,
                provider_name="gemini",
            )

        planner_factory = _make_gemini_planner
    else:
        preset = PLANNER_PROVIDERS.get(provider_name)
        resolved_url = config.computer_use.base_url.strip() or (
            preset.base_url if preset is not None else ""
        )
        resolved_model = config.computer_use.model.strip() or (
            preset.model if preset is not None else ""
        )
        requires_key = preset.requires_api_key if preset is not None else False
        default_key = preset.default_api_key if preset is not None else ""
        api_key = config.computer_use.api_key.strip()
        opencode_cli = (
            find_opencode_cli()
            if provider_name == "opencode" and not config.computer_use.base_url.strip()
            else None
        )
        complete_fn: Callable[[list[dict[str, Any]]], str] | None = None
        effective_provider = provider_name or "custom"
        if opencode_cli is not None and resolved_model:
            complete_fn = build_opencode_complete_fn(
                resolved_model,
                cli_path=opencode_cli,
                timeout=max(90.0, config.computer_use.timeout_seconds),
            )
            effective_provider = "opencode"
        elif resolved_url and resolved_model and (not requires_key or api_key):
            effective_spec = PlannerProvider(
                name=provider_name or "custom",
                base_url=resolved_url,
                model=resolved_model,
                requires_api_key=requires_key,
                default_api_key=default_key,
            )
            complete_fn = build_complete_fn(
                effective_spec,
                api_key,
                timeout=config.computer_use.timeout_seconds,
            )
            effective_provider = effective_spec.name

        if complete_fn is not None:
            bound_complete_fn = complete_fn

            def _make_chat_planner() -> Planner:
                return ChatCompletionsPlanner(
                    bound_complete_fn,
                    _capture_for_planner,
                    context_fn=_planner_context,
                    foreground_fn=harness.foreground_process_name,
                    foreground_title_fn=harness.foreground_window_title,
                    gmail_chat_active_fn=harness.gmail_chat_active_state,
                    target_browser=config.mcp.playwright_browser,
                    intent_confidence_threshold=config.computer_use.intent_confidence_threshold,
                    model_name=resolved_model,
                    provider_name=effective_provider,
                )

            planner_factory = _make_chat_planner

    if planner_factory is None:
        return None

    def _check_mouse_takeover() -> str | None:
        if os.environ.get("FIFI_DISABLE_MOUSE_TAKEOVER") == "1":
            return None
        if external_mode:
            # In external MCP mode, cursor moves come from the external MCP process.
            if harness.check_user_escape_abort():
                harness.reset_auto_cursor()
                return "Paused because you double-tapped Esc — handing control back to you."
            return None
        return harness.check_user_interrupt()

    manager = TaskManager(
        planner_factory,
        HarnessStepExecutor(harness),
        max_steps=max(24, int(config.computer_use.max_turns)),
        log=log.log,
        mouse_takeover_fn=_check_mouse_takeover,
        on_task_reset=harness.reset_auto_cursor,
    )
    harness.attach_task_manager(manager)
    log.log(
        f"[FIFI TASK] Planner ready ({config.computer_use.provider}: {config.computer_use.model})."
    )
    return manager


def _attach_target_indicator(harness: FifiHarness) -> TargetIndicatorOverlay:
    """Create the Skydive-style click-through target indicator and bind it to harness."""
    indicator = TargetIndicatorOverlay()
    harness.set_target_highlight_callback(indicator.show_target_signal.emit)
    with contextlib.suppress(Exception):
        harness.register_own_hwnd(int(indicator.winId()))
    return indicator


def _wire_planner_debug_window(
    window: PlannerDebugWindow,
    task_manager: TaskManager | None,
    harness: FifiHarness,
) -> None:
    """Connect direct text input, cancel, trace events, and HWND exclusion."""
    if task_manager is not None:
        task_manager.add_trace_listener(window.trace_signal.emit)

    def _on_prompt(text: str) -> None:
        if task_manager is None:
            window.append_system_note(
                "No planner is configured. Set PLANNER_PROVIDER / PLANNER_MODEL / "
                "VOICE_API_KEY / COMPUTER_USE_API_KEY in .env."
            )
            return
        msg = task_manager.submit_input(text)
        if (
            msg.startswith(("I couldn't", "No task", "Tell me"))
            or "is still running" in msg
        ):
            window.append_system_note(msg)

    def _on_cancel() -> None:
        if task_manager is not None:
            msg = task_manager.cancel()
            window.append_system_note(msg)

    window.prompt_submitted.connect(_on_prompt)
    window.cancel_requested.connect(_on_cancel)
    with contextlib.suppress(Exception):
        harness.register_own_hwnd(int(window.winId()))


def _init_computer_use(
    config: FifiConfig, log: SessionLogger
) -> GeminiComputerUseProvider | None:
    provider = config.computer_use.provider.strip().lower()
    if (
        not config.computer_use.enabled
        or provider not in {"gemini", "gemini-live", "gemini_live"}
        or bool(config.computer_use.base_url.strip())
    ):
        return None
    cu_key = config.computer_use.api_key or config.live.api_key
    if not cu_key:
        return None
    try:
        from fifi.providers.computer_use_gemini import GeminiComputerUseProvider

        cu = GeminiComputerUseProvider(
            api_key=cu_key,
            model=config.computer_use.model,
            environment=config.computer_use.environment,
            safety_policy=config.computer_use.safety_policy,
            log=log,
            timeout_seconds=config.computer_use.timeout_seconds,
        )
        log.log(f"[FIFI COMPUTER USE] Initialized {config.computer_use.model}")
        return cu
    except Exception as exc:
        log.log(f"[FIFI COMPUTER USE] Init failed: {exc}")
        return None


@dataclass(slots=True)
class _CoreRuntime:
    """Shared local stores, harness, world-state watcher, and task manager."""

    memory: UserMemoryStore
    skills: SkillKnowledgeStore
    notes: NoteManager
    improvements: ImprovementStore
    episodic: EpisodicMemoryStore
    vault: PiiVault
    audio_meter: WindowsAudioMeter
    mcp_bridge: MCPToolBridge | None
    cua_bridge: CuaDriverBridge
    world_state: WorldStateTracker
    win_events: WinEventWatcher
    harness: FifiHarness
    computer_use: GeminiComputerUseProvider | None
    task_manager: TaskManager | None

    def close(self) -> None:
        self.win_events.stop()
        if self.task_manager is not None:
            self.task_manager.cancel()
        self.harness.close()
        if self.mcp_bridge is not None:
            self.mcp_bridge.close()
        self.episodic.close()
        self.vault.lock()


def _build_core_runtime(
    config: FifiConfig,
    log: SessionLogger,
    recorder: SessionRecorder | None = None,
    *,
    init_planner: bool = True,
) -> _CoreRuntime:
    memory = UserMemoryStore(path=config.memory_path)
    local_app_data = Path(
        os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))
    )
    fifi_dir = local_app_data / "fifi"
    skills = SkillKnowledgeStore(user_dir=fifi_dir / "skills")
    notes = NoteManager(notes_dir=fifi_dir / "notes")
    improvements = ImprovementStore(path=fifi_dir / "improvement_queue.jsonl")
    episodic = EpisodicMemoryStore(fifi_dir / "episodes.db")
    vault = PiiVault(
        fifi_dir / "vault.json",
        DpapiCipher(),
        audit_path=fifi_dir / "vault.audit.jsonl",
        consent=SessionConsent(message_box_consent),
    )
    with contextlib.suppress(Exception):
        vault.unlock()

    audio_meter = WindowsAudioMeter()
    from fifi.tools.mcp_bridge import MCPToolBridge

    mcp_bridge: MCPToolBridge | None = (
        MCPToolBridge(config.mcp) if config.mcp.enabled else None
    )
    cua_bridge = CuaDriverBridge(enabled=True)
    world_state = WorldStateTracker()

    def _on_win_event(_kind: str, hwnd: int) -> None:
        world_state.mark_dirty()
        if hwnd:
            world_state.invalidate_window(hwnd)

    win_events = WinEventWatcher(_on_win_event)
    harness = FifiHarness(
        mcp_bridge=mcp_bridge,
        safety=config.safety,
        memory=memory,
        notes=notes,
        skills=skills,
        improvements=improvements,
        audio_meter=audio_meter,
        search_engine=config.mcp.search_engine,
        live_api_key=config.live.api_key,
        vision_model=config.live.vision_model,
        cua_bridge=cua_bridge,
        episodic=episodic,
        vault=vault,
        world_state=world_state,
        recorder=recorder,
    )
    computer_use = _init_computer_use(config, log) if init_planner else None
    task_manager = (
        _build_task_manager(
            config=config,
            harness=harness,
            mcp_bridge=mcp_bridge,
            computer_use=computer_use,
            memory=memory,
            episodic=episodic,
            skills=skills,
            log=log,
        )
        if init_planner
        else None
    )
    return _CoreRuntime(
        memory=memory,
        skills=skills,
        notes=notes,
        improvements=improvements,
        episodic=episodic,
        vault=vault,
        audio_meter=audio_meter,
        mcp_bridge=mcp_bridge,
        cua_bridge=cua_bridge,
        world_state=world_state,
        win_events=win_events,
        harness=harness,
        computer_use=computer_use,
        task_manager=task_manager,
    )


class FifiDesktopApp:
    """Runs the Fifi HUD and voice agent with 3-tier automation."""

    def __init__(
        self,
        config: FifiConfig,
        *,
        debug: bool | None = None,
        planner_debug: bool = False,
    ) -> None:
        self._config = config
        self._debug = bool(config.debug if debug is None else debug)
        self._planner_debug = bool(planner_debug)
        self._bus = EventBus()
        self._log = SessionLogger()
        self._recorder = SessionRecorder(enabled=self._debug)
        self._overlay: OverlayWindow | None = None
        self._planner_debug_win: PlannerDebugWindow | None = None

        core = _build_core_runtime(config, self._log, self._recorder)
        self._core = core
        self._memory = core.memory
        self._skills = core.skills
        self._notes = core.notes
        self._improvements = core.improvements
        self._episodic = core.episodic
        self._vault = core.vault
        self._audio_meter = core.audio_meter
        self._speaker_verifier = SpeakerVerifier()
        self._mic = MicStream(
            sample_rate=config.audio.sample_rate,
            chunk_samples=config.audio.chunk_samples,
            device_index=config.audio.device_index,
        )
        self._mcp_bridge = core.mcp_bridge
        self._cua_bridge = core.cua_bridge
        self._screen = ScreenAwarenessEngine(
            browser_reader=(
                self._mcp_bridge.capture_browser_context if self._mcp_bridge else None
            ),
            poll_interval_sec=0.9,
        )
        self._world_state = core.world_state
        self._win_events = core.win_events
        self._fifi_harness = core.harness
        self._computer_use = core.computer_use
        self._task_manager = core.task_manager

        # Initialize Tier Orchestrator (Phase 1 + 2 + 3)
        from fifi.core.tier_orchestrator import TierOrchestrator

        self._orchestrator = TierOrchestrator(
            screen_engine=self._screen,
            cua_bridge=self._cua_bridge,
            mcp_bridge=self._mcp_bridge,
            fifi_harness=self._fifi_harness,
            computer_use=self._computer_use,
            log=self._log,
            confidence_threshold=config.computer_use.confidence_threshold,
        )

        self._live_agent = GeminiLiveAgent(
            live_config=config.live,
            audio_config=config.audio,
            harness=self._fifi_harness,
            bus=self._bus,
            log=self._log,
            recorder=self._recorder,
            memory=self._memory,
            skills=self._skills,
            mic=self._mic,
            audio_meter=self._audio_meter,
            speaker_verifier=self._speaker_verifier,
            voice_gate_mode=config.audio.speaker_verify_mode,
            orchestrator=self._orchestrator,
            intent_confidence_threshold=(
                config.computer_use.intent_confidence_threshold
            ),
        )
        if self._task_manager is not None:
            self._task_manager.add_trace_listener(
                create_voice_task_trace_listener(self._live_agent)
            )

        self._gesture_mon_lock = threading.Lock()
        self._last_low_light_log_at = -1000.0
        self._low_light_streak = 0
        self._last_near_miss_at = -1000.0
        self._near_miss_window: list[float] = []
        self._gesture_rsi_logged = False
        self._gesture_pipeline = GesturePipeline(
            config=config.gestures,
            bus=self._bus,
            on_availability_error=lambda msg: self._log.log(f"[FIFI GESTURES] {msg}"),
            is_priority_fn=self._is_gesture_priority,
            on_observation=self._on_gesture_observation,
            on_cursor_move=move_cursor_normalized,
        )

    def run(self, *, headless: bool = False) -> int:
        """Start Fifi and begin listening."""
        os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "1")
        os.environ.setdefault("QT_LOGGING_RULES", "qt.gui.icc=false")
        self._log.start_session()
        self._log.log(f"[FIFI DEBUG] Session log: {self._log.path}")
        rec_dir = self._recorder.start_session()
        if rec_dir is not None:
            self._log.log(f"[FIFI DEBUG] Recording to: {rec_dir}")

        def _qt_msg_handler(_mode: QtMsgType, _ctx: object, msg: str) -> None:
            if "fromIccProfile" not in msg:
                self._log.log(f"[FIFI QT] {msg}", also_stdout=False)

        qInstallMessageHandler(_qt_msg_handler)
        existing = QApplication.instance()
        app = existing if isinstance(existing, QApplication) else QApplication(sys.argv)
        app.setQuitOnLastWindowClosed(False)

        wake_label = self._config.audio.wake_word.replace("_", " ").title()
        overlay = OverlayWindow(
            self._config.overlay,
            wake_word_label=wake_label,
            gestures_enabled=self._gesture_pipeline.enabled,
        )
        overlay.set_mode_label(self._config.audio.activation_mode)
        overlay.set_debug_mode(self._debug)
        self._overlay = overlay
        overlay.screenshot_captured.connect(
            lambda phase, path_str, seq, w, h: self._recorder.record_screenshot(
                phase, Path(path_str), width=w, height=h, meta={"turn_seq": seq}
            )
        )

        quit_during_init = threading.Event()
        tray = FifiTray()
        if not headless and QSystemTrayIcon.isSystemTrayAvailable():
            tray.setToolTip("Fifi — Starting...")
            tray.show()

        self._bus.subscribe(
            StateChangedEvent,
            lambda ev: overlay.state_signal.emit(ev.state, ev.detail),
        )
        self._bus.subscribe(
            AudioLevelEvent,
            lambda ev: overlay.audio_level_signal.emit(ev.rms, ev.is_speech),
        )
        self._bus.subscribe(
            TranscriptEvent,
            lambda ev: overlay.transcript_signal.emit(ev.text, ev.is_final, ev.latency_ms),
        )
        self._bus.subscribe(
            ActionEvent,
            lambda ev: overlay.action_signal.emit(ev.kind, ev.detail, ev.outcome),
        )
        self._bus.subscribe(
            ResponseChunkEvent,
            lambda ev: overlay.response_chunk_signal.emit(
                ev.prompt, ev.text_so_far, ev.model
            ),
        )
        self._bus.subscribe(
            ResponseEvent,
            lambda ev: overlay.response_signal.emit(ev.prompt, ev.reply, ev.latency_ms),
        )
        self._bus.subscribe(WakeDetectedEvent, self._handle_wake)
        self._bus.subscribe(BargeInEvent, self._handle_barge_in)
        self._bus.subscribe(GestureEvent, self._handle_gesture)
        self._bus.subscribe(
            ErrorEvent, lambda ev: self._handle_error(overlay, ev)
        )

        overlay.trigger_listen_requested.connect(self._live_agent.trigger_listen)
        tray.listen_requested.connect(self._live_agent.trigger_listen)
        tray.toggle_mute_requested.connect(
            lambda: self._live_agent.set_muted(not self._live_agent.muted)
        )
        overlay.mode_selected.connect(lambda m: self._set_mode(overlay, m))
        overlay.gestures_toggled.connect(
            lambda on: self._set_gestures_enabled(overlay, on)
        )
        tray.toggle_gestures_requested.connect(
            lambda: self._set_gestures_enabled(
                overlay, not self._gesture_pipeline.enabled
            )
        )
        tray.toggle_overlay_requested.connect(
            lambda: overlay.hide() if overlay.isVisible() else overlay.show()
        )

        planner_win = PlannerDebugWindow(model_name=self._config.computer_use.model)
        _wire_planner_debug_window(planner_win, self._task_manager, self._fifi_harness)
        self._planner_debug_win = planner_win
        target_indicator = _attach_target_indicator(self._fifi_harness)

        def _toggle_planner_debug() -> None:
            if planner_win.isVisible():
                planner_win.hide()
            else:
                planner_win.start_ipc_server()
                planner_win.show()
                with contextlib.suppress(Exception):
                    self._fifi_harness.register_own_hwnd(int(planner_win.winId()))

        tray.toggle_planner_debug_requested.connect(_toggle_planner_debug)

        def _on_quit() -> None:
            quit_during_init.set()
            app.quit()

        tray.quit_requested.connect(_on_quit)

        self._log.log(f"[FIFI] Starting voice provider ({self._config.live.model})...")
        voice_error: list[Exception] = []

        def _warmup_mic() -> None:
            try:
                devices = list_input_devices()
                selected = next(
                    (
                        d
                        for d in devices
                        if (
                            d.index == self._config.audio.device_index
                            if self._config.audio.device_index is not None
                            else d.is_default
                        )
                    ),
                    None,
                )
                if selected is not None:
                    self._log.log(f"[FIFI] Microphone: [{selected.index}] {selected.name}")
                else:
                    self._log.log("[FIFI] Warning: no default microphone found.")
            except Exception as exc:
                voice_error.append(exc)

        def _warmup_gestures() -> None:
            if not headless and self._gesture_pipeline.enabled:
                with contextlib.suppress(Exception):
                    self._gesture_pipeline.ensure_loaded()
                    self._log.log("[FIFI] Hand gestures ready.")

        def _warmup_voice_owner() -> None:
            if not self._config.audio.speaker_verify_enabled:
                return
            with contextlib.suppress(Exception):
                self._speaker_verifier.ensure_loaded()
                if self._speaker_verifier.is_enrolled:
                    self._log.log(
                        "[FIFI] Voice lock ready "
                        f"({self._speaker_verifier.sample_count} samples)."
                    )
                    return
                count = enroll_from_recordings(
                    self._speaker_verifier,
                    Path("logs") / "recordings",
                    log=self._log.log,
                )
                if count:
                    self._log.log(f"[FIFI] Voice lock enrolled from {count} past clip(s).")
                else:
                    self._log.log(
                        "[FIFI] Voice lock: no past clips found; enrolling from live speech."
                    )

        init_threads = [
            threading.Thread(target=_warmup_mic, name="fifi-init-mic", daemon=True),
            threading.Thread(
                target=_warmup_gestures, name="fifi-init-gestures", daemon=True
            ),
            threading.Thread(
                target=_warmup_voice_owner, name="fifi-init-voice-owner", daemon=True
            ),
        ]
        for thr in init_threads:
            thr.start()

        while (
            any(thr.is_alive() for thr in init_threads) and not quit_during_init.is_set()
        ):
            app.processEvents()
            time.sleep(0.05)

        if quit_during_init.is_set():
            tray.hide()
            return 0

        if voice_error:
            exc = voice_error[0]
            self._log.log(f"[FIFI ERROR] Startup failed: {exc}")
            if not headless:
                overlay.show()
            overlay.error_signal.emit("startup", str(exc))
        else:
            try:
                self._mic.start()
                self._live_agent.start()
                if self._win_events.start():
                    self._log.log("[FIFI] WinEvent world-state watcher running.")
                if not headless:
                    self._gesture_pipeline.start()
            except Exception as exc:
                self._log.log(f"[FIFI ERROR] Startup failed: {exc}")
                if not headless:
                    overlay.show()
                overlay.error_signal.emit("startup", str(exc))
            else:
                if not headless:
                    tray.setToolTip(f"Fifi — {self._config.live.model}")
                    overlay.show()
                    with contextlib.suppress(Exception):
                        own_hwnd = int(overlay.winId())
                        self._fifi_harness.register_own_hwnd(own_hwnd)
                    if self._planner_debug:
                        planner_win.start_ipc_server()
                        planner_win.show()
                        with contextlib.suppress(Exception):
                            self._fifi_harness.register_own_hwnd(int(planner_win.winId()))
                    self._log.log(f"[FIFI] Ready. Log: {self._log.path}")
                else:
                    self._log.log("[FIFI] Headless voice mode ready.")
                overlay.state_signal.emit(
                    AgentState.IDLE,
                    f"Voice provider ({self._config.live.model}) — speak anytime",
                )

        try:
            return int(app.exec())
        finally:
            self._overlay = None
            self._fifi_harness.set_target_highlight_callback(None)
            target_indicator.close()
            planner_win.stop_ipc_server()
            planner_win.close()
            self._planner_debug_win = None
            self._win_events.stop()
            if self._task_manager is not None:
                self._task_manager.cancel()
            self._live_agent.stop()
            self._fifi_harness.close()
            self._gesture_pipeline.stop()
            self._log_gesture_session_summary()
            self._mic.stop()
            if self._mcp_bridge is not None:
                self._mcp_bridge.close()
            self._episodic.close()
            self._vault.lock()
            tray.hide()

    # ── wake / barge-in / error ──────────────────────────────────────────────

    def _handle_wake(self, ev: WakeDetectedEvent) -> None:
        self._log.log(f"[FIFI WAKE | trigger={ev.trigger}] Listening...")
        if self._config.audio.wake_chime and ev.trigger not in {
            "vad", "followup", "barge_in"
        }:
            play_wake_chime(self._config.audio.sample_rate)

    def _handle_barge_in(self, ev: BargeInEvent) -> None:
        self._recorder.record_event("barge_in", rms=round(ev.rms, 4))
        self._log.log("[FIFI BARGE-IN] Interrupting.")

    def _handle_error(self, overlay: OverlayWindow, ev: ErrorEvent) -> None:
        self._log.log(f"[FIFI ERROR | {ev.source}] {ev.message}")
        self._recorder.record_event("error", source=ev.source, message=ev.message)
        overlay.error_signal.emit(ev.source, ev.message)

    def _on_win_event(self, kind: str, hwnd: int) -> None:
        """Fold a Windows UI event into the world-state dirty flag."""
        self._world_state.mark_dirty()
        if hwnd:
            self._world_state.invalidate_window(hwnd)

    # ── mode / gesture ───────────────────────────────────────────────────────

    def _set_mode(self, overlay: OverlayWindow, mode_name: str) -> None:
        if mode_name not in _MODES:
            return
        next_mode: Literal["wake_word", "continuous", "push_to_talk"] = mode_name
        if self._live_agent.muted:
            self._live_agent.set_muted(False)
        self._live_agent.set_activation_mode(next_mode)
        overlay.set_mode_label(next_mode)
        self._log.log(f"[FIFI] Mode: {next_mode}")

    def _set_gestures_enabled(self, overlay: OverlayWindow, enabled: bool) -> None:
        self._gesture_pipeline.set_enabled(enabled)
        overlay.set_gestures_enabled(enabled)
        self._log.log(f"[FIFI] Gestures: {'ON' if enabled else 'OFF'}")

    def _is_gesture_priority(self) -> bool:
        if self._live_agent._is_speaking_output():
            return True
        with contextlib.suppress(Exception):
            return float(self._audio_meter.peak_level()) >= 0.015
        return False

    # ── gesture pipeline ─────────────────────────────────────────────────────

    def _capture_gesture_snapshot(
        self, kind: str, frame_rgb: NDArray[np.uint8], obs: GestureObservation
    ) -> None:
        shot_path = self._recorder.reserve_gesture_path(kind)
        if shot_path is None:
            return
        dims = render_gesture_debug_jpeg(frame_rgb, obs, shot_path)
        w, h = dims if dims is not None else (obs.frame_width, obs.frame_height)
        self._recorder.record_gesture_snapshot(
            kind,
            shot_path,
            width=w,
            height=h,
            meta={
                "gesture": obs.gesture,
                "confidence": round(obs.confidence, 3),
                "luma": round(obs.mean_luma, 1),
                "inference_ms": round(obs.inference_ms, 1),
                "fps": round(obs.effective_fps, 1),
                "landmarks": len(obs.landmarks),
            },
        )

    def _on_gesture_observation(
        self, frame_rgb: NDArray[np.uint8], obs: GestureObservation
    ) -> None:
        overlay = self._overlay
        if (
            self._debug
            and overlay is not None
            and self._gesture_pipeline.enabled
            and frame_rgb.size > 0
        ):
            rgb = np.ascontiguousarray(frame_rgb)
            h, w = int(rgb.shape[0]), int(rgb.shape[1])
            img = QImage(rgb.data, w, h, w * 3, QImage.Format.Format_RGB888).copy()
            overlay.gesture_preview_signal.emit(img, obs)

        now = time.monotonic()
        log_low_light = False
        log_near_miss = False
        trigger_rsi = False

        with self._gesture_mon_lock:
            if obs.low_light:
                self._low_light_streak += 1
                if (
                    self._low_light_streak >= 10
                    and (now - self._last_low_light_log_at) >= 45.0
                ):
                    self._last_low_light_log_at = now
                    log_low_light = True
            else:
                self._low_light_streak = 0

            if obs.triggered:
                self._near_miss_window.clear()
            elif obs.is_near_miss and (now - self._last_near_miss_at) >= 2.0:
                self._last_near_miss_at = now
                log_near_miss = True
                self._near_miss_window = [
                    ts for ts in self._near_miss_window if (now - ts) <= 15.0
                ]
                self._near_miss_window.append(now)
                if (
                    obs.priority_active
                    and len(self._near_miss_window) >= 3
                    and not self._gesture_rsi_logged
                ):
                    self._gesture_rsi_logged = True
                    trigger_rsi = True

        if log_low_light:
            self._log.log(
                f"[FIFI GESTURE-HEALTH] Low lighting "
                f"(luma={obs.mean_luma:.0f}) — accuracy may drop."
            )
            self._recorder.record_event(
                "gesture_health",
                issue="low_light",
                luma=round(obs.mean_luma, 1),
                fps=obs.effective_fps,
            )

        if obs.triggered:
            self._capture_gesture_snapshot("trigger", frame_rgb, obs)
        elif log_near_miss:
            self._log.log(
                f"[FIFI GESTURE-MISS | conf={obs.confidence:.2f}] "
                "Open Palm below trigger threshold."
            )
            self._recorder.record_event(
                "gesture_near_miss",
                confidence=round(obs.confidence, 3),
                luma=round(obs.mean_luma, 1),
                landmarks=len(obs.landmarks),
                fps=obs.effective_fps,
            )
            self._capture_gesture_snapshot("near_miss", frame_rgb, obs)

        if trigger_rsi:
            self._improvements.record(
                ImprovementEntry(
                    kind="failure",
                    prompt="Open Palm gesture missed during speech/media playback",
                    screen_context="Webcam Gesture Monitor",
                    diagnosis=(
                        f"3 near-miss Open_Palm detections within 15s "
                        f"(conf={obs.confidence:.2f}, luma={obs.mean_luma:.0f})"
                    ),
                    suggested_fix=(
                        "Check gesture_*_near_miss.jpg; improve lighting or lower "
                        "gestures.min_confidence slightly."
                    ),
                    target_layer="code",
                )
            )

    def _log_gesture_session_summary(self) -> None:
        stats = self._gesture_pipeline.stats_snapshot()
        if stats.frames_processed <= 0:
            return
        self._log.log(
            f"[FIFI GESTURE-SUMMARY] frames={stats.frames_processed} "
            f"| triggers={stats.triggers} | near_misses={stats.near_misses} "
            f"| avg_infer={stats.avg_inference_ms:.1f} ms"
        )
        self._recorder.record_event(
            "gesture_summary",
            frames=stats.frames_processed,
            triggers=stats.triggers,
            near_misses=stats.near_misses,
            avg_inference_ms=round(stats.avg_inference_ms, 1),
        )

    def _handle_gesture(self, ev: GestureEvent) -> None:
        if ev.gesture in {"left_click", "pinch_click"}:
            if perform_mouse_click("left"):
                self._bus.publish(
                    ActionEvent("gesture_click", "left", "Left clicked.")
                )
            return
        if ev.gesture == "right_click":
            if perform_mouse_click("right"):
                self._bus.publish(
                    ActionEvent("gesture_click", "right", "Right clicked.")
                )
            return
        if ev.gesture in {"scroll_up", "scroll_down", "scroll_left", "scroll_right"}:
            direction_map: dict[str, Literal["up", "down", "left", "right"]] = {
                "scroll_up": "up",
                "scroll_down": "down",
                "scroll_left": "left",
                "scroll_right": "right",
            }
            direction = direction_map[ev.gesture]
            if perform_mouse_scroll(direction):
                self._bus.publish(
                    ActionEvent("gesture_scroll", direction, f"Scrolled {direction}.")
                )
            return
        if ev.gesture in {
            "window_maximize",
            "window_restore",
            "task_view",
            "show_desktop",
            "app_switch_prev",
            "app_switch_next",
        }:
            outcome = perform_window_gesture(ev.gesture)
            self._bus.publish(ActionEvent("gesture_window", ev.gesture, outcome))
            return
        if ev.gesture != "open_palm":
            return
        if self._live_agent._is_speaking_output():
            self._live_agent.interrupt_and_pause()
            self._bus.publish(
                ActionEvent("gesture_stop", ev.gesture, "Stopped speaking.")
            )
            return
        media_peak = 0.0
        with contextlib.suppress(Exception):
            media_peak = float(self._audio_meter.peak_level())
        if media_peak >= 0.015 and pause_active_media():
            self._bus.publish(
                ActionEvent("gesture_pause", ev.gesture, "Paused media.")
            )


class FifiPlannerDebugApp:
    """Standalone Fifi Planner Debug overlay: direct text -> planner -> harness (no mic/TTS)."""

    def __init__(self, config: FifiConfig, *, verbose: bool = False) -> None:
        self._config = config
        self._verbose = bool(verbose)
        self._log = SessionLogger()
        self._recorder = SessionRecorder(enabled=bool(config.debug))
        self._core = _build_core_runtime(config, self._log, self._recorder)
        self._window: PlannerDebugWindow | None = None

    def run(self, *, headless: bool = False) -> int:
        """Launch the standalone Fifi Planner Debug overlay."""
        os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "1")
        os.environ.setdefault("QT_LOGGING_RULES", "qt.gui.icc=false")
        self._log.start_session()
        self._recorder.start_session()

        existing = QApplication.instance()
        app = existing if isinstance(existing, QApplication) else QApplication(sys.argv)
        app.setQuitOnLastWindowClosed(not headless)

        window = PlannerDebugWindow(
            model_name=self._config.computer_use.model,
            verbose=self._verbose,
        )
        self._window = window
        _wire_planner_debug_window(window, self._core.task_manager, self._core.harness)
        target_indicator = _attach_target_indicator(self._core.harness)
        window.start_ipc_server()

        tray = FifiTray()
        if not headless and QSystemTrayIcon.isSystemTrayAvailable():
            tray.setToolTip(f"Fifi Planner Debug — {self._config.computer_use.model}")
            tray.show()

        def _toggle_window() -> None:
            if window.isVisible():
                window.hide()
            else:
                window.show()

        tray.toggle_planner_debug_requested.connect(_toggle_window)
        tray.quit_requested.connect(app.quit)
        window.closed_by_user.connect(app.quit)

        if self._core.win_events.start():
            self._log.log("[FIFI PLANNER DEBUG] WinEvent world-state watcher running.")

        if not headless:
            window.show()
            with contextlib.suppress(Exception):
                self._core.harness.register_own_hwnd(int(window.winId()))
            self._log.log(
                f"[FIFI PLANNER DEBUG] Ready ({self._config.computer_use.model}). "
                f"Log: {self._log.path}"
            )

        try:
            return int(app.exec())
        finally:
            self._window = None
            self._core.harness.set_target_highlight_callback(None)
            target_indicator.close()
            window.stop_ipc_server()
            window.close()
            self._core.close()
            tray.hide()
