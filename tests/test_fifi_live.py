"""Unit tests for lean Fifi Gemini Live voice/vision runtime and desktop action harness."""

from __future__ import annotations

import asyncio
import base64
import ctypes
import io
import json
import sys
import threading
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray
from PIL import Image, ImageDraw

from fifi.config import AudioConfig, FifiConfig, GeminiLiveConfig, SafetyConfig
from fifi.core.app import FifiDesktopApp
from fifi.core.improvement import ImprovementStore
from fifi.core.memory import UserMemoryStore
from fifi.core.recorder import SessionRecorder
from fifi.core.session_log import SessionLogger
from fifi.core.skills import SkillKnowledgeStore
from fifi.events import ActionEvent, EventBus, ResponseEvent, TranscriptEvent
from fifi.live.gemini_live import (
    GeminiLiveAgent,
    build_fifi_system_prompt,
    encode_realtime_audio,
    to_gemini_tool_schema,
)
from fifi.providers.tts_common import StreamingCubicUpsampler
from fifi.tools.cua_bridge import CuaDriverBridge
from fifi.tools.fifi_harness import (
    FifiHarness,
    ViewportCapture,
    fifi_tool_definitions,
    jpegs_region_diff,
    normalize_to_screen_px,
)


def test_fifi_config_load_reads_gemini_key_and_keeps_gestures_off_by_default(
    tmp_path: Path, monkeypatch: Any
) -> None:
    cfg_default = FifiConfig()
    assert cfg_default.gestures.enabled is False
    assert cfg_default.overlay.expanded_by_default is False
    assert cfg_default.live.api_key == ""
    assert cfg_default.live.model == "gemini-4-live"

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    (tmp_path / ".env").write_text("GEMINI_API_KEY=test-secret-abc\n", encoding="utf-8")
    loaded = FifiConfig.load(Path("missing.yaml"))
    assert loaded.live.api_key == "test-secret-abc"


