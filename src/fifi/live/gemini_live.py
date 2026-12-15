"""Real-time bidirectional Gemini Live WebSocket client for Project Fifi UX."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any

import numpy as np
from numpy.typing import NDArray

from fifi.audio.capture import MicStream, compute_rms, play_wake_chime
from fifi.audio.noise import FirstOrderHighPass
from fifi.audio.speaker import WindowsAudioMeter
from fifi.audio.voice_gate import VoiceOwnerGate
from fifi.config import AudioConfig, GeminiLiveConfig
from fifi.core.intent_gate import clarification_for_intent

if TYPE_CHECKING:
    from fifi.audio.speaker import SpeakerVerifier
    from fifi.core.memory import UserMemoryStore
    from fifi.core.recorder import SessionRecorder
    from fifi.core.session_log import SessionLogger
    from fifi.core.skills import SkillKnowledgeStore
from fifi.core.skills import adapt_skills_context_for_fifi
from fifi.core.tier_orchestrator import TierOrchestrator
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
from fifi.providers.tts_common import CallbackAudioPlayer, StreamingCubicUpsampler
from fifi.tools.fifi_harness import (
    FifiHarness,
    HarnessToolOutcome,
    _is_repeatable_hotkey,
    fifi_tool_definitions,
    jpegs_mean_diff,
    jpegs_region_diff,
)

_LIVE_WS_URI = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)

_FAILURE_MARKERS = (
    "[warn",
    "could not",
    "still open",
    "failed",
    "not found",
    "no open",
    "unable to",
)


def _normalize_reply(text: str) -> str:
    """Lower-case, alphanumeric-only form used for duplicate detection."""
    return " ".join(re.findall(r"[a-z0-9]+", text.lower()))


def _is_duplicate_reply(
    recent: Sequence[tuple[str, str, float]],
    prompt: str,
    reply: str,
    now: float,
    *,
    window: float = 10.0,
) -> bool:
    """True when the same prompt already produced the same reply recently."""
    reply_key = _normalize_reply(reply)
    if not reply_key:
        return False
    prompt_key = _normalize_reply(prompt)
    for prior_prompt, prior_reply, at in reversed(recent):
        if now - at > window:
            break
        if prior_prompt == prompt_key and prior_reply == reply_key:
            return True
    return False


def _should_suppress_reply(
    recent: Sequence[tuple[str, str, float]],
    last_prompt_key: str,
    prompt: str,
    reply: str,
    now: float,
    actions_since_reply: int,
    *,
    window: float = 15.0,
) -> bool:
    """Suppress exact repeats and paraphrases that follow no new tool evidence."""
    if not reply.strip():
        return False
    if _is_duplicate_reply(recent, prompt, reply, now, window=window):
        return True
    prompt_key = _normalize_reply(prompt)
    return bool(
        last_prompt_key
        and prompt_key == last_prompt_key
        and actions_since_reply == 0
    )


def _is_self_echo(
    transcript: str,
    spoken_history: Sequence[tuple[str, float]],
    now: float,
    *,
    window: float = 90.0,
) -> bool:
    """Return True when a live transcript echoes one of Fifi's own recent replies."""
    t_norm = _normalize_reply(transcript)
    t_words = t_norm.split()
    if len(t_words) < 4:
        return False
    t_set = set(t_words)
    for prior_reply, at in reversed(spoken_history):
        if now - at > window:
            break
        if not prior_reply:
            continue
        if t_norm == prior_reply or t_norm in prior_reply or prior_reply in t_norm:
            return True
        r_set = set(prior_reply.split())
        shared = len(t_set & r_set)
        overlap = shared / float(max(1, min(len(t_set), len(r_set))))
        if shared >= 4 and overlap >= 0.85:
            return True
    return False


_SUCCESS_CLAIM_RE = re.compile(
    r"\b(done|closed|opened|filled|saved|sent|switched|typed|completed|"
    r"success(?:ful(?:ly)?)?|placed|drew|created|set)\b",
    re.IGNORECASE,
)
_FAILURE_ACK_RE = re.compile(
    r"\b(couldn'?t|could not|can'?t|cannot|failed|unable|didn'?t|did not|"
    r"still open|not able|apolog|sorry|no luck|wrong)\b",
    re.IGNORECASE,
)


