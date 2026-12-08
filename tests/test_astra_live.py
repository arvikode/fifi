"""Unit tests for lean Astra Gemini Live voice/vision runtime and desktop action harness."""

from __future__ import annotations

import base64
import json
import threading
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

from fifi.config import AudioConfig, FifiConfig, GeminiLiveConfig, SafetyConfig
from fifi.core.app import FifiDesktopApp
from fifi.core.memory import UserMemoryStore
from fifi.core.recorder import SessionRecorder
from fifi.core.session_log import SessionLogger
from fifi.events import ActionEvent, EventBus, ResponseEvent, TranscriptEvent
from fifi.live.gemini_live import (
    GeminiLiveAgent,
    build_astra_system_prompt,
    encode_realtime_audio,
    to_gemini_tool_schema,
)
from fifi.tools.astra_harness import (
    AstraHarness,
    ViewportCapture,
    astra_tool_definitions,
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


def test_astra_harness_viewport_separation_coords_safety_and_media(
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
        "fifi.tools.astra_harness.focus_window_reliable",
        lambda hint: 101 if "chrome" in hint.lower() else 0,
    )
    monkeypatch.setattr(
        "fifi.tools.astra_harness.send_desktop_hotkey",
        lambda keys: typed.append((f"HK:{keys}", False)) or f"Sent {keys}",
    )
    monkeypatch.setattr(
        "fifi.tools.astra_harness.send_unicode_text",
        lambda txt, press_enter=False: typed.append((txt, press_enter)) or True,
    )
    monkeypatch.setattr(
        "fifi.tools.astra_harness.send_hotkey",
        lambda *vks: sent_vks.append(vks) or True,
    )
    monkeypatch.setattr("fifi.tools.astra_harness.time.sleep", lambda _s: None)

    class _FakeMeter:
        def __init__(self) -> None:
            self.checks = 0

        def peak_level(self) -> float:
            self.checks += 1
            return 0.25

    harness = AstraHarness(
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
        "fifi.tools.astra_harness.open_desktop_app",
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

    # Unchanged screen after click invokes vision_refine_fn automatically, or warns if unchanged.
    refined_calls: list[tuple[str, tuple[int, int]]] = []
    after_jpg = b"\xff\xd8\xff\xe0CHANGED_JPG"
    cap_seq = iter(
        [
            cap,  # pre
            cap,  # unchanged first click
            ViewportCapture(
                jpeg_bytes=after_jpg, origin_x=0, origin_y=0, width=1920, height=1080
            ),
        ]
    )
    ref_clicks: list[tuple[int, int]] = []
    healed_harness = AstraHarness(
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
    assert len(ref_clicks) == 2
    assert "refined to (98, 213)" in heal_res.text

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
    harness = AstraHarness(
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
    schemas = [to_gemini_tool_schema(t) for t in astra_tool_definitions()]
    assert any(s["name"] == "click_screen" and s["parameters"]["type"] == "OBJECT" for s in schemas)
    setup = agent.build_setup_payload("gemini-4-live")["setup"]
    assert setup["model"] == "models/gemini-4-live"
    vad_cfg = setup["realtimeInputConfig"]["automaticActivityDetection"]
    assert vad_cfg["endOfSpeechSensitivity"] == "END_SENSITIVITY_LOW"
    assert vad_cfg["silenceDurationMs"] == 750
    voice_cfg = setup["generationConfig"]["speechConfig"]["voiceConfig"]["prebuiltVoiceConfig"]
    assert "Aoede" in voice_cfg["voiceName"]
    assert "LIVE VISION" in build_astra_system_prompt()

    async def _inline_to_thread(fn: Any, *args: Any, **kwargs: Any) -> Any:
        return fn(*args, **kwargs)

    monkeypatch.setattr("fifi.live.gemini_live.asyncio.to_thread", _inline_to_thread)
    monkeypatch.setattr("fifi.tools.astra_harness.time.sleep", lambda _s: None)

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
                            "args": {"x": 500, "y": 500, "label": "Shape of You"},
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

    # App boots lean Astra Live mode cleanly when live.api_key is populated.
    cfg = FifiConfig(
        memory_path=tmp_path / "app_mem.json",
        live=GeminiLiveConfig(enabled=True, api_key="test-key"),
    )
    app = FifiDesktopApp(cfg)
    try:
        assert app._use_astra_live is True
        assert app._mcp_bridge is None
        assert app._live_agent is not None
        assert app._tts is None
        assert app._gesture_pipeline.enabled is False
    finally:
        if app._mcp_bridge is not None:
            app._mcp_bridge.close()


def test_type_text_grounding_scroll_guard_and_safe_close(monkeypatch: Any) -> None:
    monkeypatch.setattr("fifi.tools.astra_harness.time.sleep", lambda _s: None)
    monkeypatch.setattr("fifi.tools.apps.time.sleep", lambda _s: None)

    typed: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        "fifi.tools.astra_harness.send_unicode_text",
        lambda text, press_enter=True: typed.append((text, press_enter)) or True,
    )
    monkeypatch.setattr(
        "fifi.tools.astra_harness.send_desktop_hotkey",
        lambda keys: typed.append((f"HK:{keys}", False)) or f"Pressed {keys}.",
    )
    monkeypatch.setattr(
        "fifi.tools.astra_harness.send_hotkey",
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
    harness = AstraHarness(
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
    uia_harness = AstraHarness(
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
    conflict_harness = AstraHarness(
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