def test_fifi_harness_viewport_separation_coords_safety_and_media(
    tmp_path: Path, monkeypatch: Any
) -> None:
    fake_jpg = b"\xff\xd8\xff\xe0TESTJPEG"
    cap = ViewportCapture(jpeg_bytes=fake_jpg, origin_x=0, origin_y=0, width=1920, height=1080)

    # DPI-aware normalization maps 0..1000 cleanly to 1920x1080 bounds.
    px, py = normalize_to_screen_px(500, 1000, bounds=(0, 0, 1920, 1080))
    assert px == 960
    assert py == 1079

    clicks: list[tuple[int, int, str, int]] = []
    scrolls: list[tuple[int, int, str, int]] = []
    typed: list[tuple[str, bool]] = []
    sent_vks: list[tuple[int, ...]] = []

    drags: list[tuple[int, int, int, int]] = []
    monkeypatch.setattr(
        "fifi.tools.fifi_harness.focus_window_reliable",
        lambda hint: 101 if "chrome" in hint.lower() else 0,
    )
    monkeypatch.setattr(
        "fifi.tools.fifi_harness.send_desktop_hotkey",
        lambda keys: typed.append((f"HK:{keys}", False)) or f"Sent {keys}",
    )
    monkeypatch.setattr(
        "fifi.tools.fifi_harness.send_unicode_text",
        lambda txt, press_enter=False: typed.append((txt, press_enter)) or True,
    )
    monkeypatch.setattr(
        "fifi.tools.fifi_harness.send_hotkey",
        lambda *vks: sent_vks.append(vks) or True,
    )
    monkeypatch.setattr("fifi.tools.fifi_harness.time.sleep", lambda _s: None)
    monkeypatch.setattr(
        "fifi.tools.fifi_harness.click_desktop_control",
        lambda target, app_hint="": f"Could not find control {target!r}.",
    )

    class _FakeMeter:
        def __init__(self) -> None:
            self.checks = 0

        def peak_level(self) -> float:
            self.checks += 1
            return 0.25

    harness = FifiHarness(
        safety=SafetyConfig(allow_delete=False, confirm_destructive=True),
        memory=UserMemoryStore(path=tmp_path / "mem.json"),
        audio_meter=_FakeMeter(),  # type: ignore[arg-type]
        capture_fn=lambda: cap,
        fg_fn=lambda: (101, "YouTube - Google Chrome", "chrome.exe", (0, 0, 1920, 1080)),
        windows_fn=lambda _o, _l: [
            "YouTube - Google Chrome",
            "Calculator",
            "Untitled - Notepad",
        ],
        click_fn=lambda x, y, btn, cnt: clicks.append((x, y, btn, cnt)) or True,
        drag_fn=lambda x1, y1, x2, y2: drags.append((x1, y1, x2, y2)) or True,
        scroll_fn=lambda x, y, dr, amt: scrolls.append((x, y, dr, amt)) or True,
    )

    desc = harness.describe_viewport_and_apps()
    assert "VIEWPORT RIGHT NOW: YouTube - Google Chrome" in desc
    assert "OPEN WINDOWS IN BACKGROUND: Calculator, Untitled - Notepad" in desc

    # Visual click maps normalized coordinates and returns fresh screenshot verification.
    c_out = harness.execute_tool(
        "click_screen", {"x": 844, "y": 778, "label": "Shape of You"}
    )
    assert clicks == [(1620, 839, "left", 1)]
    assert c_out.screenshot_jpeg == fake_jpg
    assert "Clicked Shape of You" in c_out.text

    # Destructive UI clicks require explicit confirmation unless confirmed=True.
    blocked = harness.execute_tool(
        "click_screen", {"x": 500, "y": 500, "label": "Confirm Purchase"}
    )
    assert "Paused before clicking" in blocked.text
    assert len(clicks) == 1

    # Scroll & Type with Enter submission work deterministically.
    s_out = harness.execute_tool("scroll_screen", {"direction": "down", "amount": 4})
    assert scrolls[-1] == (960, 540, "down", 4)
    assert "Scrolled down" in s_out.text

    t_out = harness.execute_tool("type_text", {"text": "Dua Lipa Go Easy"})
    assert typed == [("Dua Lipa Go Easy", True)]
    assert "Typed 'Dua Lipa Go Easy'" in t_out.text

    # Media pause uses VK_MEDIA_PLAY_PAUSE and YouTube 'k' fallback when audio stays loud.
    m_out = harness.execute_tool("media_control", {"action": "pause"})
    assert "Paused media playback" in m_out.text
    assert (0xB3,) in sent_vks
    assert (0x4B,) in sent_vks

    # Memory save works cleanly through unified memory_or_notes tool.
    mem_out = harness.execute_tool(
        "memory_or_notes",
        {"action": "remember", "key": "fact", "value": "Prefers Chrome"},
    )
    assert "remember" in mem_out.text.lower()
    assert "Prefers Chrome" in mem_out.text

    # CAPTCHA detector stops automation immediately.
    assert harness.detect_captcha("https://www.google.com/sorry/index") is not None

    # Drag screen maps start/end coordinates cleanly and supports multi-stroke Paint paths.
    d_out = harness.execute_tool(
        "drag_screen",
        {"start_x": 250, "start_y": 300, "end_x": 500, "end_y": 600, "label": "Paint oval"},
    )
    assert drags == [(480, 324, 960, 647)]
    assert "Dragged Paint oval" in d_out.text

    drags.clear()
    multi_drag = harness.execute_tool(
        "drag_screen",
        {
            "start_x": 0,
            "start_y": 0,
            "end_x": 0,
            "end_y": 0,
            "path": "100,200->300,200->300,400; 500,500->600,600",
            "label": "Stick figure",
        },
    )
    assert len(drags) == 3
    assert "3 stroke(s)" in multi_drag.text

    # Reusing existing open Chrome window does not spawn a duplicate browser.
    open_ch = harness.execute_tool("window_control", {"action": "open", "app_name": "chrome"})
    assert "Focused your open Chrome window" in open_ch.text

    # Browser navigation focuses existing Chrome and sends Ctrl+L + URL with Enter.
    nav_out = harness.execute_tool(
        "browser_action", {"action": "search_youtube", "value": "Gehra Hua"}
    )
    assert "Opened www.youtube.com in Chrome" in nav_out.text
    assert any(txt == "HK:ctrl+l" for txt, _ in typed)
    assert any(
        "youtube.com/results?search_query=Gehra+Hua" in txt and enter
        for txt, enter in typed
    )

    # Taskbar app typing and address-bar URL typing redirect to reliable tools safely.
    opened_apps: list[str] = []
    monkeypatch.setattr(
        "fifi.tools.fifi_harness.open_desktop_app",
        lambda name: opened_apps.append(name) or f"Opened {name}.",
    )
    tb_out = harness.execute_tool(
        "type_text", {"text": "mspaint", "x": 479, "y": 963, "press_enter": True}
    )
    assert opened_apps == ["mspaint"]
    assert "Opened mspaint" in tb_out.text

    url_out = harness.execute_tool(
        "type_text", {"text": "youtube.com", "x": 294, "y": 52, "press_enter": True}
    )
    assert "Opened youtube.com in Chrome" in url_out.text

    # Browser targets without a DOM match are vision-refined before the click.
    refined_calls: list[tuple[str, tuple[int, int]]] = []
    after_jpg = b"\xff\xd8\xff\xe0CHANGED_JPG"
    cap_seq = iter(
        [
            cap,  # pre
            ViewportCapture(
                jpeg_bytes=after_jpg, origin_x=0, origin_y=0, width=1920, height=1080
            ),
        ]
    )
    ref_clicks: list[tuple[int, int]] = []
    healed_harness = FifiHarness(
        capture_fn=lambda: next(cap_seq, cap),
        fg_fn=lambda: (101, "Inbox - Gmail", "chrome.exe", (0, 0, 1920, 1080)),
        windows_fn=lambda _o, _l: ["Inbox - Gmail"],
        click_fn=lambda px, py, _b, _c: ref_clicks.append((px, py)) or True,
        vision_refine_fn=lambda _j, lbl, hint: (
            refined_calls.append((lbl, hint)) or (98, 213)
        ),
        tab_switch_fn=lambda val: f"Switched Chrome tab to 'Inbox - {val}'",
        uia_target_fn=lambda _h, _l, _b: None,
        focus_label_fn=lambda: "",
    )
    heal_res = healed_harness.execute_tool(
        "click_screen", {"x": 156, "y": 171, "label": "Compose button"}
    )
    assert refined_calls == [("Compose button", (156, 171))]
    assert ref_clicks == [
        normalize_to_screen_px(98, 213, bounds=(0, 0, 1920, 1080))
    ]
    assert "Clicked Compose button." in heal_res.text

    tab_res = healed_harness.execute_tool(
        "browser_action", {"action": "switch_tab", "value": "Gmail"}
    )
    assert "Switched Chrome tab to 'Inbox - Gmail'" in tab_res.text

    still_same = healed_harness.execute_tool(
        "click_screen", {"x": 100, "y": 100, "label": "Blank spot"}
    )
    assert "[WARN: Screen pixels look unchanged" in still_same.text