def _looks_like_failure(text: str) -> bool:
    """True when a tool outcome reports a failed or unverified action."""
    low = (text or "").lower()
    return any(marker in low for marker in _FAILURE_MARKERS)


def _claims_success(text: str) -> bool:
    """True when a spoken reply asserts that something was accomplished."""
    return bool(_SUCCESS_CLAIM_RE.search(text or ""))


def _acknowledges_failure(text: str) -> bool:
    """True when a spoken reply already admits something went wrong."""
    return bool(_FAILURE_ACK_RE.search(text or ""))


def _verification_directive(outcome_text: str) -> str:
    """Append an explicit do-not-claim-success note after a failed tool outcome."""
    low = (outcome_text or "").lower()
    if any(marker in low for marker in _FAILURE_MARKERS):
        return (
            "\n[VERIFY: this action did NOT succeed. Do not claim success; explain what "
            "failed and what you will try next.]"
        )
    return ""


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


def encode_client_content_text(text: str, *, turn_complete: bool = True) -> str:
    """Serialize a proactive `clientContent` turn or silent context note for Gemini Live."""
    return json.dumps(
        {
            "clientContent": {
                "turns": [{"role": "user", "parts": [{"text": text}]}],
                "turnComplete": turn_complete,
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
    props.update(
        {
            "intent_confidence": {
                "type": "INTEGER",
                "description": (
                    "Confidence from 0 to 100 that you understood the user's intended "
                    "outcome, not confidence in executing this tool."
                ),
            },
            "understood_intent": {
                "type": "STRING",
                "description": "Brief restatement of the user's intended outcome.",
            },
            "clarification_question": {
                "type": "STRING",
                "description": (
                    "Question for the user when intent is ambiguous or confidence is low."
                ),
            },
        }
    )

    decl: dict[str, Any] = {
        "name": tool.name,
        "description": tool.description,
        "parameters": {
            "type": "OBJECT",
            "properties": props,
        },
    }
    req = (tool.parameters or {}).get("required")
    required = [str(r) for r in req if isinstance(r, str)] if isinstance(req, list) else []
    decl["parameters"]["required"] = [
        *required,
        "intent_confidence",
        "understood_intent",
        "clarification_question",
    ]
    return decl


def build_fifi_system_prompt(
    memory: UserMemoryStore | None = None,
    skills: SkillKnowledgeStore | None = None,
    intent_confidence_threshold: float = 0.80,
) -> str:
    """Build crisp visual + voice-first system instruction for Gemini Live."""
    mem_ctx = memory.render_prompt_context() if memory is not None else ""
    skills_ctx = ""
    if skills is not None:
        raw_skills = skills.select_prompt_context(
            "desktop browser gmail youtube notes", max_chars=1400
        )
        skills_ctx = adapt_skills_context_for_fifi(raw_skills).strip()
    extra_ctx = "\n".join(part for part in (mem_ctx, skills_ctx) if part.strip())
    now_str = datetime.now().strftime("%A, %B %d, %Y at %I:%M %p")
    return (
        "You are Fifi, an always-available, sharp, real-time multimodal Windows desktop and Chrome "
        "assistant inspired by Project Fifi.\n"
        f"Local time: {now_str}.\n"
        f"{extra_ctx}\n"
        "CORE BEHAVIOR RULES:\n"
        "1. CALM HUMAN VOICE & SINGLE SUMMARY: Never start speaking before running tool calls — "
        "invoke ALL needed tools silently FIRST, then give ONE calm 1-2 sentence summary after "
        "finished. Never repeat or rephrase a completion summary you already delivered.\n"
        f"2. INTENT GATE: Before every tool call, restate the user's intended outcome and report "
        f"intent_confidence from 0 to 100. Do not execute action tools below "
        f"{round(intent_confidence_threshold * 100)}/100. If the request has multiple plausible "
        "meanings, a target is unclear, or required information is missing, call no action tool; "
        "ask one concise clarifying question and wait for the user's answer. Confidence in "
        "coordinates is not confidence in intent.\n"
        "3. OBSERVE FIRST BEFORE ACTING: You already see the latest desktop screenshot in "
        "[0..1000] coordinates. Before opening new URLs/apps or guessing locations, check what is "
        "currently open (`inspect_screen(query=...)`, `browser_action(action='list_tabs')`, or "
        "`window_control(action='list_open')`). If the user questions what is open or closed, "
        "re-check with those tools before answering; never guess. On 'scroll down'/'scroll up', "
        "call `scroll_screen` ONCE and stop.\n"
        "4. APPS, CHROME TABS & YOUTUBE DIRECTLY: Always use "
        "`window_control(action='open'|'switch', app_name=...)` for desktop apps — NEVER click "
        "Windows Search/taskbar via `type_text`. "
        "Use `browser_action(action='list_tabs'|'switch_tab'|'open_url'|'search_youtube', "
        "value=...)` to reuse existing Chrome tabs (`gmail`, `youtube`) without creating "
        "duplicate tabs; if multiple tabs match, ask the user which one they want. Click "
        "visible YouTube thumbnails directly with `click_screen(x, y, label=...)`.\n"
        "5. DELEGATE MULTI-STEP TASKS TO `start_task` (PLANNER): You are fast voice/eyes for "
        "1-step reflexes (chat, open/switch/close app, single scroll, media, calculator, "
        "memory_or_notes, single URL or single arrow key move). Whenever the user asks for any "
        "multi-step, spatial, or stateful workflow (drawing in Paint, playing games like 2048 "
        "beyond one move, multi-step Gmail compose/search, filling forms, or retrying after a "
        "failed click), IMMEDIATELY call `start_task(goal=...)` with the complete goal "
        "proactively — NEVER ask permission to start a background task — briefly say you started "
        "it, and watch continuously via the live screen video + `[LIVE TASK PROGRESS]` updates. "
        "Stay quiet through the first 2+ turns (~25s) while the planner starts up; DO NOT call "
        "`nudge_task` on an initial board/focus click unless a blocking popup/error or wrong app "
        "persists across steps. When `[BACKGROUND TASK UPDATE]` reports `DONE`, sanity-check "
        "your latest live screen frame before confirming (only call `start_task` again if the "
        "requested outcome is still visibly missing); relay questions via `resume_task` "
        "naturally.\n"
        "6. GMAIL, GAMES & PAINT DIRECTLY: When calling `type_text`, ALWAYS pass the exact field "
        "`label` ('To', 'Subject', 'Message body', 'Search') so UIA hits editable fields cleanly "
        "(use `press_enter=False` for Subject/Message body, `press_enter=True` after `To`). Use "
        "`coordinate_only=True` for Paint canvas or HTML `<canvas>` game boards, and `;`-separated "
        "sequences in `press_hotkey` (`up; left; down; right`) for quick multi-key game moves.\n"
        "7. WARM GREETINGS & REAL RULE PERSISTENCE: When the user greets you ('Hey Fifi', "
        "'Fifi'), reply warmly in a short phrase (e.g., 'Hey, how can I help?') — NEVER say "
        "'Mm?' or 'Hm?'. Whenever the user corrects you or teaches a preference/workflow, "
        "IMMEDIATELY call `memory_or_notes(action='skill_save'|'rule'|'remember'|'feedback', "
        "key=..., value=...)` BEFORE saying you saved it.\n"
        "8. VISUAL VERIFICATION, UNSAVED CLOSE SAFETY & LANGUAGE: Check screenshots/warnings "
        "after actions. If text landed in the wrong box, undo (`press_hotkey('ctrl+z')` or click "
        "with `clear_first=True`) FIRST before retrying; NEVER claim success when `[WARN:` or "
        "`Could not` appears. NEVER pass `force=True` on `window_control(close)` unless the user "
        "explicitly confirms discarding unsaved work. Respond in English unless directly asked "
        "otherwise, and ignore faint background TV/chatter."
    ).strip()


class GeminiLiveAgent:
    """Streams mic & vision to Gemini Live, plays continuous 48/44.1 kHz voice & runs tools."""

    def __init__(
        self,
        *,
        live_config: GeminiLiveConfig,
        audio_config: AudioConfig,
        harness: FifiHarness,
        bus: EventBus,
        log: SessionLogger,
        recorder: SessionRecorder,
        memory: UserMemoryStore | None = None,
        skills: SkillKnowledgeStore | None = None,
        mic: MicStream | None = None,
        audio_meter: WindowsAudioMeter | None = None,
        speaker_verifier: SpeakerVerifier | None = None,
        voice_gate_mode: str = "permissive",
        orchestrator: TierOrchestrator | None = None,
        tools: Sequence[ToolDefinition] | None = None,
        playback_factory: Callable[[int, threading.Event], CallbackAudioPlayer] | None = None,
        intent_confidence_threshold: float = 0.80,
    ) -> None:
        self._live_cfg = live_config
        self._audio_cfg = audio_config
        self._harness = harness
        self._orchestrator = orchestrator
        self._intent_confidence_threshold = intent_confidence_threshold
        self._bus = bus
        self._log = log
        self._recorder = recorder
        self._memory = memory
        self._skills = skills
        self._mic = mic
        self._audio_meter = audio_meter
        self._owner_gate: VoiceOwnerGate | None = (
            VoiceOwnerGate(
                speaker_verifier,
                sample_rate=audio_config.sample_rate,
                speech_rms_threshold=audio_config.speech_rms_threshold,
                min_similarity=audio_config.speaker_verify_threshold,
                enabled=self._owner_gate_enabled,
                log=self._log.log,
                mode=voice_gate_mode,
            )
            if speaker_verifier is not None
            else None
        )
        self._tools = list(tools) if tools is not None else fifi_tool_definitions()
        self._playback_factory = playback_factory or (
            lambda sr, stop_evt: CallbackAudioPlayer(
                sample_rate=sr, stop_event=stop_evt, channels=2, blocksize=1024, latency=0.06
            )
        )

        self._stop_event = threading.Event()
        self._muted = False
        self._activation_mode: str = audio_config.activation_mode
        self._push_to_talk_active = threading.Event()
        self._force_vision_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

        self._playback_stop_evt = threading.Event()
        self._player: CallbackAudioPlayer | None = None
        self._player_lock = threading.Lock()
        self._upsampler = StreamingCubicUpsampler()
        self._audio_tail_at = 0.0
        self._speaking_until = 0.0
        self._last_speech_at = 0.0
        self._last_action_at = 0.0
        self._last_reply_at = 0.0
        self._recent_replies: list[tuple[str, str, float]] = []
        self._spoken_history: list[tuple[str, float]] = []
        self._last_reply_prompt_key = ""
        self._actions_since_reply = 0
        self._active_model = live_config.model

        self._user_tx_parts: list[str] = []
        self._model_tx_parts: list[str] = []
        self._last_prompt = ""
        self._last_turn_seq = 0
        self._awaiting_tool_reply = False
        self._tool_running = False
        self._resumption_handle: str | None = None
        self._turn_failure_text = ""
        self._turn_suppressed_echo = False
        self._clarification_pending = False
        self._clarification_question = ""
        self._pending_notifications: deque[str] = deque(maxlen=16)
        self._pending_context_notes: deque[str] = deque(maxlen=24)
        self._notify_lock = threading.Lock()
        self._voice_task_active = False

    @property
    def has_active_voice_task(self) -> bool:
        """Whether a background `TaskManager` run was triggered from Live voice."""
        return self._voice_task_active

    def clear_active_voice_task(self) -> None:
        """Mark the voice-triggered background task finished/handled."""
        self._voice_task_active = False

    def notify_background_event(self, text: str) -> None:
        """Queue a concise background task completion/pause message for Live voice."""
        cleaned = " ".join(str(text or "").split()).strip()
        if not cleaned:
            return
        with self._notify_lock:
            self._pending_notifications.append(cleaned)

    def notify_background_context(self, text: str) -> None:
        """Queue a silent step-progress note (turnComplete=False) while watching a task."""
        cleaned = " ".join(str(text or "").split()).strip()
        if not cleaned:
            return
        with self._notify_lock:
            self._pending_context_notes.append(cleaned)

    def _owner_gate_enabled(self) -> bool:
        """Whether the voice-owner gate should run for this chunk."""
        cfg = self._audio_cfg
        if not cfg.speaker_verify_enabled or cfg.speaker_verify_mode == "off":
            return False
        if cfg.speaker_verify_mode == "always":
            return True
        if self._audio_meter is None:
            return False
        try:
            return float(self._audio_meter.peak_level()) >= 0.015
        except Exception:
            return False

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

    def set_voice_verify_mode(self, mode: str) -> None:
        """Change the voice-owner gate mode at runtime.

        Modes: "always" (block non-owner), "permissive" (log but forward),
        "off" (bypass verification).
        """
        if self._owner_gate is not None:
            self._owner_gate.set_mode(mode)
        self._log.log(f"[FIFI VOICE] Verify mode: {mode}")

    def re_enroll_voice(self) -> bool:
        """Clear the saved voiceprint and re-enroll from the next spoken chunk."""
        if self._owner_gate is not None:
            return self._owner_gate.re_enroll()
        return False

    def voice_verify_status(self) -> dict[str, object]:
        """Return current voice-verification status for debug/overlay."""
        if self._owner_gate is None:
            return {"enabled": False, "enrolled": False, "mode": "off"}
        return {
            "enabled": True,
            "enrolled": self._owner_gate._verifier.is_enrolled,
            "mode": self._owner_gate.mode,
            "sample_count": self._owner_gate._verifier.sample_count,
        }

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
            name="fifi-live",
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
                self._upsampler.reset()
                player = self._playback_factory(48000, self._playback_stop_evt)
                player.start()
                self._player = player
            return self._player

    def _interrupt_playback(self) -> None:
        self._playback_stop_evt.set()
        self._audio_tail_at = 0.0
        self._speaking_until = 0.0
        self._upsampler.reset()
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
            "realtimeInputConfig": {
                "automaticActivityDetection": {
                    "disabled": False,
                    "endOfSpeechSensitivity": "END_SENSITIVITY_LOW",
                    "silenceDurationMs": 750,
                }
            },
            "inputAudioTranscription": {},
            "outputAudioTranscription": {},
            "systemInstruction": {
                "parts": [
                    {
                        "text": build_fifi_system_prompt(
                            self._memory,
                            self._skills,
                            self._intent_confidence_threshold,
                        )
                    }
                ]
            },
            "contextWindowCompression": {"slidingWindow": {}},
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
            self._tool_running = False
            self._log.log(f"[FIFI LIVE] Connected to {model_id} (Fifi Audio+Vision ready).")
            self._bus.publish(StateChangedEvent(AgentState.IDLE, "Fifi live — speak anytime"))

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
                    sample_rate=self._audio_cfg.sample_rate, cutoff_hz=60.0
                )
                agc_env = 0.0
                logged_mic_active = False
                was_voice = False
                try:
                    while not self._stop_event.is_set() and not session_done.is_set():
                        chunk: NDArray[np.int16] | None = await asyncio.to_thread(
                            self._mic.read_frame, timeout=0.1
                        )
                        if chunk is None or chunk.size == 0 or self._muted:
                            continue

                        if self._owner_gate is not None:
                            chunk = await asyncio.to_thread(self._owner_gate.filter, chunk)
                            if chunk.size == 0:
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
                            if not was_voice:
                                self._force_vision_evt.set()
                            self._last_speech_at = now
                            if not is_speaking_now and self._activation_mode != "muted":
                                self._bus.publish(
                                    StateChangedEvent(AgentState.LISTENING, "Listening...")
                                )
                        was_voice = likely_user_voice

                        if now - last_level_emit >= 0.05:
                            last_level_emit = now
                            self._bus.publish(
                                AudioLevelEvent(rms=rms, is_speech=likely_user_voice)
                            )

                        if (
                            not is_speaking_now
                            and (now - self._audio_tail_at) < 0.65
                            and not likely_user_voice
                        ):
                            zero_frame = True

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
                            gain = min(10.0, 0.72 / max(agc_env, 0.068))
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
                last_sent_jpeg: bytes | None = None
                warned_capture = False
                frame_period = max(0.5, 1.0 / max(0.2, self._live_cfg.stream_vision_fps))
                try:
                    while not self._stop_event.is_set() and not session_done.is_set():
                        await asyncio.sleep(0.20)
                        if self._tool_running or self._awaiting_tool_reply:
                            continue
                        now = time.monotonic()
                        forced = self._force_vision_evt.is_set()
                        if not forced and (now - self._last_reply_at) < 0.35:
                            continue
                        stamp = await asyncio.to_thread(self._harness.describe_viewport_and_apps)
                        window_changed = stamp != last_stamp
                        speech_recent = (now - self._last_speech_at) <= 6.0
                        task_due = self._voice_task_active and (
                            (now - last_frame_at) >= max(1.0, frame_period)
                        )
                        idle_due = (now - last_frame_at) >= 3.5
                        active_due = speech_recent and ((now - last_frame_at) >= frame_period)
                        if (
                            not window_changed
                            and not forced
                            and not active_due
                            and not task_due
                            and not idle_due
                        ):
                            continue
                        if forced:
                            self._force_vision_evt.clear()
                        cap = await asyncio.to_thread(self._harness.capture_screen)
                        if cap is not None:
                            if (
                                not window_changed
                                and not forced
                                and last_sent_jpeg is not None
                                and jpegs_mean_diff(last_sent_jpeg, cap.jpeg_bytes) < 0.45
                                and (now - last_frame_at) < 5.0
                            ):
                                continue
                            last_frame_at = now
                            last_stamp = stamp
                            last_sent_jpeg = cap.jpeg_bytes
                            self._harness.record_live_vision_frame(cap.jpeg_bytes)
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
                    while not self._stop_event.is_set() and not session_done.is_set():
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=0.25)
                        except TimeoutError:
                            continue
                        pkt = json.loads(raw)
                        await self.handle_server_packet(pkt, send_q)
                finally:
                    session_done.set()

            async def _notification_pump() -> None:
                try:
                    while not self._stop_event.is_set() and not session_done.is_set():
                        await asyncio.sleep(0.15)
                        if self._tool_running or self._awaiting_tool_reply:
                            continue
                        ctx_msg = ""
                        next_msg = ""
                        with self._notify_lock:
                            if self._pending_context_notes:
                                ctx_msg = self._pending_context_notes.popleft()
                            elif (
                                self._pending_notifications
                                and not self._is_speaking_output()
                            ):
                                next_msg = self._pending_notifications.popleft()
                        if ctx_msg:
                            await send_q.put(
                                encode_client_content_text(
                                    f"[LIVE TASK PROGRESS] {ctx_msg}",
                                    turn_complete=False,
                                )
                            )
                        elif next_msg:
                            payload_text = (
                                next_msg
                                if next_msg.startswith("[")
                                else f"[BACKGROUND TASK UPDATE] {next_msg}"
                            )
                            await send_q.put(encode_client_content_text(payload_text))
                finally:
                    session_done.set()

            await asyncio.gather(
                _sender(), _mic_pump(), _vision_pump(), _notification_pump(), _receiver()
            )

    async def _send_viewport_frame(self, ws: Any) -> None:
        cap = await asyncio.to_thread(self._harness.capture_screen)
        if cap is not None:
            self._harness.record_live_vision_frame(cap.jpeg_bytes)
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
        now = time.monotonic()
        if _is_self_echo(full_user, self._spoken_history, now):
            self._turn_suppressed_echo = True
            self._log.log(f"[FIFI IGNORED ECHO | live] {full_user}")
            return
        self._turn_suppressed_echo = False
        self._last_prompt = full_user
        self._clarification_pending = False
        self._clarification_question = ""
        self._last_reply_prompt_key = ""
        self._actions_since_reply = 0
        self._turn_failure_text = ""
        self._last_turn_seq += 1
        self._harness.set_turn_context(self._last_turn_seq, full_user)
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
            self._force_vision_evt.set()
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
            reply = self._honest_reply(reply)
            now = time.monotonic()
            suppress = bool(reply) and _should_suppress_reply(
                self._recent_replies,
                self._last_reply_prompt_key,
                self._last_prompt,
                reply,
                now,
                self._actions_since_reply,
            )
            if reply and not suppress:
                self._awaiting_tool_reply = False
                self._last_reply_at = now
                self._last_reply_prompt_key = _normalize_reply(self._last_prompt)
                self._actions_since_reply = 0
                self._recent_replies.append(
                    (_normalize_reply(self._last_prompt), _normalize_reply(reply), now)
                )
                self._recent_replies = [
                    item for item in self._recent_replies if now - item[2] <= 15.0
                ]
                self._spoken_history.append((_normalize_reply(reply), now))
                self._spoken_history = [
                    item for item in self._spoken_history if now - item[1] <= 90.0
                ][-12:]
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
            elif suppress:
                self._awaiting_tool_reply = False
                self._log.log(
                    f"[FIFI REPLY SUPPRESSED duplicate | {self._active_model}] {reply}"
                )
            if reply or not self._awaiting_tool_reply:
                self._awaiting_tool_reply = False
                self._upsampler.reset()
                self._bus.publish(
                    StateChangedEvent(AgentState.IDLE, "Fifi live — speak anytime")
                )
            self._turn_failure_text = ""
            self._turn_suppressed_echo = False

    def _honest_reply(self, reply: str) -> str:
        """Replace a success claim with the real failure when the last tool failed."""
        failure = self._turn_failure_text
        if (
            not reply
            or not failure
            or not _claims_success(reply)
            or _acknowledges_failure(reply)
        ):
            return reply
        short = failure.splitlines()[0][:140]
        self._log.log(f"[FIFI REPLY CORRECTED | {self._active_model}] {reply}")
        return f"I couldn't complete that last step: {short}"

    def _enqueue_audio_output(self, pcm_24k_bytes: bytes) -> None:
        if not pcm_24k_bytes:
            return
        samples = np.frombuffer(pcm_24k_bytes, dtype="<i2").astype(np.float32) / 32768.0
        if samples.size == 0:
            return
        try:
            player = self._ensure_player()
            player_sr = int(getattr(player, "sample_rate", 48000))
            if player_sr == 48000:
                out_pcm = self._upsampler.process(samples)
            elif player_sr == 24000:
                out_pcm = samples
            else:
                pcm_48k = self._upsampler.process(samples)
                target_len = max(1, round(pcm_48k.size * (player_sr / 48000.0)))
                xp = np.arange(pcm_48k.size, dtype=np.float32)
                x_new = np.linspace(0.0, max(0, pcm_48k.size - 1), target_len, dtype=np.float32)
                out_pcm = np.interp(x_new, xp, pcm_48k).astype(np.float32)
            peak = float(np.max(np.abs(out_pcm)))
            if peak > 0.001:
                target_gain = min(1.08, 0.72 / peak) if peak > 0.72 else 1.08
                shaped = np.tanh((out_pcm * target_gain) * 0.95) * 0.98
                shaped = shaped.astype(np.float32, copy=False)
            else:
                shaped = out_pcm.astype(np.float32, copy=False)
            was_playing = self._is_speaking_output()
            player.push(np.asarray(shaped, dtype=np.float32))
            dur = shaped.size / float(max(1, player_sr))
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

        self._tool_running = True
        self._actions_since_reply += len(calls)
        try:
            for call in calls:
                cid = str(call.get("id") or "")
                cname = str(call.get("name") or "")
                cargs = dict(call.get("args") or {})
                if self._turn_suppressed_echo:
                    responses.append(
                        {
                            "id": cid,
                            "name": cname,
                            "response": {
                                "result": "Ignored tool call triggered by speaker self-echo.",
                                "error": "self_echo",
                            },
                        }
                    )
                    continue
                if self._clarification_pending:
                    question = self._clarification_question or (
                        "Please clarify what action you want."
                    )
                    responses.append(
                        {
                            "id": cid,
                            "name": cname,
                            "response": {
                                "result": (
                                    "No tool was executed. Ask the user this clarification "
                                    f"question and wait for a new user message: {question}"
                                ),
                                "error": "clarification_pending",
                            },
                        }
                    )
                    continue
                raw_confidence = cargs.get("intent_confidence")
                intent_confidence = (
                    raw_confidence
                    if isinstance(raw_confidence, int)
                    and not isinstance(raw_confidence, bool)
                    and 0 <= raw_confidence <= 100
                    else None
                )
                understood_intent = str(cargs.get("understood_intent") or "").strip()
                clarification_question = str(
                    cargs.get("clarification_question") or ""
                ).strip()
                clarification = (
                    None
                    if cname in {"inspect_screen", "task_status", "nudge_task", "cancel_task"}
                    else clarification_for_intent(
                        confidence=intent_confidence,
                        understood_intent=understood_intent,
                        goal=self._last_prompt,
                        threshold=self._intent_confidence_threshold,
                        question=clarification_question,
                    )
                )
                if clarification is not None:
                    self._clarification_pending = True
                    self._clarification_question = clarification
                    self._log.log(
                        f"[INTENT GATE] blocked tool={cname} "
                        f"confidence={intent_confidence!r} "
                        f"threshold={self._intent_confidence_threshold:.2f}"
                    )
                    responses.append(
                        {
                            "id": cid,
                            "name": cname,
                            "response": {
                                "result": (
                                    "No tool was executed because user intent was unclear. "
                                    "Ask the user this clarification question verbatim, wait "
                                    "for a new user message, and do not retry an action in this "
                                    f"turn: {self._clarification_question}"
                                ),
                                "error": "clarification_needed",
                            },
                        }
                    )
                    continue
                action_args = {
                    key: value
                    for key, value in cargs.items()
                    if key
                    not in {
                        "intent_confidence",
                        "understood_intent",
                        "clarification_question",
                    }
                }
                self._last_action_at = time.monotonic()
                self._bus.publish(StateChangedEvent(AgentState.THINKING, f"Running {cname}..."))

                # ── Capture "before" screenshot for verification ──────────
                before_jpeg: bytes | None = None
                try:
                    before_cap = await asyncio.to_thread(self._harness.capture_screen)
                    if before_cap is not None:
                        before_jpeg = before_cap.jpeg_bytes
                except Exception:
                    before_jpeg = None

                if cname == "start_task":
                    self._voice_task_active = True
                    with self._notify_lock:
                        self._pending_context_notes.clear()
                elif cname == "cancel_task":
                    self._voice_task_active = False

                # ── Execute the exact tool the model requested ─────────────
                # The tier orchestrator's CLI/Desktop/Browser tiers are still
                # placeholders, so routing through it here would replace real
                # tool calls with "executed (placeholder)" text.  Run the
                # harness directly; tier routing stays available for the
                # planning layer once its tiers actually execute tools.
                outcome: HarnessToolOutcome = await asyncio.to_thread(
                    self._harness.execute_tool, cname, action_args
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
                                    width=outcome.screenshot_width,
                                    height=outcome.screenshot_height,
                                    meta={"args": action_args},
                                )

                # ── Verify: did the screen actually change? ────────────────
                verified = True
                if outcome.screenshot_jpeg is not None and before_jpeg is not None:
                    try:
                        mean_diff = jpegs_mean_diff(before_jpeg, outcome.screenshot_jpeg)
                        center_diff = jpegs_region_diff(
                            before_jpeg,
                            outcome.screenshot_jpeg,
                            500.0,
                            520.0,
                            rx_norm=360.0,
                            ry_norm=360.0,
                        )
                        diff = max(mean_diff, center_diff)
                        is_nav_key = cname == "press_hotkey" and _is_repeatable_hotkey(
                            str(action_args.get("keys") or "")
                        )
                        min_diff = 0.015 if is_nav_key else 0.05
                        if diff < min_diff and not _looks_like_failure(outcome.text):
                            verified = False
                            if self._log:
                                self._log.log(
                                    f"[FIFI VERIFY] No screen change after {cname} "
                                    f"(diff={diff:.3f}); marking unverified."
                                )
                    except Exception:
                        verified = True  # Can't verify; assume OK

                short_out = outcome.text.splitlines()[0] if outcome.text else "Done."
                self._log.log(
                    f"[FIFI ACTION | fifi:{cname}] {action_args} -> {short_out[:140]}"
                )
                self._recorder.record_event(
                    "action",
                    action=f"fifi:{cname}",
                    detail=str(action_args),
                    outcome=outcome.text[:240],
                )
                self._bus.publish(
                    ActionEvent(kind=cname, detail=str(action_args), outcome=short_out)
                )
                response_payload: dict[str, Any] = {
                    "result": outcome.text + _verification_directive(outcome.text)
                }
                if _looks_like_failure(outcome.text) or not verified:
                    response_payload["error"] = "ACTION FAILED OR UNVERIFIED"
                    if not self._turn_failure_text:
                        self._turn_failure_text = outcome.text
                responses.append(
                    {
                        "id": cid,
                        "name": cname,
                        "response": response_payload,
                    }
                )

            # Attach fresh post-action viewport frame before toolResponse using realtimeInput.video.
            if latest_jpeg is not None:
                self._harness.record_live_vision_frame(latest_jpeg)
                await send_q.put(encode_realtime_video(latest_jpeg))
            await send_q.put(json.dumps({"toolResponse": {"functionResponses": responses}}))
        finally:
            self._tool_running = False
