"""Desktop orchestrator wiring VoicePipeline, UserMemoryStore, FifiResponder, TTS, and HUD."""

from __future__ import annotations

import contextlib
import os
import queue
import re
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Literal

import numpy as np
from numpy.typing import NDArray
from PySide6.QtCore import QtMsgType, qInstallMessageHandler
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication, QSystemTrayIcon

from fifi.audio.capture import MicStream, list_input_devices, play_wake_chime
from fifi.audio.pipeline import VoicePipeline
from fifi.audio.speaker import SpeakerVerifier, WindowsAudioMeter
from fifi.config import FifiConfig
from fifi.core.improvement import ImprovementEntry
from fifi.core.memory import UserMemoryStore
from fifi.core.recorder import SessionRecorder
from fifi.core.responder import FifiResponder, ResponderResult
from fifi.core.session_log import SessionLogger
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
from fifi.providers.base import ChatMessage
from fifi.providers.llm_openai import OpenAICompatibleLLMProvider
from fifi.providers.stt_whisper import FasterWhisperSTTProvider
from fifi.providers.tts import build_tts_provider
from fifi.providers.tts_kokoro import KokoroTTSProvider
from fifi.providers.wake_phrase import SileroVADGate
from fifi.tools.astra_harness import AstraHarness
from fifi.tools.browser import BrowserController
from fifi.tools.cua_bridge import CuaDriverBridge
from fifi.tools.mcp_bridge import MCPToolBridge
from fifi.tools.screen import ScreenAwarenessEngine
from fifi.ui.overlay import OverlayWindow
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
_STOP_CMD_RE = re.compile(
    r"^(?:(?:(?:i\s+)?said|please|just|no|ok|okay|hey\s+fifi|fifi)[\s,]+)*"
    r"(?:stop|wait|hold on|be quiet|quiet|shut up|pause|cancel|never mind|stop talking)[.!?]*$",
    re.IGNORECASE,
)
_CONTINUE_CMD_RE = re.compile(
    r"^(?:continue|go on|keep going|resume|keep talking|go ahead|sorry go ahead|"
    r"yes continue)[.!?]*$",
    re.IGNORECASE,
)