def test_gemini_live_agent_protocol_audio_tools_barge_in_and_app_boot(
    tmp_path: Path, monkeypatch: Any
) -> None:
    bus = EventBus()
    transcripts: list[TranscriptEvent] = []
    actions: list[ActionEvent] = []
    replies: list[ResponseEvent] = []
    bus.subscribe(TranscriptEvent, transcripts.append)
    bus.subscribe(ActionEvent, actions.append)
    bus.subscribe(ResponseEvent, replies.append)

    pushed_audio: list[NDArray[np.float32]] = []
    stop_events: list[threading.Event] = []

    class _FakePlayer:
        def __init__(self, sample_rate: int, stop_event: threading.Event) -> None:
            self.sample_rate = sample_rate
            self.stop_event = stop_event
            stop_events.append(stop_event)

        @property
        def has_queued_audio(self) -> bool:
            return bool(pushed_audio) and not self.stop_event.is_set()

        def start(self) -> None:
            return

        def push(self, pcm_mono: NDArray[np.float32]) -> None:
            pushed_audio.append(pcm_mono)

        def finish_and_close(self) -> None:
            return

    fake_jpg = b"\xff\xd8\xff\xe0POST_CLICK"
    cap = ViewportCapture(jpeg_bytes=fake_jpg, origin_x=0, origin_y=0, width=1280, height=720)
    clicks: list[tuple[int, int]] = []
    harness = FifiHarness(
        capture_fn=lambda: cap,
        fg_fn=lambda: (1, "YouTube - Google Chrome", "chrome.exe", (0, 0, 1280, 720)),
        windows_fn=lambda _o, _l: ["YouTube - Google Chrome"],
        click_fn=lambda px, py, _btn, _cnt: clicks.append((px, py)) or True,
    )

    live_cfg = GeminiLiveConfig(api_key="test-key", model="gemini-4-live", voice_name="Aoede")
    agent = GeminiLiveAgent(
        live_config=live_cfg,
        audio_config=AudioConfig(),
        harness=harness,
        bus=bus,
        log=SessionLogger(path=tmp_path / "live.log"),
        recorder=SessionRecorder(enabled=False),
        playback_factory=_FakePlayer,  # type: ignore[arg-type]
    )

    # Tool schema converts cleanly to Gemini schema and setup includes instructions.
    schemas = [to_gemini_tool_schema(t) for t in fifi_tool_definitions()]
    assert any(s["name"] == "click_screen" and s["parameters"]["type"] == "OBJECT" for s in schemas)
    setup = agent.build_setup_payload("gemini-4-live")["setup"]
    assert setup["model"] == "models/gemini-4-live"
    vad_cfg = setup["realtimeInputConfig"]["automaticActivityDetection"]
    assert vad_cfg["endOfSpeechSensitivity"] == "END_SENSITIVITY_LOW"
    assert vad_cfg["silenceDurationMs"] == 750
    voice_cfg = setup["generationConfig"]["speechConfig"]["voiceConfig"]["prebuiltVoiceConfig"]
    assert "Aoede" in voice_cfg["voiceName"]
    assert "OBSERVE FIRST BEFORE ACTING" in build_fifi_system_prompt()
    assert "Do not execute action tools below 80/100" in build_fifi_system_prompt()
    click_schema = next(s for s in schemas if s["name"] == "click_screen")
    assert {
        "intent_confidence",
        "understood_intent",
        "clarification_question",
    }.issubset(click_schema["parameters"]["required"])

    async def _inline_to_thread(fn: Any, *args: Any, **kwargs: Any) -> Any:
        return fn(*args, **kwargs)

    monkeypatch.setattr("fifi.live.gemini_live.asyncio.to_thread", _inline_to_thread)
    monkeypatch.setattr("fifi.tools.fifi_harness.time.sleep", lambda _s: None)

    class _FakeSendQueue:
        def __init__(self) -> None:
            self.items: list[str] = []

        async def put(self, item: str) -> None:
            self.items.append(item)

    async def _drive() -> list[dict[str, Any]]:
        send_q = _FakeSendQueue()
        await agent.handle_server_packet(
            {"sessionResumptionUpdate": {"newHandle": "resume-xyz"}},
            send_q,  # type: ignore[arg-type]
        )
        await agent.handle_server_packet(
            {"serverContent": {"inputTranscription": {"text": "Play Shape of You"}}},
            send_q,  # type: ignore[arg-type]
        )
        await agent.handle_server_packet(
            {
                "toolCall": {
                    "functionCalls": [
                        {
                            "id": "c1",
                            "name": "click_screen",
                            "args": {
                                "x": 500,
                                "y": 500,
                                "label": "Shape of You",
                                "intent_confidence": 96,
                                "understood_intent": "Play Shape of You.",
                                "clarification_question": "",
                            },
                        }
                    ]
                }
            },
            send_q,  # type: ignore[arg-type]
        )
        pcm_24k = (np.ones(240, dtype=np.int16) * 2000).tobytes()
        await agent.handle_server_packet(
            {
                "serverContent": {
                    "modelTurn": {
                        "parts": [
                            {
                                "inlineData": {
                                    "mimeType": "audio/pcm;rate=24000",
                                    "data": base64.b64encode(pcm_24k).decode("ascii"),
                                }
                            }
                        ]
                    },
                    "outputTranscription": {"text": "Playing Shape of You now."},
                }
            },
            send_q,  # type: ignore[arg-type]
        )
        await agent.handle_server_packet(
            {"serverContent": {"turnComplete": True}},
            send_q,  # type: ignore[arg-type]
        )
        await agent.handle_server_packet(
            {"serverContent": {"interrupted": True}},
            send_q,  # type: ignore[arg-type]
        )

        return [json.loads(item) for item in send_q.items]

    coro = _drive()
    try:
        coro.send(None)
    except StopIteration as stop:
        sent_packets = stop.value
    else:
        raise AssertionError("Expected synchronous test coroutine completion")
    assert agent._resumption_handle == "resume-xyz"
    assert clicks == [(640, 360)]
    assert any(
        "realtimeInput" in pkt
        and "video" in pkt["realtimeInput"]
        and pkt["realtimeInput"]["video"]["mimeType"] == "image/jpeg"
        for pkt in sent_packets
    )
    assert all(
        "mediaChunks" not in pkt.get("realtimeInput", {})
        for pkt in sent_packets
    )
    # Modern realtimeInput.audio payload uses explicit `audio` key (not mediaChunks).
    audio_pkt = json.loads(encode_realtime_audio(b"\x01\x00" * 160, 16000))
    assert audio_pkt["realtimeInput"]["audio"]["mimeType"] == "audio/pcm;rate=16000"
    assert any(
        "toolResponse" in pkt
        and pkt["toolResponse"]["functionResponses"][0]["name"] == "click_screen"
        for pkt in sent_packets
    )
    assert any(t.is_final and t.text == "Play Shape of You" for t in transcripts)
    assert any(a.kind == "click_screen" for a in actions)
    assert replies[-1].reply == "Playing Shape of You now."
    # 24 kHz PCM upsampled 2x to 48 kHz and interrupted stops playback event cleanly.
    assert pushed_audio and pushed_audio[0].size == 480
    assert stop_events[-1].is_set() is True

    # Multiple output chunks advance audio_tail_at cleanly without compounding 0.15s per chunk.
    pcm_test = (np.ones(240, dtype=np.int16) * 2000).tobytes()
    for _ in range(10):
        agent._enqueue_audio_output(pcm_test)
    assert 0.14 <= (agent._speaking_until - agent._audio_tail_at) <= 0.16
    agent._interrupt_playback()

    # App boots lean Fifi Live mode cleanly when live.api_key is populated.
    cfg = FifiConfig(
        memory_path=tmp_path / "app_mem.json",
        live=GeminiLiveConfig(enabled=True, api_key="test-key"),
    )
    app = FifiDesktopApp(cfg)
    try:
        assert isinstance(app._live_agent, GeminiLiveAgent)
        assert app._screen is not None
        assert app._orchestrator is not None
        assert app._gesture_pipeline.enabled is False
    finally:
        if app._fifi_harness is not None:
            app._fifi_harness.close()
        if app._mcp_bridge is not None:
            app._mcp_bridge.close()


