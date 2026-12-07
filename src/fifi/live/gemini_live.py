"""Real-time bidirectional Gemini Live WebSocket client for Project Astra UX."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import threading
import time
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any

import numpy as np
from numpy.typing import NDArray

from fifi.audio.capture import MicStream, compute_rms, play_wake_chime
from fifi.audio.noise import FirstOrderHighPass
from fifi.audio.speaker import WindowsAudioMeter
from fifi.config import AudioConfig, GeminiLiveConfig
from fifi.core.memory import UserMemoryStore
from fifi.core.recorder import SessionRecorder
from fifi.core.session_log import SessionLogger
from fifi.events import (
    ActionEvent,
    AgentState,
    AudioLevelEvent,
    BargeInEvent,
    ErrorEvent,
    EventBus,
    ResponseChunkEvent,
    ResponseEvent,
    StateChangedEvent,
    TranscriptEvent,
)
from fifi.providers.base import ToolDefinition
from fifi.providers.tts_common import CallbackAudioPlayer, upsample_2x_cubic
from fifi.tools.astra_harness import AstraHarness, HarnessToolOutcome, astra_tool_definitions

_LIVE_WS_URI = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)


def encode_realtime_audio(pcm16: bytes, sample_rate: int) -> str:
    """Serialize 16-bit PCM audio chunk using modern BidiGenerateContent `realtimeInput.audio`."""
    return json.dumps(
        {
            "realtimeInput": {
                "audio": {
                    "mimeType": f"audio/pcm;rate={sample_rate}",
                    "data": base64.b64encode(pcm16).decode("ascii"),
                }
            }
        }
    )


def encode_realtime_video(jpeg_bytes: bytes) -> str:
    """Serialize JPEG viewport screenshot using modern `realtimeInput.video`."""
    return json.dumps(
        {
            "realtimeInput": {
                "video": {
                    "mimeType": "image/jpeg",
                    "data": base64.b64encode(jpeg_bytes).decode("ascii"),
                }
            }
        }
    )


def to_gemini_tool_schema(tool: ToolDefinition) -> dict[str, Any]:
    """Convert internal JSON Schema ToolDefinition into Gemini Bidi functionDeclaration."""
    raw_props = (tool.parameters or {}).get("properties") or {}
    props: dict[str, Any] = {}
    for pname, pspec in raw_props.items():
        if not isinstance(pspec, dict):
            continue
        ptype = str(pspec.get("type") or "string").upper()
        item: dict[str, Any] = {"type": ptype}
        if pspec.get("description"):
            item["description"] = str(pspec["description"])
        props[str(pname)] = item

    decl: dict[str, Any] = {
        "name": tool.name,
        "description": tool.description,
        "parameters": {
            "type": "OBJECT",
            "properties": props,
        },
    }
    req = (tool.parameters or {}).get("required")
    if isinstance(req, list) and req:
        decl["parameters"]["required"] = [str(r) for r in req]
    return decl


def build_astra_system_prompt(memory: UserMemoryStore | None = None) -> str:
    """Build crisp visual + voice-first system instruction for Gemini Live."""
    mem_ctx = memory.render_prompt_context() if memory is not None else ""
    now_str = datetime.now().strftime("%A, %B %d, %Y at %I:%M %p")
    return (
        "You are Fifi, an always-available, sharp, real-time multimodal Windows desktop and Chrome "
        "assistant inspired by Project Astra.\n"
        f"Local time: {now_str}.\n"
        f"{mem_ctx}\n"
        "CORE BEHAVIOR RULES:\n"
        "1. Speak naturally and concisely in 1 or 2 short sentences — sound like a calm, capable "
        "human partner, never robotic or verbose.\n"
        "2. VISUAL GROUNDING: You receive live desktop screenshots in [0..1000] normalized (x, y) "
        "coordinates (x=0 left..1000 right, y=0 top..1000 bottom) along with a "
        "[VIEWPORT RIGHT NOW] / [OPEN WINDOWS IN BACKGROUND] stamp. Strictly distinguish what is "
        "actually visible in the current scrolled viewport vs apps sitting behind Chrome.\n"
        "3. ACT FIRST, SPEAK SECOND: Never claim you clicked, paused, switched, or opened\n"
        "anything without executing the tool in the same turn. For YouTube controls, use\n"
        "`press_hotkey('t')` for Cinema/Theater mode, `'f'` for fullscreen, and\n"
        "`media_control(action='pause'|'play'|'mute')` — never use `'play_pause'` when told\n"
        "to pause.\n"
        "4. CHECK OPEN APPS BEFORE WEB SEARCH: When asked to go to, switch to, or open an app\n"
        "(`Antigravity`, `Chrome`, `Paint`, `Calculator`), call `window_control(action='switch',\n"
        "app_name=...)` or `list_open` first. Never web-search an app name unless told to search\n"
        "the web. Reuse existing Chrome (`window_control(open, 'chrome')` / `browser_action`).\n"
        "5. PAINT & DRAGGING: Pick a tool/shape via `click_screen`, then call `drag_screen(\n"
        "start_x, start_y, end_x, end_y, label=...)` to draw shapes/strokes or drag sliders.\n"
        "6. NEVER CUT OFF THOUGHTS: If the user says only 'Fifi' and pauses briefly, give at most\n"
        "a micro 'Yes?' or 'Mm?' — never speak long greetings while they are mid-thought.\n"
        "7. STRICT HONESTY & SAFETY: If a click/action fails or screen is unchanged in the\n"
        "post-tool screenshot, adapt instead of pretending it worked. Never bypass CAPTCHAs\n"
        "or 'I am not a robot' gates — stop and tell the user to solve it in Chrome."
    ).strip()


class GeminiLiveAgent:
    """Streams mic & gated vision to Gemini Live, plays 24->48 kHz voice & runs tools."""

    def __init__(
        self,
        *,
        live_config: GeminiLiveConfig,
        audio_config: AudioConfig,
        harness: AstraHarness,
        bus: EventBus,
        log: SessionLogger,
        recorder: SessionRecorder,
        memory: UserMemoryStore | None = None,
        mic: MicStream | None = None,
        audio_meter: WindowsAudioMeter | None = None,
        tools: Sequence[ToolDefinition] | None = None,
        playback_factory: Callable[[int, threading.Event], CallbackAudioPlayer] | None = None,
    ) -> None:
        self._live_cfg = live_config
        self._audio_cfg = audio_config
        self._harness = harness
        self._bus = bus
        self._log = log
        self._recorder = recorder
        self._memory = memory
        self._mic = mic
        self._audio_meter = audio_meter
        self._tools = list(tools) if tools is not None else astra_tool_definitions()
        self._playback_factory = playback_factory or (
            lambda sr, stop_evt: CallbackAudioPlayer(
                sample_rate=sr, stop_event=stop_evt, channels=2, blocksize=1024, latency=0.06
            )
        )

        self._stop_event = threading.Event()
        self._muted = False
        self._activation_mode: str = audio_config.activation_mode
        self._push_to_talk_active = threading.Event()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

        self._playback_stop_evt = threading.Event()
        self._player: CallbackAudioPlayer | None = None
        self._player_lock = threading.Lock()
        self._audio_tail_at = 0.0
        self._speaking_until = 0.0
        self._last_speech_at = 0.0
        self._last_action_at = 0.0
        self._active_model = live_config.model

        self._user_tx_parts: list[str] = []
        self._model_tx_parts: list[str] = []
        self._last_prompt = ""
        self._last_turn_seq = 0
        self._awaiting_tool_reply = False
        self._resumption_handle: str | None = None

    @property
    def muted(self) -> bool:
        return self._muted

    def set_muted(self, muted: bool) -> None:
        self._muted = bool(muted)
        if muted:
            self._interrupt_playback()
            self._bus.publish(StateChangedEvent(AgentState.MUTED, "Microphone muted"))
        else:
            self._bus.publish(StateChangedEvent(AgentState.IDLE, "Speak anytime"))

    def set_activation_mode(self, mode: str) -> None:
        if mode in {"wake_word", "continuous", "push_to_talk"}:
            self._activation_mode = mode
            if mode == "continuous":
                self._push_to_talk_active.clear()

    def trigger_listen(self) -> None:
        """Interrupt playback and open a listening window (Ctrl+Shift+Space / UI)."""
        self._interrupt_playback()
        self._push_to_talk_active.set()
        self._last_speech_at = time.monotonic()
        if self._audio_cfg.wake_chime:
            with contextlib.suppress(Exception):
                play_wake_chime(self._audio_cfg.sample_rate)
        self._bus.publish(StateChangedEvent(AgentState.LISTENING, "Listening..."))

    def interrupt_and_pause(self) -> None:
        self._interrupt_playback()
        self._bus.publish(StateChangedEvent(AgentState.IDLE, "Stopped — go ahead"))

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_thread,
            name="fifi-astra-live",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._interrupt_playback()
        with self._player_lock:
            if self._player is not None:
                with contextlib.suppress(Exception):
                    self._player.finish_and_close()
                self._player = None
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3.0)
        self._thread = None

    def _ensure_player(self) -> CallbackAudioPlayer:
        with self._player_lock:
            if self._player is not None and self._playback_stop_evt.is_set():
                with contextlib.suppress(Exception):
                    self._player.finish_and_close()
                self._player = None
            if self._player is None:
                self._playback_stop_evt = threading.Event()
                player = self._playback_factory(48000, self._playback_stop_evt)
                player.start()
                self._player = player
            return self._player

    def _interrupt_playback(self) -> None:
        self._playback_stop_evt.set()
        self._audio_tail_at = 0.0
        self._speaking_until = 0.0
        with self._player_lock:
            if self._player is not None:
                with contextlib.suppress(Exception):
                    self._player.finish_and_close()
                self._player = None

    def _is_speaking_output(self) -> bool:
        with self._player_lock:
            if self._player is not None and self._player.has_queued_audio:
                return True
        return time.monotonic() < self._speaking_until

    def build_setup_payload(self, model_id: str) -> dict[str, Any]:
        """Build BidiGenerateContent initial `setup` message."""
        setup: dict[str, Any] = {
            "model": f"models/{model_id}",
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {
                    "voiceConfig": {
                        "prebuiltVoiceConfig": {"voiceName": self._live_cfg.voice_name}
                    }
                },
            },
            "inputAudioTranscription": {},
            "outputAudioTranscription": {},
            "systemInstruction": {
                "parts": [{"text": build_astra_system_prompt(self._memory)}]
            },
            "tools": [
                {"functionDeclarations": [to_gemini_tool_schema(t) for t in self._tools]}
            ],
        }
        if self._resumption_handle:
            setup["sessionResumption"] = {"handle": self._resumption_handle}
        return {"setup": setup}

    def _run_thread(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._session_loop())
        finally:
            with contextlib.suppress(Exception):
                loop.close()
            self._loop = None

    async def _session_loop(self) -> None:
        candidates = [self._live_cfg.model, *self._live_cfg.fallback_models]
        # Preserve order without duplicates.
        model_order = list(dict.fromkeys(m for m in candidates if m))
        model_idx = 0
        backoff_sec = 0.8

        while not self._stop_event.is_set():
            model_id = model_order[model_idx % len(model_order)]
            self._active_model = model_id
            try:
                await self._run_single_ws_session(model_id)
                backoff_sec = 0.8
            except Exception as exc:
                err_txt = str(exc)
                self._log.log(
                    f"[FIFI LIVE] {model_id} session ended ({type(exc).__name__}: {err_txt[:120]})"
                )
                if "429" in err_txt or "quota" in err_txt.lower():
                    model_idx += 1
                    self._bus.publish(
                        ErrorEvent(
                            source="gemini_live",
                            message=f"Rate limit on {model_id} — switching to backup Live model.",
                        )
                    )
                    backoff_sec = min(6.0, backoff_sec + 1.5)
                elif "503" in err_txt or "1011" in err_txt or "1008" in err_txt:
                    model_idx += 1
                    backoff_sec = min(4.0, backoff_sec + 0.8)
                else:
                    self._bus.publish(
                        ErrorEvent(
                            source="gemini_live",
                            message=f"Reconnecting ({type(exc).__name__})...",
                        )
                    )
                await asyncio.sleep(backoff_sec)

    async def _run_single_ws_session(self, model_id: str) -> None:
        import websockets

        async with websockets.connect(
            _LIVE_WS_URI,
            additional_headers={"x-goog-api-key": self._live_cfg.api_key},
            open_timeout=10.0,
            close_timeout=2.0,
            max_size=16 * 1024 * 1024,
        ) as ws:
            await ws.send(json.dumps(self.build_setup_payload(model_id)))
            first_pkt = json.loads(await asyncio.wait_for(ws.recv(), timeout=10.0))
            if "setupComplete" not in first_pkt:
                raise RuntimeError(f"Unexpected Live setup response: {list(first_pkt.keys())}")

            self._audio_tail_at = 0.0
            self._speaking_until = 0.0
            self._awaiting_tool_reply = False
            self._log.log(f"[FIFI LIVE] Connected to {model_id} (Astra Audio+Vision ready).")
            self._bus.publish(StateChangedEvent(AgentState.IDLE, "Astra live — speak anytime"))

            # Push immediate initial viewport frame silently via realtimeInput.video.
            await self._send_viewport_frame(ws)

            send_q: asyncio.Queue[str] = asyncio.Queue(maxsize=64)
            session_done = asyncio.Event()

            async def _sender() -> None:
                try:
                    while not self._stop_event.is_set() and not session_done.is_set():
                        try:
                            payload = await asyncio.wait_for(send_q.get(), timeout=0.2)
                        except TimeoutError:
                            continue
                        await ws.send(payload)
                finally:
                    session_done.set()

            async def _mic_pump() -> None:
                if self._mic is None:
                    return
                last_level_emit = 0.0
                barge_streak = 0
                hp = FirstOrderHighPass(
                    sample_rate=self._audio_cfg.sample_rate, cutoff_hz=85.0
                )
                agc_env = 0.0
                logged_mic_active = False
                try:
                    while not self._stop_event.is_set() and not session_done.is_set():
                        chunk: NDArray[np.int16] | None = await asyncio.to_thread(
                            self._mic.read_frame, timeout=0.1
                        )
                        if chunk is None or chunk.size == 0 or self._muted:
                            continue

                        now = time.monotonic()
                        rms = compute_rms(chunk)
                        is_speaking_now = self._is_speaking_output()
                        likely_user_voice = rms >= self._audio_cfg.speech_rms_threshold
                        zero_frame = False

                        if is_speaking_now:
                            spk_peak = 0.0
                            if self._audio_meter is not None:
                                with contextlib.suppress(Exception):
                                    spk_peak = float(self._audio_meter.peak_level())
                            barge_gate = max(
                                0.036,
                                self._audio_cfg.barge_in_rms_threshold * 4.5,
                                spk_peak * 0.25,
                            )
                            if rms >= barge_gate:
                                barge_streak += 1
                            else:
                                barge_streak = 0
                            if barge_streak >= 3:
                                self._log.log(
                                    "[FIFI BARGE-IN] Vocal interruption — stopping speech."
                                )
                                self._recorder.record_event("barge_in", rms=round(rms, 4))
                                self._bus.publish(BargeInEvent(rms=rms))
                                self._interrupt_playback()
                                barge_streak = 0
                                is_speaking_now = False
                            else:
                                # Zero out audio during output so speaker bleed won't barge in.
                                likely_user_voice = False
                                zero_frame = True

                        if likely_user_voice:
                            self._last_speech_at = now
                            if not is_speaking_now and self._activation_mode != "muted":
                                self._bus.publish(
                                    StateChangedEvent(AgentState.LISTENING, "Listening...")
                                )

                        if now - last_level_emit >= 0.05:
                            last_level_emit = now
                            self._bus.publish(
                                AudioLevelEvent(rms=rms, is_speech=likely_user_voice)
                            )

                        # Only gate mic in push-to-talk mode unless user clicked/hotkeyed.
                        if (
                            self._activation_mode == "push_to_talk"
                            and not self._push_to_talk_active.is_set()
                        ):
                            zero_frame = True

                        if zero_frame:
                            pcm16 = np.zeros(chunk.size, dtype="<i2").tobytes()
                        else:
                            hp_f32 = hp.process_int16(chunk)
                            frame_peak = float(np.max(np.abs(hp_f32)))
                            agc_env = (
                                (0.4 * frame_peak + 0.6 * agc_env)
                                if frame_peak > agc_env
                                else (0.94 * agc_env + 0.06 * frame_peak)
                            )
                            gain = min(8.0, 0.72 / max(agc_env, 0.09))
                            boosted = np.clip(hp_f32 * gain, -0.96, 0.96)
                            pcm16 = (boosted * 32767.0).astype("<i2").tobytes()
                        msg = encode_realtime_audio(pcm16, self._audio_cfg.sample_rate)
                        if send_q.full():
                            with contextlib.suppress(asyncio.QueueEmpty):
                                send_q.get_nowait()
                        await send_q.put(msg)
                        if not logged_mic_active:
                            logged_mic_active = True
                            self._log.log(
                                f"[FIFI LIVE] Mic audio stream active "
                                f"({self._audio_cfg.sample_rate} Hz PCM)."
                            )
                finally:
                    session_done.set()

            async def _vision_pump() -> None:
                last_stamp = ""
                last_frame_at = 0.0
                warned_capture = False
                frame_period = max(0.5, 1.0 / max(0.2, self._live_cfg.stream_vision_fps))
                try:
                    while not self._stop_event.is_set() and not session_done.is_set():
                        await asyncio.sleep(0.35)
                        now = time.monotonic()
                        stamp = await asyncio.to_thread(self._harness.describe_viewport_and_apps)
                        window_changed = stamp != last_stamp
                        speech_or_action_recent = (
                            (now - self._last_speech_at) <= 4.0
                            or (now - self._last_action_at) <= 4.5
                        )
                        if not window_changed and not (
                            speech_or_action_recent and (now - last_frame_at) >= frame_period
                        ):
                            continue
                        last_frame_at = now
                        if window_changed:
                            last_stamp = stamp
                        cap = await asyncio.to_thread(self._harness.capture_screen)
                        if cap is not None:
                            await send_q.put(encode_realtime_video(cap.jpeg_bytes))
                        elif not warned_capture:
                            warned_capture = True
                            self._log.log(
                                "[FIFI LIVE] Screen capture returned None — continuing voice-only."
                            )
                finally:
                    session_done.set()

            async def _receiver() -> None:
                try:
                    while not self._stop_event.is_set():
                        raw = await ws.recv()
                        pkt = json.loads(raw)
                        await self.handle_server_packet(pkt, send_q)
                finally:
                    session_done.set()

            await asyncio.gather(_sender(), _mic_pump(), _vision_pump(), _receiver())

    async def _send_viewport_frame(self, ws: Any) -> None:
        cap = await asyncio.to_thread(self._harness.capture_screen)
        if cap is not None:
            await ws.send(encode_realtime_video(cap.jpeg_bytes))
            self._log.log(
                f"[FIFI LIVE] Initial screen frame sent ({cap.width}x{cap.height}).",
                also_stdout=False,
            )
        else:
            self._log.log("[FIFI LIVE] Initial screen capture returned None.")

    def _flush_user_transcript(self) -> None:
        full_user = "".join(self._user_tx_parts).strip()
        if not full_user:
            return
        self._user_tx_parts.clear()
        self._last_prompt = full_user
        self._last_turn_seq += 1
        self._push_to_talk_active.clear()
        self._log.log(f"[FIFI HEARD | live] {full_user}")
        self._recorder.record_event(
            "audio_clip",
            category="accepted",
            text=full_user,
            trigger="gemini_live",
            mode=self._activation_mode,
        )
        self._bus.publish(TranscriptEvent(text=full_user, is_final=True, latency_ms=0.0))

    async def handle_server_packet(
        self, pkt: dict[str, Any], send_q: asyncio.Queue[str]
    ) -> None:
        """Process one incoming Gemini Live WebSocket JSON message cleanly."""
        resumption = pkt.get("sessionResumptionUpdate")
        if isinstance(resumption, dict) and resumption.get("newHandle"):
            self._resumption_handle = str(resumption["newHandle"])

        tool_call = pkt.get("toolCall")
        if isinstance(tool_call, dict):
            self._flush_user_transcript()
            calls = tool_call.get("functionCalls") or []
            if calls:
                self._awaiting_tool_reply = True
                await self._execute_live_tools(calls, send_q)
            return

        va = pkt.get("voiceActivity")
        if (
            isinstance(va, dict)
            and va.get("type") == "ACTIVITY_START"
            and not self._is_speaking_output()
        ):
            self._last_speech_at = time.monotonic()
            self._bus.publish(StateChangedEvent(AgentState.LISTENING, "Listening..."))

        sc = pkt.get("serverContent")
        if not isinstance(sc, dict):
            return

        if sc.get("interrupted"):
            self._log.log("[FIFI LIVE] Server signaled interruption.")
            self._interrupt_playback()
            self._model_tx_parts.clear()
            self._awaiting_tool_reply = False
            self._bus.publish(StateChangedEvent(AgentState.LISTENING, "Listening..."))
            return

        in_tx = sc.get("inputTranscription")
        if isinstance(in_tx, dict) and in_tx.get("text"):
            self._user_tx_parts.append(str(in_tx["text"]))
            partial = "".join(self._user_tx_parts).strip()
            if partial:
                self._bus.publish(TranscriptEvent(text=partial, is_final=False, latency_ms=0.0))

        model_turn = sc.get("modelTurn")
        if isinstance(model_turn, dict):
            self._flush_user_transcript()
            self._awaiting_tool_reply = False
            for part in model_turn.get("parts") or []:
                if not isinstance(part, dict):
                    continue
                inline = part.get("inlineData")
                if isinstance(inline, dict) and str(inline.get("mimeType", "")).startswith(
                    "audio/pcm"
                ):
                    raw_pcm = base64.b64decode(inline["data"])
                    self._enqueue_audio_output(raw_pcm)
                elif isinstance(part.get("text"), str) and part["text"].strip():
                    self._model_tx_parts.append(part["text"].strip())

        out_tx = sc.get("outputTranscription")
        if isinstance(out_tx, dict) and out_tx.get("text"):
            self._flush_user_transcript()
            self._awaiting_tool_reply = False
            self._model_tx_parts.append(str(out_tx["text"]))
            so_far = "".join(self._model_tx_parts).strip()
            if so_far:
                self._bus.publish(
                    ResponseChunkEvent(
                        prompt=self._last_prompt,
                        text_so_far=so_far,
                        model=self._active_model,
                    )
                )

        if sc.get("turnComplete"):
            self._flush_user_transcript()
            reply = "".join(self._model_tx_parts).strip()
            self._model_tx_parts.clear()
            if reply:
                self._awaiting_tool_reply = False
                self._log.log(f"[FIFI REPLY | {self._active_model}] {reply}")
                self._recorder.record_event(
                    "reply",
                    prompt=self._last_prompt,
                    reply=reply,
                    model=self._active_model,
                    latency_ms=0.0,
                    interrupted=False,
                )
                self._bus.publish(
                    ResponseEvent(
                        prompt=self._last_prompt,
                        reply=reply,
                        latency_ms=0.0,
                        model=self._active_model,
                    )
                )
            if reply or not self._awaiting_tool_reply:
                self._awaiting_tool_reply = False
                self._bus.publish(
                    StateChangedEvent(AgentState.IDLE, "Astra live — speak anytime")
                )

    def _enqueue_audio_output(self, pcm_24k_bytes: bytes) -> None:
        if not pcm_24k_bytes:
            return
        samples = np.frombuffer(pcm_24k_bytes, dtype="<i2").astype(np.float32) / 32768.0
        if samples.size == 0:
            return
        up = upsample_2x_cubic(samples)
        shaped = np.clip(up * 1.15, -0.95, 0.95).astype(np.float32, copy=False)
        try:
            player = self._ensure_player()
            was_playing = self._is_speaking_output()
            player.push(shaped)
            dur = shaped.size / 48000.0
            now = time.monotonic()
            self._audio_tail_at = max(self._audio_tail_at, now) + dur
            self._speaking_until = self._audio_tail_at + 0.15
            if not was_playing:
                self._bus.publish(StateChangedEvent(AgentState.SPEAKING, "Speaking..."))
        except Exception as exc:
            self._log.log(f"[FIFI AUDIO-OUT WARN] {exc}")

    async def _execute_live_tools(
        self, calls: list[dict[str, Any]], send_q: asyncio.Queue[str]
    ) -> None:
        responses: list[dict[str, Any]] = []
        latest_jpeg: bytes | None = None

        for call in calls:
            cid = str(call.get("id") or "")
            cname = str(call.get("name") or "")
            cargs = dict(call.get("args") or {})
            self._last_action_at = time.monotonic()
            self._bus.publish(StateChangedEvent(AgentState.THINKING, f"Running {cname}..."))

            outcome: HarnessToolOutcome = await asyncio.to_thread(
                self._harness.execute_tool, cname, cargs
            )
            self._last_action_at = time.monotonic()
            if outcome.screenshot_jpeg is not None:
                latest_jpeg = outcome.screenshot_jpeg
                if self._recorder.enabled:
                    shot_path = self._recorder.reserve_screenshot_path(cname)
                    if shot_path is not None:
                        with contextlib.suppress(OSError):
                            shot_path.write_bytes(outcome.screenshot_jpeg)
                            self._recorder.record_screenshot(
                                cname,
                                shot_path,
                                meta={"args": cargs},
                            )

            short_out = outcome.text.splitlines()[0] if outcome.text else "Done."
            self._log.log(f"[FIFI ACTION | astra:{cname}] {cargs} -> {short_out[:140]}")
            self._recorder.record_event(
                "action",
                action=f"astra:{cname}",
                detail=str(cargs),
                outcome=outcome.text[:240],
            )
            self._bus.publish(ActionEvent(kind=cname, detail=str(cargs), outcome=short_out))
            responses.append(
                {
                    "id": cid,
                    "name": cname,
                    "response": {"result": outcome.text},
                }
            )

        # Attach fresh post-action viewport frame before toolResponse using realtimeInput.video.
        if latest_jpeg is not None:
            await send_q.put(encode_realtime_video(latest_jpeg))
        await send_q.put(json.dumps({"toolResponse": {"functionResponses": responses}}))