class FifiDesktopApp:
    """Runs the Apple-style desktop HUD, local STT, personalized responder, and streaming TTS."""

    def __init__(self, config: FifiConfig, *, debug: bool | None = None) -> None:
        self._config = config
        self._debug = bool(config.debug if debug is None else debug)
        self._bus = EventBus()
        self._log = SessionLogger()
        self._recorder = SessionRecorder(enabled=self._debug)
        self._overlay: OverlayWindow | None = None
        self._memory = UserMemoryStore(path=config.memory_path)
        self._use_astra_live = bool(config.live.enabled and config.live.api_key.strip())
        pref_browser = self._memory.snapshot().preferences.get("browser", "").lower()
        browser_channel = "msedge" if "edge" in pref_browser else "chrome"
        self._mcp_bridge: MCPToolBridge | None = (
            None
            if self._use_astra_live
            else (MCPToolBridge(config.mcp) if config.mcp.enabled else None)
        )
        use_pw_mcp = bool(self._mcp_bridge is not None and self._mcp_bridge.playwright_enabled)
        self._browser: BrowserController | None = (
            None
            if (use_pw_mcp or self._use_astra_live)
            else BrowserController(preferred_channel=browser_channel)
        )
        self._screen = ScreenAwarenessEngine(
            browser_reader=(
                self._browser.capture_screen_context
                if self._browser
                else (
                    self._mcp_bridge.capture_browser_context
                    if use_pw_mcp and self._mcp_bridge is not None
                    else None
                )
            )
        )
        self._audio_meter = WindowsAudioMeter()
        self._speaker_verifier = SpeakerVerifier()
        self._whisper_stt = FasterWhisperSTTProvider(config.stt)
        self._stt: FasterWhisperSTTProvider = self._whisper_stt
        self._llm = OpenAICompatibleLLMProvider(config.llm)
        self._deep_llm = OpenAICompatibleLLMProvider(config.deep_llm)
        filler_delay_sec = (
            config.tts.filler_delay_ms / 1000.0 if config.tts.fillers_enabled else 0.0
        )
        self._responder = FifiResponder(
            self._llm,
            memory=self._memory,
            browser=self._browser,
            screen=self._screen,
            on_action=self._log_action,
            on_progress=self._on_progress,
            voice_enroller=self._enroll_user_voice,
            voice_resetter=self._reset_user_voice,
            deep_llm=self._deep_llm,
            progress_filler_delay_sec=filler_delay_sec,
            mcp_bridge=self._mcp_bridge,
        )
        self._tts = None if self._use_astra_live else build_tts_provider(config.tts)
        self._vad_gate = SileroVADGate(threshold=config.audio.vad_threshold)
        self._wake_word = None
        self._mic = MicStream(
            sample_rate=config.audio.sample_rate,
            chunk_samples=config.audio.chunk_samples,
            device_index=config.audio.device_index,
        )
        self._cua_bridge: CuaDriverBridge | None = (
            CuaDriverBridge(enabled=True) if self._use_astra_live else None
        )
        self._astra_harness: AstraHarness | None = (
            AstraHarness(
                mcp_bridge=self._mcp_bridge,
                safety=config.safety,
                memory=self._memory,
                notes=self._responder._notes,
                skills=self._responder._skills,
                improvements=self._responder._improvements,
                audio_meter=self._audio_meter,
                search_engine=config.mcp.search_engine,
                live_api_key=config.live.api_key,
                vision_model=config.live.vision_model,
                cua_bridge=self._cua_bridge,
            )
            if self._use_astra_live
            else None
        )
        self._live_agent: GeminiLiveAgent | None = (
            GeminiLiveAgent(
                live_config=config.live,
                audio_config=config.audio,
                harness=self._astra_harness,
                bus=self._bus,
                log=self._log,
                recorder=self._recorder,
                memory=self._memory,
                skills=self._responder._skills,
                mic=self._mic,
                audio_meter=self._audio_meter,
            )
            if self._use_astra_live and self._astra_harness is not None
            else None
        )
        self._pipeline = VoicePipeline(
            config=config.audio,
            bus=self._bus,
            stt=self._stt,
            wake_word=self._wake_word,
            vad_gate=self._vad_gate,
            frame_source=lambda: self._mic.read_frame(timeout=0.2),
            speaker_verifier=self._speaker_verifier,
            media_peak_fn=self._audio_meter.peak_level,
            on_speaker_rejected=self._log_speaker_rejected,
            recorder=self._recorder,
            tts_echo_check=self._is_recent_tts_echo,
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
        self._prompt_queue: queue.Queue[tuple[int, str] | None] = queue.Queue()
        self._worker_thread: threading.Thread | None = None
        self._turn_lock = threading.Lock()
        self._turn_seq = 0
        self._barge_lock = threading.Lock()
        self._barge_event = threading.Event()
        self._active_tts_queue: queue.Queue[str | None] | None = None
        self._interrupted_tail: list[str] = []
        self._active_reply_prompt = ""
        self._active_spoken_parts: list[str] = []
        self._inflight_prompt: tuple[int, str] | None = None
        self._last_spoken_text = ""
        self._last_spoken_at = 0.0

    def _is_recent_tts_echo(self, text: str) -> bool:
        """Drop self-echoed TTS phrases captured immediately after a barge-in spike."""
        if not self._last_spoken_text or (time.monotonic() - self._last_spoken_at) > 5.0:
            return False

        def _norm_tokens(raw: str) -> list[str]:
            compact = re.sub(r"(?<=\d),(?=\d)", "", raw.lower())
            compact = (
                compact.replace("*", " times ")
                .replace("+", " plus ")
                .replace("/", " divided ")
                .replace("=", " equals ")
            )
            return re.findall(r"[a-z0-9]+", compact)

        u_tokens = _norm_tokens(text)
        if len(u_tokens) < 3:
            return False
        s_tokens = _norm_tokens(self._last_spoken_text)
        spoken_set = set(s_tokens)
        if not spoken_set:
            return False
        overlap = sum(1 for tok in u_tokens if tok in spoken_set)
        u_digits = "".join(re.findall(r"\d+", " ".join(u_tokens)))
        s_digits = "".join(re.findall(r"\d+", " ".join(s_tokens)))
        digit_echo = len(u_digits) >= 4 and len(s_digits) >= 4 and (
            u_digits[-4:] in s_digits or s_digits[-4:] in u_digits
        )
        is_echo = (overlap / len(u_tokens)) >= 0.6 or (digit_echo and overlap >= 2)
        if is_echo:
            self._log.log(f"[FIFI ECHO-SKIP] Ignored self-TTS echo: {text[:70]}")
        return is_echo

    def _build_stt_screen_context(self) -> str:
        snap = self._screen.latest()
        if snap.captured_at <= 0.0:
            return "Desktop"
        fg = snap.foreground_title or snap.foreground_process or "Desktop"
        parts: list[str] = [f"Window={fg[:42]}"]
        if snap.browser_url:
            parts.append(f"URL={snap.browser_url[:50]}")
        if snap.elements:
            labels = ", ".join(el.name[:24] for el in snap.elements[:4] if el.name)
            if labels:
                parts.append(f"Visible=[{labels}]")
        return " | ".join(parts)

    def _request_debug_screenshot(
        self, phase: str, *, turn_seq: int = 0, delay_ms: int = 0
    ) -> None:
        overlay = self._overlay
        if not self._recorder.enabled or overlay is None:
            return
        shot_path = self._recorder.reserve_screenshot_path(phase)
        if shot_path is not None:
            overlay.capture_screenshot_signal.emit(str(shot_path), phase, turn_seq, delay_ms)

    def _log_action(self, kind: str, detail: str, outcome: str) -> None:
        self._log.log(f"[FIFI ACTION | {kind}] {detail} -> {outcome}")
        self._recorder.record_event("action", action=kind, detail=detail, outcome=outcome)
        self._bus.publish(ActionEvent(kind=kind, detail=detail, outcome=outcome))
        self._request_debug_screenshot(
            "after_action", turn_seq=self._current_turn_seq(), delay_ms=400
        )

    def _log_speaker_rejected(self, text: str, sim: float, media_peak: float) -> None:
        self._log.log(
            f"[FIFI SPEAKER-REJECT | sim={sim:.2f} | media={media_peak:.2f}] "
            f"Ignored non-user audio: {text[:70]}"
        )

    def _enroll_user_voice(self) -> str:
        pcm = self._pipeline.last_utterance_pcm
        if pcm is None or not self._speaker_verifier.enroll(
            pcm, sample_rate=self._config.audio.sample_rate
        ):
            return "Speak a slightly longer sentence in quiet air so I can learn your voice."
        cnt = self._speaker_verifier.sample_count
        return f"Got it, I learned your voiceprint (sample {cnt})."

    def _reset_user_voice(self) -> str:
        self._speaker_verifier.reset()
        return "Cleared your saved voiceprint. I will learn your voice cleanly next time you speak."

    def run(self, *, headless: bool = False) -> int:
        """Start Fifi (desktop overlay or headless monitor mode) & begin listening."""
        os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "1")
        os.environ.setdefault("QT_LOGGING_RULES", "qt.gui.icc=false")
        self._log.start_session()
        rec_dir = self._recorder.start_session()
        if rec_dir is not None:
            self._log.log(f"[FIFI DEBUG] Recording voice, screenshots & telemetry to: {rec_dir}")

        def _qt_msg_handler(_mode: QtMsgType, _ctx: object, msg: str) -> None:
            if "fromIccProfile" in msg:
                return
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
                phase,
                Path(path_str),
                width=w,
                height=h,
                meta={"turn_seq": seq},
            )
        )

        quit_during_init = threading.Event()
        tray = FifiTray()
        if not headless and QSystemTrayIcon.isSystemTrayAvailable():
            tray.setToolTip("Fifi — Warming voice, brain & desktop tools...")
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
            lambda ev: self._handle_transcript(overlay, ev),
        )
        self._bus.subscribe(
            ActionEvent,
            lambda ev: overlay.action_signal.emit(ev.kind, ev.detail, ev.outcome),
        )
        self._bus.subscribe(
            ResponseChunkEvent,
            lambda ev: overlay.response_chunk_signal.emit(ev.prompt, ev.text_so_far, ev.model),
        )
        self._bus.subscribe(
            ResponseEvent,
            lambda ev: overlay.response_signal.emit(ev.prompt, ev.reply, ev.latency_ms),
        )
        self._bus.subscribe(
            WakeDetectedEvent,
            self._handle_wake,
        )
        self._bus.subscribe(
            BargeInEvent,
            self._handle_barge_in,
        )
        self._bus.subscribe(
            GestureEvent,
            self._handle_gesture,
        )
        self._bus.subscribe(
            ErrorEvent,
            lambda ev: self._handle_error(overlay, ev),
        )

        if self._live_agent is not None:
            overlay.trigger_listen_requested.connect(self._live_agent.trigger_listen)
            tray.listen_requested.connect(self._live_agent.trigger_listen)
            tray.toggle_mute_requested.connect(
                lambda: self._live_agent.set_muted(not self._live_agent.muted)
                if self._live_agent is not None
                else None
            )
        else:
            overlay.trigger_listen_requested.connect(self._pipeline.trigger_listen)
            tray.listen_requested.connect(self._pipeline.trigger_listen)
            tray.toggle_mute_requested.connect(
                lambda: self._pipeline.set_muted(not self._pipeline.muted)
            )
        overlay.mode_selected.connect(lambda m: self._set_mode(overlay, m))
        overlay.gestures_toggled.connect(lambda on: self._set_gestures_enabled(overlay, on))
        tray.toggle_gestures_requested.connect(
            lambda: self._set_gestures_enabled(overlay, not self._gesture_pipeline.enabled)
        )
        tray.toggle_overlay_requested.connect(
            lambda: overlay.hide() if overlay.isVisible() else overlay.show()
        )
        def _on_quit() -> None:
            quit_during_init.set()
            app.quit()

        tray.quit_requested.connect(_on_quit)

        self._log.log(
            f"[FIFI] Starting Astra Live mode ({self._config.live.model})..."
            if self._live_agent is not None
            else "[FIFI] Warming voice, local brain, TTS & desktop controls before showing UI..."
        )
        voice_error: list[Exception] = []

        def _warmup_voice_models() -> None:
            if self._live_agent is not None:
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
                except Exception as exc:
                    voice_error.append(exc)
                return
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

                stt_name = f"Whisper ({self._config.stt.model_size})"
                self._log.log(f"[FIFI] Loading Silero VAD + {stt_name}...")
                self._vad_gate.ensure_loaded()
                self._stt.ensure_loaded()
                self._stt.transcribe(
                    np.zeros(8000, dtype=np.float32),
                    sample_rate=self._config.audio.sample_rate,
                )
                if self._config.audio.speaker_verify_enabled:
                    with contextlib.suppress(Exception):
                        self._speaker_verifier.ensure_loaded()
                        status = (
                            f"enrolled ({self._speaker_verifier.sample_count} samples)"
                            if self._speaker_verifier.is_enrolled
                            else "auto-enrolling on quiet speech"
                        )
                        self._log.log(f"[FIFI] Voice recognition ready ({status}).")
            except Exception as exc:
                voice_error.append(exc)

        def _warmup_llm() -> None:
            if self._live_agent is not None:
                return
            if self._llm.healthcheck():
                self._log.log(f"[FIFI] Warming local LLM ({self._config.llm.model})...")
                with contextlib.suppress(Exception):
                    self._llm.chat([ChatMessage(role="user", content="Ready.")])
                self._log.log(f"[FIFI] Local LLM ready ({self._config.llm.model}).")
            else:
                self._log.log(
                    f"[FIFI] Ollama not reachable at {self._config.llm.base_url} "
                    "(clock, window & memory commands still work)."
                )

        def _warmup_tts() -> None:
            if self._live_agent is not None:
                return
            if isinstance(self._tts, KokoroTTSProvider):
                try:
                    self._tts.warmup_fillers()
                    self._log.log(
                        f"[FIFI] Natural TTS ready (Kokoro-82M: {self._config.tts.voice})."
                    )
                except Exception as exc:
                    self._log.log(f"[FIFI] Primary TTS warmup note ({exc}); fallback ready.")

        def _warmup_mcp() -> None:
            if self._live_agent is not None:
                return
            if self._mcp_bridge is not None and self._mcp_bridge.windows_enabled:
                if self._mcp_bridge.ensure_started("windows"):
                    self._log.log("[FIFI] Windows-MCP desktop server ready.")
                else:
                    self._log.log("[FIFI] Windows-MCP warmup skipped (lazy fallback ready).")

        def _warmup_gestures() -> None:
            if not headless and self._gesture_pipeline.enabled:
                try:
                    self._gesture_pipeline.ensure_loaded()
                    self._log.log("[FIFI] Hand gestures ready (CPU MediaPipe Open Palm).")
                except Exception as exc:
                    self._log.log(f"[FIFI] Hand gestures warmup note ({exc}); paused cleanly.")

        init_threads = [
            threading.Thread(target=_warmup_voice_models, name="fifi-init-voice", daemon=True),
            threading.Thread(target=_warmup_llm, name="fifi-init-llm", daemon=True),
            threading.Thread(target=_warmup_tts, name="fifi-init-tts", daemon=True),
            threading.Thread(target=_warmup_mcp, name="fifi-init-mcp", daemon=True),
            threading.Thread(target=_warmup_gestures, name="fifi-init-gestures", daemon=True),
        ]
        for thr in init_threads:
            thr.start()

        while any(thr.is_alive() for thr in init_threads) and not quit_during_init.is_set():
            app.processEvents()
            time.sleep(0.05)

        if quit_during_init.is_set():
            tray.hide()
            return 0

        if self._live_agent is None:
            self._worker_thread = threading.Thread(
                target=self._response_worker,
                name="fifi-responder",
                daemon=True,
            )
            self._worker_thread.start()

        if voice_error:
            exc = voice_error[0]
            self._log.log(f"[FIFI ERROR] Startup failed: {exc}")
            if not headless:
                overlay.show()
            overlay.error_signal.emit("startup", str(exc))
        else:
            try:
                self._mic.start()
                if self._live_agent is not None:
                    self._live_agent.start()
                else:
                    self._screen.start()
                    self._pipeline.start()
                if not headless:
                    self._gesture_pipeline.start()
            except Exception as exc:
                self._log.log(f"[FIFI ERROR] Microphone startup failed: {exc}")
                if not headless:
                    overlay.show()
                overlay.error_signal.emit("startup", str(exc))
            else:
                if not headless:
                    tray.setToolTip(
                        "Fifi Astra Live — Ready"
                        if self._live_agent is not None
                        else "Fifi Hands-Free Agent — Ready"
                    )
                    overlay.show()
                    with contextlib.suppress(Exception):
                        own_hwnd = int(overlay.winId())
                        self._screen.register_own_hwnd(own_hwnd)
                        if self._astra_harness is not None:
                            self._astra_harness.register_own_hwnd(own_hwnd)
                    self._log.log(f"[FIFI] Overlay shown & ready. Session log: {self._log.path}")
                else:
                    self._log.log(f"[FIFI] Headless voice mode ready. Log: {self._log.path}")
                ready_hint = (
                    f"Astra live ({self._config.live.model}) — speak anytime"
                    if self._live_agent is not None
                    else (
                        "Ready — speak anytime"
                        if self._config.audio.activation_mode == "continuous"
                        else f'Say "{wake_label}"'
                    )
                )
                overlay.state_signal.emit(AgentState.IDLE, ready_hint)
                self._log.log("[FIFI] Ready! Speak anytime (or press Ctrl+Shift+Space).")

        try:
            return int(app.exec())
        finally:
            self._overlay = None
            self._prompt_queue.put(None)
            if self._live_agent is not None:
                self._live_agent.stop()
            if self._astra_harness is not None:
                self._astra_harness.close()
            if self._tts is not None:
                self._tts.stop()
            self._gesture_pipeline.stop()
            self._log_gesture_session_summary()
            if self._live_agent is None:
                self._pipeline.stop()
                self._screen.stop()
            self._mic.stop()
            if self._browser is not None:
                self._browser.close()
            if self._mcp_bridge is not None:
                self._mcp_bridge.close()
            close_stt = getattr(self._stt, "close", None)
            if callable(close_stt):
                close_stt()
            self._deep_llm.close()
            self._llm.close()
            tray.hide()

    def _current_turn_seq(self) -> int:
        with self._turn_lock:
            return self._turn_seq

    def _is_stale(self, seq: int) -> bool:
        with self._turn_lock:
            return seq != self._turn_seq

    def _response_worker(self) -> None:
        while True:
            item = self._prompt_queue.get()
            if item is None:
                return
            seq, prompt = item
            if self._is_stale(seq):
                continue
            self._process_prompt(prompt, seq)

    def _process_prompt(self, prompt: str, seq: int) -> None:
        cleaned_prompt = prompt.strip()
        if _STOP_CMD_RE.match(cleaned_prompt):
            clear_tail = any(
                w in cleaned_prompt.lower()
                for w in ("cancel", "never mind", "shut up", "be quiet", "quiet", "stop talking")
            )
            with self._barge_lock:
                if clear_tail:
                    self._interrupted_tail.clear()
                spoken_so_far = " ".join(self._active_spoken_parts).strip()
                prior_p = self._active_reply_prompt
            if prior_p:
                self._responder.mark_last_reply_interrupted(
                    prior_prompt=prior_p,
                    spoken_so_far=spoken_so_far,
                    unspoken_tail=" ".join(self._interrupted_tail),
                )
            self._pipeline.keep_followup_alive()
            self._log.log("[FIFI STOP | live-pause] Stopped speaking — listening for follow-up.")
            self._bus.publish(StateChangedEvent(AgentState.IDLE, "Stopped — go ahead"))
            return

        if _CONTINUE_CMD_RE.match(cleaned_prompt):
            with self._barge_lock:
                tail_sentences = list(self._interrupted_tail)
                self._interrupted_tail.clear()
            if tail_sentences:
                self._responder.clear_interruption_context()
                self._speak_sentences(prompt, iter(tail_sentences), model_name="local-resume")
                return

        with self._barge_lock:
            self._interrupted_tail.clear()

        with self._turn_lock:
            self._inflight_prompt = (seq, cleaned_prompt)

        first_token_event = threading.Event()
        completed_result: list[ResponderResult] = []
        try:
            self._barge_event.clear()
            self._bus.publish(StateChangedEvent(AgentState.THINKING, "Thinking..."))

            if self._is_stale(seq):
                self._recorder.record_event("stale_dropped", prompt=prompt)
                self._log.log(f"[FIFI] Skipped superseded prompt: {prompt[:60]}")
                return

            sentences = self._responder.answer_stream(
                prompt,
                on_first_chunk=first_token_event.set,
                on_done=completed_result.append,
            )

            first_sentence = next(sentences, None)

            if self._is_stale(seq):
                self._recorder.record_event("stale_dropped", prompt=prompt)
                close_fn = getattr(sentences, "close", None)
                if callable(close_fn):
                    with contextlib.suppress(Exception):
                        close_fn()
                self._log.log(f"[FIFI] Dropped stale reply for: {prompt[:60]}")
                return

            if (
                self._tts is not None
                and first_sentence is not None
                and not self._barge_event.is_set()
                and not self._is_stale(seq)
            ):
                def _all_sentences() -> Iterator[str]:
                    assert first_sentence is not None
                    if self._is_stale(seq):
                        return
                    yield first_sentence
                    for next_part in sentences:
                        if self._is_stale(seq):
                            return
                        yield next_part

                self._speak_stream_with_ui(prompt, _all_sentences(), completed_result, seq=seq)
            else:
                if first_sentence is not None:
                    list(sentences)
                if completed_result and not self._is_stale(seq):
                    res = completed_result[-1]
                    self._log.log(
                        f"[FIFI REPLY | {res.model} | {res.latency_ms:.0f} ms] {res.reply}"
                    )
                    self._recorder.record_event(
                        "reply",
                        prompt=prompt,
                        reply=res.reply,
                        model=res.model,
                        latency_ms=round(res.latency_ms, 1),
                        interrupted=False,
                    )
                    self._request_debug_screenshot("after_reply", turn_seq=seq, delay_ms=250)
                    self._bus.publish(
                        ResponseEvent(
                            prompt=prompt,
                            reply=res.reply,
                            latency_ms=res.latency_ms,
                            model=res.model,
                        )
                    )
        except Exception as exc:
            first_token_event.set()
            self._bus.publish(ErrorEvent(source="responder", message=str(exc)))
        finally:
            first_token_event.set()
            with self._turn_lock:
                if self._inflight_prompt is not None and self._inflight_prompt[0] == seq:
                    self._inflight_prompt = None
            if not self._pipeline.muted and self._pipeline.state != AgentState.LISTENING:
                self._bus.publish(
                    StateChangedEvent(
                        AgentState.IDLE,
                        "Follow-up ready — speak your next command",
                    )
                )

    def _speak_sentences(
        self, prompt: str, sentences: Iterator[str], model_name: str
    ) -> None:
        started = os.times()
        del started
        text_list = list(sentences)
        if not text_list:
            return
        reply = " ".join(text_list).strip()
        done_res = [ResponderResult(reply=reply, latency_ms=0.5, model=model_name)]
        self._barge_event.clear()
        self._speak_stream_with_ui(prompt, iter(text_list), done_res)
        if not self._pipeline.muted and self._pipeline.state != AgentState.LISTENING:
            self._bus.publish(
                StateChangedEvent(
                    AgentState.IDLE,
                    "Follow-up ready — speak your next command",
                )
            )

    def _on_progress(self, detail: str) -> None:
        if detail.strip():
            self._bus.publish(StateChangedEvent(AgentState.THINKING, detail.strip()))

    def _speak_stream_with_ui(
        self,
        prompt: str,
        sentences: Iterator[str],
        completed_result: list[ResponderResult],
        *,
        seq: int | None = None,
    ) -> None:
        assert self._tts is not None
        tts_queue: queue.Queue[str | None] = queue.Queue()
        remaining_sentences: list[str] = []
        streamed_parts: list[str] = []
        sync_lock = threading.Lock()
        first_audio_pushed = threading.Event()
        speak_synced = getattr(self._tts, "speak_stream_synced", None)
        use_audio_sync = callable(speak_synced)

        with self._barge_lock:
            self._active_tts_queue = tts_queue
            self._active_reply_prompt = prompt
            self._active_spoken_parts = streamed_parts

        def _publish_spoken_chunk(spoken_sentence: str) -> None:
            if self._barge_event.is_set() or (seq is not None and self._is_stale(seq)):
                return
            if not first_audio_pushed.is_set():
                first_audio_pushed.set()
                self._pipeline.set_speaking(True)
                self._bus.publish(StateChangedEvent(AgentState.SPEAKING, "Speaking..."))
            with sync_lock:
                streamed_parts.append(spoken_sentence)
                text_so_far = " ".join(streamed_parts)
                self._last_spoken_text = text_so_far
                self._last_spoken_at = time.monotonic()
            self._bus.publish(
                ResponseChunkEvent(
                    prompt=prompt,
                    text_so_far=text_so_far,
                    model=self._config.llm.model,
                )
            )

        def _speak_worker() -> None:
            assert self._tts is not None

            def _iter_sentences() -> Iterator[str]:
                while True:
                    chunk = tts_queue.get()
                    if chunk is None:
                        return
                    if self._barge_event.is_set():
                        remaining_sentences.append(chunk)
                        continue
                    yield chunk

            try:
                if use_audio_sync:
                    assert callable(speak_synced)
                    speak_synced(_iter_sentences(), on_chunk_start=_publish_spoken_chunk)
                else:
                    self._tts.speak_stream(_iter_sentences())
            finally:
                with self._barge_lock:
                    if self._barge_event.is_set() and remaining_sentences:
                        self._interrupted_tail = list(remaining_sentences)
                    if self._active_tts_queue is tts_queue:
                        self._active_tts_queue = None
                        self._active_spoken_parts = []
                        self._active_reply_prompt = ""
                self._mic.drain()
                if not self._barge_event.is_set():
                    self._pipeline.set_speaking(False)

        if not use_audio_sync:
            self._pipeline.set_speaking(True)
            self._bus.publish(StateChangedEvent(AgentState.SPEAKING, "Speaking..."))
        speak_thread = threading.Thread(
            target=_speak_worker,
            name="fifi-tts-play",
            daemon=True,
        )
        speak_thread.start()

        for sentence in sentences:
            if self._barge_event.is_set() or (seq is not None and self._is_stale(seq)):
                remaining_sentences.append(sentence)
                continue
            tts_queue.put(sentence)
            if not use_audio_sync:
                with sync_lock:
                    streamed_parts.append(sentence)
                    text_so_far = " ".join(streamed_parts)
                    self._last_spoken_text = text_so_far
                    self._last_spoken_at = time.monotonic()
                self._bus.publish(
                    ResponseChunkEvent(
                        prompt=prompt,
                        text_so_far=text_so_far,
                        model=self._config.llm.model,
                    )
                )
        tts_queue.put(None)
        speak_thread.join()

        was_interrupted = self._barge_event.is_set() or (seq is not None and self._is_stale(seq))
        with sync_lock:
            spoken_so_far = " ".join(streamed_parts).strip()
        if was_interrupted:
            unspoken_tail = " ".join(remaining_sentences).strip()
            self._responder.mark_last_reply_interrupted(
                prior_prompt=prompt,
                spoken_so_far=spoken_so_far,
                unspoken_tail=unspoken_tail,
            )
            if completed_result:
                res = completed_result[-1]
                self._recorder.record_event(
                    "reply",
                    prompt=prompt,
                    reply=spoken_so_far,
                    model=res.model,
                    latency_ms=round(res.latency_ms, 1),
                    interrupted=True,
                )
            if spoken_so_far:
                self._bus.publish(
                    ResponseEvent(
                        prompt=prompt,
                        reply=f"{spoken_so_far} ...",
                        latency_ms=completed_result[-1].latency_ms if completed_result else 0.0,
                        model=completed_result[-1].model if completed_result else "interrupted",
                    )
                )
        elif completed_result:
            res = completed_result[-1]
            self._log.log(f"[FIFI REPLY | {res.model} | {res.latency_ms:.0f} ms] {res.reply}")
            self._recorder.record_event(
                "reply",
                prompt=prompt,
                reply=res.reply,
                model=res.model,
                latency_ms=round(res.latency_ms, 1),
                interrupted=False,
            )
            self._request_debug_screenshot(
                "after_reply",
                turn_seq=seq if seq is not None else self._current_turn_seq(),
                delay_ms=250,
            )
            self._bus.publish(
                ResponseEvent(
                    prompt=prompt,
                    reply=res.reply,
                    latency_ms=res.latency_ms,
                    model=res.model,
                )
            )

    def _handle_barge_in(self, ev: BargeInEvent) -> None:
        self._recorder.record_event("barge_in", rms=round(ev.rms, 4))
        self._log.log("[FIFI BARGE-IN] User spoke — stopping current speech to listen.")
        self._barge_event.set()
        with self._barge_lock:
            q = self._active_tts_queue
            spoken_so_far = " ".join(self._active_spoken_parts).strip()
            prior_p = self._active_reply_prompt
        if q is not None:
            q.put(None)
        if self._tts is not None:
            self._tts.stop()
        self._mic.drain()
        self._pipeline.set_speaking(False, immediate=True)
        if prior_p:
            self._responder.mark_last_reply_interrupted(
                prior_prompt=prior_p,
                spoken_so_far=spoken_so_far,
            )

    def _set_gestures_enabled(self, overlay: OverlayWindow, enabled: bool) -> None:
        self._gesture_pipeline.set_enabled(enabled)
        overlay.set_gestures_enabled(enabled)
        self._log.log(f"[FIFI] Hand gestures: {'ON' if enabled else 'OFF'}")

    def _is_gesture_priority(self) -> bool:
        if self._live_agent is not None and self._live_agent._is_speaking_output():
            return True
        with self._barge_lock:
            tts_active = self._active_tts_queue is not None
        if self._pipeline._speaking or tts_active:
            return True
        with contextlib.suppress(Exception):
            return float(self._audio_meter.peak_level()) >= 0.015
        return False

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
                f"[FIFI GESTURE-HEALTH] Low webcam lighting (luma={obs.mean_luma:.0f}) "
                "— Open Palm accuracy may drop."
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
                f"[FIFI GESTURE-MISS | conf={obs.confidence:.2f} | "
                f"luma={obs.mean_luma:.0f} | pts={len(obs.landmarks)}] "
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
            self._responder._improvements.record(
                ImprovementEntry(
                    kind="failure",
                    prompt="Open Palm gesture missed during speech/media playback",
                    screen_context="Webcam Gesture Monitor",
                    diagnosis=(
                        f"3 near-miss Open_Palm detections within 15s (latest "
                        f"conf={obs.confidence:.2f}, luma={obs.mean_luma:.0f}, "
                        f"pts={len(obs.landmarks)}) while Fifi or media was active."
                    ),
                    suggested_fix=(
                        "Inspect gesture_*_near_miss.jpg snapshots; improve lighting or lower "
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
            f"[FIFI GESTURE-SUMMARY] frames={stats.frames_processed} | "
            f"hands={stats.hands_detected} | triggers={stats.triggers} | "
            f"near_misses={stats.near_misses} | low_light={stats.low_light_frames} | "
            f"avg_infer={stats.avg_inference_ms:.1f} ms | luma={stats.last_luma:.0f}"
        )
        self._recorder.record_event(
            "gesture_summary",
            frames=stats.frames_processed,
            hands=stats.hands_detected,
            triggers=stats.triggers,
            near_misses=stats.near_misses,
            low_light=stats.low_light_frames,
            avg_inference_ms=round(stats.avg_inference_ms, 1),
            last_luma=round(stats.last_luma, 1),
        )

    def _handle_gesture(self, ev: GestureEvent) -> None:
        if ev.gesture in {"left_click", "pinch_click"}:
            if perform_mouse_click("left"):
                self._log.log(f"[FIFI GESTURE | {ev.gesture}] Left clicked at cursor.")
                self._recorder.record_event("gesture_click", button="left", hand=ev.hand)
                self._bus.publish(
                    ActionEvent("gesture_click", "left", "Left clicked via finger push.")
                )
            return
        if ev.gesture == "right_click":
            if perform_mouse_click("right"):
                self._log.log("[FIFI GESTURE | right_click] Right clicked at cursor.")
                self._recorder.record_event("gesture_click", button="right", hand=ev.hand)
                self._bus.publish(
                    ActionEvent("gesture_click", "right", "Right clicked via two-finger push.")
                )
            return
        if ev.gesture in {"scroll_up", "scroll_down", "scroll_left", "scroll_right"}:
            scroll_dir_map: dict[str, Literal["up", "down", "left", "right"]] = {
                "scroll_up": "up",
                "scroll_down": "down",
                "scroll_left": "left",
                "scroll_right": "right",
            }
            direction = scroll_dir_map[ev.gesture]
            if perform_mouse_scroll(direction):
                self._log.log(f"[FIFI GESTURE | {ev.gesture}] Scrolled {direction}.")
                self._recorder.record_event("gesture_scroll", direction=direction, hand=ev.hand)
                self._bus.publish(
                    ActionEvent("gesture_scroll", direction, f"Scrolled {direction} via swipe.")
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
            self._log.log(f"[FIFI GESTURE | {ev.gesture}] {outcome}")
            self._recorder.record_event("gesture_window", action=ev.gesture, outcome=outcome)
            self._bus.publish(ActionEvent("gesture_window", ev.gesture, outcome))
            return
        if ev.gesture != "open_palm":
            return
        if self._live_agent is not None and self._live_agent._is_speaking_output():
            self._live_agent.interrupt_and_pause()
            self._bus.publish(
                ActionEvent("gesture_stop", ev.gesture, "Stopped speaking via open palm.")
            )
            return
        with self._barge_lock:
            tts_active = self._active_tts_queue is not None
        if self._pipeline._speaking or tts_active:
            self._recorder.record_event(
                "gesture_stop", gesture=ev.gesture, confidence=ev.confidence
            )
            self._log.log(
                f"[FIFI GESTURE | {ev.gesture} {ev.confidence:.2f}] Stopped Fifi speaking."
            )
            self._handle_barge_in(BargeInEvent(rms=0.0))
            self._pipeline.keep_followup_alive()
            self._bus.publish(StateChangedEvent(AgentState.IDLE, "Stopped — go ahead"))
            self._bus.publish(
                ActionEvent("gesture_stop", ev.gesture, "Stopped speaking via open palm.")
            )
            return

        media_peak = 0.0
        with contextlib.suppress(Exception):
            media_peak = float(self._audio_meter.peak_level())
        if media_peak >= 0.015 and pause_active_media():
            self._recorder.record_event(
                "gesture_pause",
                gesture=ev.gesture,
                confidence=ev.confidence,
                media_peak=round(media_peak, 3),
            )
            self._log.log(
                f"[FIFI GESTURE | {ev.gesture} {ev.confidence:.2f}] Paused active playback."
            )
            self._bus.publish(
                ActionEvent("gesture_pause", ev.gesture, "Paused active media playback.")
            )

    def _set_mode(self, overlay: OverlayWindow, mode_name: str) -> None:
        if mode_name not in _MODES:
            return
        next_mode: Literal["wake_word", "continuous", "push_to_talk"] = mode_name
        if self._live_agent is not None:
            if self._live_agent.muted:
                self._live_agent.set_muted(False)
            self._live_agent.set_activation_mode(next_mode)
            overlay.set_mode_label(next_mode)
            self._log.log(f"[FIFI] Astra Live mode switched to: {next_mode}")
            return
        if self._pipeline.muted:
            self._pipeline.set_muted(False)
        self._pipeline.set_activation_mode(next_mode)
        overlay.set_mode_label(next_mode)
        self._log.log(f"[FIFI] Mode switched to: {next_mode}")

    def _handle_wake(self, ev: WakeDetectedEvent) -> None:
        self._log.log(f"[FIFI WAKE | trigger={ev.trigger}] Listening...")
        if ev.trigger != "barge_in":
            if self._tts is not None:
                self._tts.stop()
            # Keep Gemini Live continuous/follow-up turns chime-free; chime only on wake/hotkey.
            if self._config.audio.wake_chime and ev.trigger not in {"vad", "followup"}:
                play_wake_chime(self._config.audio.sample_rate)

    def _handle_error(self, overlay: OverlayWindow, ev: ErrorEvent) -> None:
        self._log.log(f"[FIFI ERROR | {ev.source}] {ev.message}")
        self._recorder.record_event("error", source=ev.source, message=ev.message)
        overlay.error_signal.emit(ev.source, ev.message)

    def _handle_transcript(self, overlay: OverlayWindow, ev: TranscriptEvent) -> None:
        overlay.transcript_signal.emit(ev.text, ev.is_final, ev.latency_ms)
        if self._live_agent is not None:
            return
        if ev.is_final:
            self._log.log(f"[FIFI HEARD | {ev.latency_ms:.0f} ms] {ev.text}")
            snap = self._screen.latest()
            if snap.captured_at > 0.0:
                self._recorder.record_event(
                    "screen_context",
                    foreground=snap.foreground_title or snap.foreground_process,
                    url=snap.browser_url,
                    tabs=snap.browser_tabs[:6],
                    elements=[f"[{e.index}] {e.role}: {e.name[:50]}" for e in snap.elements[:10]],
                )
            with self._turn_lock:
                prev_inflight = self._inflight_prompt
                self._turn_seq += 1
                seq = self._turn_seq
            if prev_inflight is not None and not _STOP_CMD_RE.match(ev.text.strip()):
                with self._barge_lock:
                    spoken_now = " ".join(self._active_spoken_parts).strip()
                self._responder.mark_last_reply_interrupted(
                    prior_prompt=prev_inflight[1],
                    spoken_so_far=spoken_now,
                )
            self._request_debug_screenshot("before", turn_seq=seq, delay_ms=0)
            self._barge_event.set()
            if self._tts is not None:
                self._tts.stop()
            # Discard any superseded backlog items so only the latest user request runs.
            while True:
                try:
                    dropped = self._prompt_queue.get_nowait()
                    if dropped is None:
                        self._prompt_queue.put(None)
                        break
                except queue.Empty:
                    break
            self._prompt_queue.put((seq, ev.text))
        else:
            self._log.log(f"[FIFI PAUSE-HOLD] Waiting on partial: {ev.text}", also_stdout=False)