def test_live_action_confidence_gate_blocks_until_new_user_message(
    tmp_path: Path,
) -> None:
    harness = FifiHarness()
    calls: list[str] = []
    harness.execute_tool = lambda name, _args=None: calls.append(name)  # type: ignore[method-assign, assignment]
    agent = GeminiLiveAgent(
        live_config=GeminiLiveConfig(
            api_key="test-key", model="gemini-4-live", voice_name="Aoede"
        ),
        audio_config=AudioConfig(),
        harness=harness,
        bus=EventBus(),
        log=SessionLogger(path=tmp_path / "intent-gate.log"),
        recorder=SessionRecorder(enabled=False),
    )
    agent._last_prompt = "chat"

    class _SendQueue:
        def __init__(self) -> None:
            self.items: list[str] = []

        async def put(self, item: str) -> None:
            self.items.append(item)

    low_confidence_call = {
        "id": "low",
        "name": "click_screen",
        "args": {
            "x": 100,
            "y": 200,
            "label": "Chat",
            "intent_confidence": 42,
            "understood_intent": "Open a chat",
            "clarification_question": "Do you mean Gmail Chat or another chat app?",
        },
    }
    queue = _SendQueue()
    asyncio.run(agent._execute_live_tools([low_confidence_call], queue))  # type: ignore[arg-type]

    first_response = json.loads(queue.items[-1])["toolResponse"]["functionResponses"][0]
    assert first_response["response"]["error"] == "clarification_needed"
    assert "Do you mean Gmail Chat or another chat app?" in first_response["response"]["result"]
    assert calls == []
    assert agent._clarification_pending

    same_turn_queue = _SendQueue()
    high_confidence_call = {
        **low_confidence_call,
        "id": "retry",
        "args": {
            **low_confidence_call["args"],
            "intent_confidence": 99,
            "understood_intent": "Open Gmail Chat.",
        },
    }
    asyncio.run(
        agent._execute_live_tools([high_confidence_call], same_turn_queue)  # type: ignore[arg-type]
    )
    second_response = json.loads(same_turn_queue.items[-1])["toolResponse"][
        "functionResponses"
    ][0]
    assert second_response["response"]["error"] == "clarification_pending"
    assert calls == []

    agent._clarification_pending = False
    missing_confidence_call = {
        "id": "missing-confidence",
        "name": "click_screen",
        "args": {"x": 100, "y": 200, "label": "Chat"},
    }
    missing_queue = _SendQueue()
    asyncio.run(
        agent._execute_live_tools([missing_confidence_call], missing_queue)  # type: ignore[arg-type]
    )
    missing_response = json.loads(missing_queue.items[-1])["toolResponse"][
        "functionResponses"
    ][0]
    assert missing_response["response"]["error"] == "clarification_needed"
    assert calls == []

    agent._user_tx_parts.append("Gmail Chat")
    agent._flush_user_transcript()
    assert not agent._clarification_pending
    assert agent._last_prompt == "Gmail Chat"


def test_type_text_grounding_scroll_guard_and_safe_close(monkeypatch: Any) -> None:
    monkeypatch.setattr("fifi.tools.fifi_harness.time.sleep", lambda _s: None)
    monkeypatch.setattr("fifi.tools.apps.time.sleep", lambda _s: None)

    typed: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        "fifi.tools.fifi_harness.send_unicode_text",
        lambda text, press_enter=True: typed.append((text, press_enter)) or True,
    )
    monkeypatch.setattr(
        "fifi.tools.fifi_harness.send_desktop_hotkey",
        lambda keys: typed.append((f"HK:{keys}", False)) or f"Pressed {keys}.",
    )
    monkeypatch.setattr(
        "fifi.tools.fifi_harness.send_hotkey",
        lambda vk: typed.append((f"VK:{hex(vk)}", False)) or True,
    )

    frame_old = b"\xff\xd8\xff\xe0BEFORE_TO"
    frame_shifted = b"\xff\xd8\xff\xe0AFTER_TO_ROW_EXPANDED"
    frame_typed = b"\xff\xd8\xff\xe0SUBJECT_FILLED"
    cap_old = ViewportCapture(
        jpeg_bytes=frame_old, origin_x=0, origin_y=0, width=1920, height=1080
    )
    cap_shifted = ViewportCapture(
        jpeg_bytes=frame_shifted, origin_x=0, origin_y=0, width=1920, height=1080
    )
    cap_typed = ViewportCapture(
        jpeg_bytes=frame_typed, origin_x=0, origin_y=0, width=1920, height=1080
    )

    cap_iter = iter([cap_shifted, cap_typed, cap_typed, cap_typed])
    clicks: list[tuple[int, int]] = []
    scrolls: list[tuple[str, int]] = []
    refine_calls: list[tuple[str, tuple[int, int]]] = []
    harness = FifiHarness(
        capture_fn=lambda: next(cap_iter, cap_typed),
        fg_fn=lambda: (22, "Inbox - Gmail", "chrome.exe", (0, 0, 1920, 1080)),
        windows_fn=lambda _o, _l: ["Inbox - Gmail"],
        click_fn=lambda px, py, _b, _c: clicks.append((px, py)) or True,
        scroll_fn=lambda _px, _py, dr, amt: scrolls.append((dr, amt)) or True,
        vision_refine_fn=lambda _jpg, lbl, hint: (
            refine_calls.append((lbl, hint)) or (427, 472)
        ),
        uia_target_fn=lambda _h, _l, _b: None,
        focus_label_fn=lambda: "",
    )

    # Shifted Gmail Subject gets Flash-grounded instead of clicking stale y=450 inside To:.
    harness.record_live_vision_frame(cap_old.jpeg_bytes)
    t_out = harness.execute_tool(
        "type_text",
        {
            "text": "Complaints regarding earbuds",
            "label": "Subject",
            "x": 534,
            "y": 450,
            "press_enter": False,
        },
    )
    assert refine_calls == [("Subject input field", (534, 450))]
    assert clicks[-1] == (819, 509)
    assert "(427, 472)" in t_out.text
    expected_chk = (
        "[CHECK SCREENSHOT: Confirm 'Complaints regarding earbuds' landed inside 'Subject'"
    )
    assert expected_chk in t_out.text

    # Unchanged pixels after type_text warns loudly, and clear_first=True with empty text erases.
    unchanged_out = harness.execute_tool(
        "type_text", {"text": "oops", "x": 100, "y": 100}
    )
    assert "[WARN: Screen pixels look unchanged after typing" in unchanged_out.text

    typed.clear()
    erase_out = harness.execute_tool(
        "type_text", {"text": "", "clear_first": True, "x": 500, "y": 400}
    )
    assert ("HK:ctrl+a", False) in typed
    assert ("VK:0x8", False) in typed
    assert "Cleared field" in erase_out.text

    # Scroll anti-loop guard stops runaway repeated scroll_screen calls on one command.
    harness.set_turn_context(1, "Scroll down.")
    s1 = harness.execute_tool("scroll_screen", {"direction": "down"})
    s2 = harness.execute_tool("scroll_screen", {"direction": "down"})
    assert "Scrolled down cleanly once" in s1.text
    assert "[STOP: Already scrolled down" in s2.text
    assert len(scrolls) == 1

    harness.set_turn_context(2, "Keep scrolling down until the next row")
    assert "Scrolled down cleanly once" in harness.execute_tool(
        "scroll_screen", {"direction": "down"}
    ).text
    assert "Scrolled down cleanly once" in harness.execute_tool(
        "scroll_screen", {"direction": "down"}
    ).text
    assert "[STOP: Already scrolled down" in harness.execute_tool(
        "scroll_screen", {"direction": "down"}
    ).text
    assert len(scrolls) == 3

    # Closing an app with an active save dialog does NOT force-kill unless force=True.
    from fifi.tools.apps import close_desktop_app

    kill_cmds: list[list[str]] = []
    monkeypatch.setattr("fifi.tools.apps.sys.platform", "win32")
    monkeypatch.setattr("fifi.tools.apps._is_exe_running", lambda _e, _cf: True)
    monkeypatch.setattr(
        "fifi.tools.apps.subprocess.run",
        lambda cmd, **_kw: kill_cmds.append(list(cmd)) or None,
    )
    monkeypatch.setattr(
        "fifi.tools.desktop_harness.focus_window_reliable", lambda _name: 1234
    )
    safe_close = close_desktop_app("mspaint")
    assert "save unsaved changes" in safe_close
    assert ["/F" in c for c in kill_cmds] == [False]

    kill_cmds.clear()
    forced_close = close_desktop_app("mspaint", force=True)
    assert any("/F" in c for c in kill_cmds)
    assert "save unsaved changes" in forced_close or "Closed" in forced_close

    # Zero-quota UIA grounding bypasses HTTP Flash, and focus-mismatch aborts wrong typing.
    typed.clear()
    uia_clicks: list[tuple[int, int]] = []
    flash_called: list[str] = []
    uia_harness = FifiHarness(
        capture_fn=lambda: cap_typed,
        fg_fn=lambda: (22, "Inbox - Gmail", "chrome.exe", (0, 0, 1920, 1080)),
        windows_fn=lambda _o, _l: ["Inbox - Gmail"],
        click_fn=lambda px, py, _b, _c: uia_clicks.append((px, py)) or True,
        vision_refine_fn=lambda _j, lbl, _h: flash_called.append(lbl) or (1, 1),
        uia_target_fn=lambda _h, _l, _b: (425, 472),
        focus_label_fn=lambda: "Subject box",
    )
    uia_res = uia_harness.execute_tool(
        "type_text",
        {"text": "Subject ok", "label": "Subject", "x": 534, "y": 450, "press_enter": False},
    )
    assert flash_called == []
    assert "(UIA grounded (425, 472))" in uia_res.text
    assert typed == [("Subject ok", False)]

    typed.clear()
    conflict_harness = FifiHarness(
        capture_fn=lambda: cap_typed,
        fg_fn=lambda: (22, "Inbox - Gmail", "chrome.exe", (0, 0, 1920, 1080)),
        windows_fn=lambda _o, _l: ["Inbox - Gmail"],
        click_fn=lambda px, py, _b, _c: uia_clicks.append((px, py)) or True,
        uia_target_fn=lambda _h, _l, _b: None,
        focus_label_fn=lambda: "To recipients",
    )
    refused = conflict_harness.execute_tool(
        "type_text",
        {"text": "Complaints", "label": "Subject", "x": 534, "y": 450},
    )
    assert "[WARN: Refused to type 'Complaints'" in refused.text
    assert typed == []


def test_cua_grounding_skills_region_diff_tab_reuse_and_smooth_audio(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setattr("fifi.tools.fifi_harness.time.sleep", lambda _s: None)
    monkeypatch.setattr(
        "fifi.tools.fifi_harness.focus_window_reliable",
        lambda hint: 22 if "chrome" in hint.lower() else 0,
    )
    monkeypatch.setattr(
        "fifi.tools.cua_bridge._pid_from_hwnd",
        lambda hwnd: 4242 if hwnd else None,
    )

    # 1) CuaDriverBridge filters out Chrome top toolbar/non-editable items cleanly.
    cua = CuaDriverBridge(enabled=True, binary_path=tmp_path / "dummy.exe")
    monkeypatch.setattr(cua, "call_tool", lambda name, args, **_kw: (
        {
            "elements": [
                {
                    "element_token": "snap:1",
                    "role": "button",
                    "label": "To",
                    "enabled": True,
                    "in_web_content": False,
                    "frame": {"x": 1580, "y": 72, "w": 24, "h": 24},
                },
                {
                    "element_token": "snap:2",
                    "role": "textbox",
                    "label": "To recipients",
                    "enabled": True,
                    "in_web_content": True,
                    "frame": {"x": 1360, "y": 418, "w": 360, "h": 28},
                },
                {
                    "element_token": "snap:3",
                    "role": "textfield",
                    "label": "Subject",
                    "enabled": True,
                    "in_web_content": True,
                    "frame": {"x": 1360, "y": 468, "w": 360, "h": 28},
                },
                {
                    "element_token": "snap:4",
                    "role": "searchfield",
                    "label": "Search",
                    "enabled": True,
                    "in_web_content": True,
                    "frame": {"x": 760, "y": 130, "w": 420, "h": 34},
                },
                {
                    "element_token": "snap:5",
                    "role": "text",
                    "label": "Chat",
                    "enabled": True,
                    "in_web_content": True,
                    "frame": {"x": 950, "y": 575, "w": 40, "h": 20},
                },
                {
                    "element_token": "snap:7",
                    "role": "document",
                    "label": "Chat content",
                    "actions": ["invoke"],
                    "enabled": True,
                    "in_web_content": True,
                    "frame": {"x": 405, "y": 189, "w": 1445, "h": 870},
                },
                {
                    "element_token": "snap:6",
                    "role": "hyperlink",
                    "label": "Chat, 0 unread messages",
                    "actions": ["invoke"],
                    "enabled": True,
                    "in_web_content": True,
                    "frame": {"x": 15, "y": 291, "w": 55, "h": 38},
                },
            ],
            "tree_markdown": "[2] textbox 'To recipients'\n[3] textfield 'Subject'",
        }
        if name == "get_window_state"
        else None
    ))
    to_hit = cua.find_element(22, "To", (0, 0, 1920, 1080), editable_only=True)
    assert to_hit is not None
    assert to_hit[0] == "snap:2"
    assert to_hit[1][1] > 350
    chat_hit = cua.find_element(
        22,
        "Chat",
        (0, 0, 1920, 1080),
        actionable_only=True,
        hint_xy=(500, 500),
    )
    assert chat_hit is not None
    assert chat_hit[0] == "snap:6"
    assert chat_hit[1][0] < 50
    assert chat_hit[1][1] < 350
    active_chat = cua.has_main_web_document(
        22, "Chat content", (0, 0, 1920, 1080)
    )
    assert active_chat is True
    hidden_doc_cua = CuaDriverBridge(enabled=True, binary_path=tmp_path / "hidden.exe")
    monkeypatch.setattr(
        hidden_doc_cua,
        "call_tool",
        lambda *_args, **_kwargs: {
            "elements": [
                {
                    "role": "document",
                    "label": "Chat content",
                    "in_web_content": True,
                    "frame": {"x": 85, "y": 189, "w": 320, "h": 890},
                }
            ]
        },
    )
    assert (
        hidden_doc_cua.has_main_web_document(22, "Chat content", (0, 0, 1920, 1080))
        is False
    )

    # 2) Region pixel diff catches small gray typing inside Gmail Subject cleanly.
    img_pre = Image.new("RGB", (960, 540), (255, 255, 255))
    img_post = img_pre.copy()
    draw = ImageDraw.Draw(img_post)
    draw.rectangle((700, 234, 845, 252), fill=(90, 90, 90))
    buf_pre = io.BytesIO()
    buf_post = io.BytesIO()
    img_pre.save(buf_pre, format="JPEG", quality=85)
    img_post.save(buf_post, format="JPEG", quality=85)
    pre_jpg = buf_pre.getvalue()
    post_jpg = buf_post.getvalue()
    assert jpegs_region_diff(pre_jpg, post_jpg, 802, 446) > 0.35

    # 3) FifiHarness wires CUA + SkillKnowledgeStore + ImprovementStore + smart tab reuse.
    typed_seq: list[tuple[str, bool]] = []
    clicks_seq: list[tuple[int, int]] = []
    monkeypatch.setattr(
        "fifi.tools.fifi_harness.send_desktop_hotkey",
        lambda k: typed_seq.append((f"HK:{k}", False)) or f"Pressed {k}",
    )
    monkeypatch.setattr(
        "fifi.tools.fifi_harness.send_hotkey",
        lambda vk: typed_seq.append((f"VK:{hex(vk)}", False)) or True,
    )
    monkeypatch.setattr(
        "fifi.tools.fifi_harness.send_unicode_text",
        lambda t, press_enter=True: typed_seq.append((t, press_enter)) or True,
    )
    cap_pre = ViewportCapture(jpeg_bytes=pre_jpg, origin_x=0, origin_y=0, width=1920, height=1080)
    cap_post = ViewportCapture(jpeg_bytes=post_jpg, origin_x=0, origin_y=0, width=1920, height=1080)
    caps = iter([cap_pre, cap_post])

    skills = SkillKnowledgeStore(user_dir=tmp_path / "user_skills")
    imps = ImprovementStore(path=tmp_path / "imp.jsonl")
    tabs_requested: list[str] = []
    harness = FifiHarness(
        skills=skills,
        improvements=imps,
        cua_bridge=cua,
        capture_fn=lambda: next(caps, cap_post),
        fg_fn=lambda: (22, "New Tab - Google Chrome", "chrome.exe", (0, 0, 1920, 1080)),
        windows_fn=lambda _o, _l: ["New Tab - Google Chrome"],
        click_fn=lambda px, py, _b, _c: clicks_seq.append((px, py)) or True,
        tab_switch_fn=lambda q: tabs_requested.append(q) or f"Switched Chrome tab to 'Inbox - {q}'",
        focus_label_fn=lambda: "",
    )
    tab_out = harness.execute_tool("browser_action", {"action": "open_url", "value": "gmail"})
    assert tabs_requested == ["gmail"]
    assert "Switched Chrome tab to 'Inbox - gmail'" in tab_out.text
    assert "email-gmail" in tab_out.text

    # On-page YouTube Search types cleanly inside CUA-located Search field when on YouTube.
    yt_caps = iter([cap_pre, cap_post])
    yt_harness = FifiHarness(
        skills=skills,
        improvements=imps,
        cua_bridge=cua,
        capture_fn=lambda: next(yt_caps, cap_post),
        fg_fn=lambda: (22, "YouTube - Google Chrome", "chrome.exe", (0, 0, 1920, 1080)),
        windows_fn=lambda _o, _l: ["YouTube - Google Chrome"],
        click_fn=lambda px, py, _b, _c: clicks_seq.append((px, py)) or True,
        focus_label_fn=lambda: "",
    )
    yt_out = yt_harness.execute_tool(
        "browser_action", {"action": "search_youtube", "value": "lofi chill"}
    )
    assert "Searched YouTube on-page via CUA" in yt_out.text
    assert ("lofi chill", True) in typed_seq

    # Real Chrome HWND whose title/URL fail to advance falls back cleanly to direct search URL.
    if sys.platform == "win32":
        monkeypatch.setattr("fifi.tools.fifi_harness._chrome_has_search_url", lambda _h, _q: False)
        monkeypatch.setattr(ctypes.windll.user32, "IsWindow", lambda hwnd: int(hwnd) == 22)
        yt_caps_fb = iter([cap_pre, cap_post, cap_post])
        yt_fb = FifiHarness(
            skills=skills,
            improvements=imps,
            cua_bridge=cua,
            capture_fn=lambda: next(yt_caps_fb, cap_post),
            fg_fn=lambda: (22, "YouTube - Google Chrome", "chrome.exe", (0, 0, 1920, 1080)),
            windows_fn=lambda _o, _l: ["YouTube - Google Chrome"],
            click_fn=lambda px, py, _b, _c: clicks_seq.append((px, py)) or True,
            focus_label_fn=lambda: "",
        )
        yt_fb_out = yt_fb.execute_tool(
            "browser_action", {"action": "search_youtube", "value": "Dua Lipa"}
        )
        assert "Opened www.youtube.com in Chrome" in yt_fb_out.text
        assert any(
            "results?search_query=Dua+Lipa" in txt and enter for txt, enter in typed_seq
        )

    # Inspect screen with query returns CUA UI TREE, and small text edit suppresses false [WARN].
    caps_subj = iter([cap_pre, cap_pre, cap_post])
    gmail_harness = FifiHarness(
        skills=skills,
        improvements=imps,
        cua_bridge=cua,
        capture_fn=lambda: next(caps_subj, cap_post),
        fg_fn=lambda: (22, "Inbox - Gmail", "chrome.exe", (0, 0, 1920, 1080)),
        windows_fn=lambda _o, _l: ["Inbox - Gmail"],
        click_fn=lambda px, py, _b, _c: clicks_seq.append((px, py)) or True,
        focus_label_fn=lambda: "",
    )
    insp = gmail_harness.execute_tool("inspect_screen", {"query": "Subject"})
    assert "CUA UI TREE" in insp.text
    subj_out = gmail_harness.execute_tool(
        "type_text",
        {
            "text": "complaints regarding earbuds",
            "label": "Subject",
            "x": 500,
            "y": 450,
            "press_enter": False,
        },
    )
    assert "(CUA grounded" in subj_out.text
    assert "[WARN: Screen pixels look unchanged" not in subj_out.text

    # Unchanged local pixels DO trigger [WARN and log a failure entry in ImprovementStore.
    miss_out = gmail_harness.execute_tool(
        "type_text", {"text": "miss", "x": 100, "y": 100, "press_enter": False}
    )
    assert "[WARN: Screen pixels look unchanged" in miss_out.text
    assert any(e.kind == "failure" for e in imps.list_entries())

    # Skill saving & feedback logging persist cleanly through memory_or_notes.
    saved = gmail_harness.execute_tool(
        "memory_or_notes",
        {
            "action": "skill_save",
            "key": "gmail-signature",
            "value": "In Gmail compose, always sign off warmly.",
        },
    )
    assert "Saved reusable workflow skill" in saved.text
    assert any(s.name == "gmail-signature" for s in skills.list_skills())
    fb = gmail_harness.execute_tool(
        "memory_or_notes",
        {"action": "feedback", "key": "voice", "value": "Don't duplicate Chrome tabs"},
    )
    assert "Logged your feedback" in fb.text
    assert any(e.kind == "user_correction" for e in imps.list_entries())

    # 4) System prompt adapts Skills cleanly & StreamingCubicUpsampler eliminates chunk-seam clicks.
    prompt = build_fifi_system_prompt(skills=skills)
    assert "click_screen" in prompt
    assert "browser_skip_ad" not in prompt

    t = np.arange(480, dtype=np.float32)
    sine = 0.6 * np.sin(2.0 * np.pi * 440.0 * t / 24000.0).astype(np.float32)
    up = StreamingCubicUpsampler()
    out_a = up.process(sine[:240])
    out_b = up.process(sine[240:])
    assert out_a.size == 480 and out_b.size == 480
    assert abs(float(out_b[0] - out_a[-1])) < 0.08

