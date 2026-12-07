"""Tests for browser/app automation tools, patient endpointing, and responder routing."""

from __future__ import annotations

from pathlib import Path

import numpy as np
from numpy.typing import NDArray

from fifi.audio.pipeline import VoicePipeline, looks_incomplete_utterance
from fifi.config import AudioConfig, FifiConfig
from fifi.core.app import FifiDesktopApp
from fifi.core.recorder import SessionRecorder, load_latest_session_events
from fifi.core.responder import FifiResponder
from fifi.core.session_log import SessionLogger
from fifi.events import BargeInEvent, EventBus, ResponseEvent, TranscriptEvent
from fifi.providers.base import ChatMessage, LLMResponse, STTResult, ToolCall, ToolDefinition
from fifi.providers.wake_phrase import strip_wake_wrappers
from fifi.tools.apps import resolve_app_target
from fifi.tools.browser import normalize_url_or_site
from fifi.tools.screen import ScreenAwarenessEngine, ScreenElement, parse_ordinal_word


class _FakeClock:
    def __init__(self, step_sec: float = 0.1) -> None:
        self.now = 0.0
        self._step = step_sec

    def __call__(self) -> float:
        return self.now

    def advance(self) -> None:
        self.now += self._step


class _StubSTT:
    def __init__(self, outputs: list[str]) -> None:
        self._outputs = list(outputs)
        self.calls = 0

    def transcribe(
        self,
        audio: NDArray[np.float32],
        sample_rate: int = 16000,
    ) -> STTResult:
        del audio, sample_rate
        idx = min(self.calls, len(self._outputs) - 1)
        self.calls += 1
        return STTResult(text=self._outputs[idx], language="en", latency_ms=25.0)


class _FakeBrowser:
    def __init__(self) -> None:
        self.actions: list[tuple[str, object]] = []

    def open_browser(
        self, target: str = "", *, new_tab: bool = False, new_window: bool = False
    ) -> str:
        self.actions.append(("open", (target, new_tab, new_window)))
        return f"Opened {target or 'browser'}."

    def search(self, query: str, site: str | None = None, *, new_tab: bool = False) -> str:
        self.actions.append(("search", (query, site, new_tab)))
        return f"Searched {site or 'google'} for {query}."

    def scroll(self, direction: str = "down", amount: float = 0.8) -> str:
        del amount
        self.actions.append(("scroll", direction))
        return f"Scrolled {direction}."

    def paginate(self, direction: str = "next") -> str:
        self.actions.append(("paginate", direction))
        return f"Paginated {direction}."

    def click_target(self, target: str) -> str:
        self.actions.append(("click", target))
        return f"Clicked {target}."

    def type_text(self, text: str, target: str | None = None, submit: bool = True) -> str:
        del submit
        self.actions.append(("type", (text, target)))
        return f"Typed {text}."

    def summarize_page(self) -> str:
        self.actions.append(("summarize", None))
        return "Page: Example Domain"

    def switch_tab(self, target: str) -> str:
        self.actions.append(("switch_tab", target))
        return f"Switched to {target}."

    def close_current_tab(self) -> str:
        self.actions.append(("close_tab", None))
        return "Closed tab."

    def is_running(self) -> bool:
        return True

    def capture_screen_context(self) -> dict[str, object]:
        return {
            "url": "https://www.youtube.com/",
            "title": "YouTube",
            "tabs": ["YouTube", "Google"],
            "elements": [
                {"name": "First Track", "role": "Video", "x": 200, "y": 240, "href": "https://www.youtube.com/watch?v=1"},
                {"name": "Second Song Tile", "role": "Video", "x": 580, "y": 240, "href": "https://www.youtube.com/watch?v=2"},
            ],
            "snippet": "YouTube home feed",
        }


class _DummyToolLLM:
    def __init__(self) -> None:
        self._calls = 0

    def healthcheck(self) -> bool:
        return True

    def chat(
        self,
        messages: list[ChatMessage],
        tools: list[ToolDefinition] | None = None,
    ) -> LLMResponse:
        del messages, tools
        self._calls += 1
        if self._calls == 1:
            return LLMResponse(
                content="",
                tool_calls=[
                    ToolCall(
                        id="c1",
                        name="browser_search",
                        arguments={"query": "python 3.12", "site": "youtube"},
                    )
                ],
                model="qwen2.5:3b",
            )
        return LLMResponse(content="Done, I searched YouTube for python 3.12.", model="qwen2.5:3b")


def test_looks_incomplete_utterance_waits_for_hesitant_speech() -> None:
    assert looks_incomplete_utterance("open chrome and") is True
    assert looks_incomplete_utterance("search youtube for...") is True
    assert looks_incomplete_utterance("can you") is True
    assert looks_incomplete_utterance("uh") is True
    assert looks_incomplete_utterance("open chrome") is False
    assert looks_incomplete_utterance("what time is it") is False


def test_pipeline_waits_patiently_when_user_pauses_mid_sentence() -> None:
    clock = _FakeClock(0.1)
    speech = (np.sin(np.arange(1280, dtype=np.float32) * 0.25) * 3500).astype(np.int16)
    silence = np.zeros(1280, dtype=np.int16)
    # 4 speech frames -> 11 silence frames (1.1s > 0.9s base pause) -> 4 more speech -> 11 silence
    frames = (
        [speech for _ in range(4)]
        + [silence for _ in range(11)]
        + [speech for _ in range(4)]
        + [silence for _ in range(11)]
    )
    frame_iter = iter(frames)

    bus = EventBus()
    transcripts: list[TranscriptEvent] = []
    bus.subscribe(TranscriptEvent, transcripts.append)

    stt = _StubSTT(["open chrome and", "open chrome and search cricket"])
    cfg = AudioConfig(
        chunk_samples=1280,
        activation_mode="continuous",
        silence_timeout_sec=0.9,
        extended_silence_timeout_sec=2.3,
        interim_interval_sec=0.0,
        followup_window_sec=0.0,
    )

    pipeline: VoicePipeline

    def next_frame() -> NDArray[np.int16] | None:
        try:
            f = next(frame_iter)
            clock.advance()
            return f
        except StopIteration:
            pipeline._stop_event.set()
            return None

    pipeline = VoicePipeline(
        config=cfg,
        bus=bus,
        stt=stt,
        wake_word=None,
        frame_source=next_frame,
        clock=clock,
    )
    pipeline.run_loop()

    assert any(not t.is_final and t.text == "open chrome and" for t in transcripts)
    finals = [t for t in transcripts if t.is_final]
    assert len(finals) == 1
    assert finals[0].text == "open chrome and search cricket"


def test_normalize_url_and_desktop_app_lookup() -> None:
    assert normalize_url_or_site("youtube") == "https://www.youtube.com"
    assert normalize_url_or_site("github dot com") == "https://github.com"
    assert normalize_url_or_site("example.org").startswith("https://")
    resolved = resolve_app_target("notepad")
    assert resolved is not None


def test_responder_browser_and_app_fast_paths_and_tool_calls() -> None:
    browser = _FakeBrowser()
    opened: list[str] = []
    closed: list[str] = []
    traced_actions: list[tuple[str, str, str]] = []
    llm = _DummyToolLLM()

    responder = FifiResponder(
        llm=llm,
        browser=browser,  # type: ignore[arg-type]
        app_opener=lambda app: opened.append(app) or f"Opening {app}.",
        app_closer=lambda app: closed.append(app) or f"Closed {app}.",
        on_action=lambda k, d, o: traced_actions.append((k, d, o)),
    )

    assert responder.answer("open chrome").model == "local-browser"
    assert responder.answer("Open the calculator for me.").model == "local-app"
    assert responder.answer("Okay, can you open YouTube please?").model == "local-browser"
    assert responder.answer("open youtube and search lo fi beats").model == "local-browser"
    assert responder.answer("Play the second song").model == "local-browser"
    assert responder.answer("click on the second youtube tile").model == "local-browser"
    assert responder.answer("scroll").model == "local-browser"
    assert responder.answer("scroll down a bit").model == "local-browser"
    assert responder.answer("next tab").model == "local-browser"
    assert responder.answer("close tab").model == "local-browser"
    assert responder.answer("Open a new Chrome window").model == "local-browser"
    assert responder.answer("Open a new tab").model == "local-browser"
    assert responder.answer("scroll down").model == "local-browser"
    assert responder.answer("next page").model == "local-browser"
    assert responder.answer("click first result").model == "local-browser"
    assert responder.answer("open calculator").model == "local-app"
    assert responder.answer("close notepad").model == "local-app"

    assert ("open", ("", False, False)) in browser.actions
    assert ("open", ("YouTube", False, False)) in browser.actions
    assert ("open", ("", False, True)) in browser.actions
    assert ("open", ("", True, False)) in browser.actions
    assert ("search", ("lo fi beats", "youtube", False)) in browser.actions
    assert ("scroll", "down") in browser.actions
    assert ("switch_tab", "next") in browser.actions
    assert ("close_tab", None) in browser.actions
    assert ("paginate", "next") in browser.actions
    assert ("click", "second") in browser.actions
    assert ("click", "second youtube tile") in browser.actions
    assert ("click", "first result") in browser.actions
    assert opened == ["calculator", "calculator"]
    assert closed == ["notepad"]

    # Tool-calling fallback for non-regex phrasing
    tool_res = responder.answer("please find python 3.12 videos using the browser tool")
    assert "youtube" in tool_res.reply.lower()
    assert any(k == "browser_search" for k, _, _ in traced_actions)
    assert any(k == "tool:browser_search" for k, _, _ in traced_actions)


def test_screen_awareness_context_matching_and_prompt_injection() -> None:
    browser = _FakeBrowser()
    screen = ScreenAwarenessEngine(
        browser_reader=browser.capture_screen_context,
        fg_fn=lambda: (101, "YouTube - Google Chrome", "chrome.exe", (0, 0, 1280, 720)),
        windows_fn=lambda _own, _lim: ["YouTube - Google Chrome", "Calculator"],
        uia_fn=lambda _hwnd: [
            ScreenElement(
                index=1, name="Clear", role="Button", center_x=50, center_y=60, source="uia"
            )
        ],
    )
    snap = screen.refresh_now()
    assert snap.is_browser_foreground is True
    assert len(snap.elements) == 2
    matched = screen.match_element("second youtube tile")
    assert matched is not None
    assert matched.name == "Second Song Tile"
    assert parse_ordinal_word("play the 2nd song") == 2

    captured_msgs: list[list[ChatMessage]] = []

    class _CapturingLLM:
        model_name = "qwen2.5:3b"

        def chat(
            self, messages: list[ChatMessage], tools: list[ToolDefinition] | None = None
        ) -> LLMResponse:
            del tools
            captured_msgs.append(messages)
            return LLMResponse(content="The second song is Second Song Tile.", model="qwen2.5:3b")

    responder = FifiResponder(llm=_CapturingLLM(), browser=browser, screen=screen)  # type: ignore[arg-type]
    ans = responder.answer("What is the second video shown here?")
    assert "Second Song Tile" in ans.reply
    assert "Current screen observation:" in captured_msgs[0][0].content
    assert "Second Song Tile" in captured_msgs[0][0].content


def test_repeat_scroll_and_descriptive_song_selection_prevent_hallucination() -> None:
    browser = _FakeBrowser()
    enrolled: list[str] = []
    reset_calls: list[str] = []
    responder = FifiResponder(
        llm=_DummyToolLLM(),
        browser=browser,  # type: ignore[arg-type]
        voice_enroller=lambda: enrolled.append("ok") or "Enrolled sample 1.",
        voice_resetter=lambda: reset_calls.append("cleared") or "Cleared voiceprint.",
    )

    assert responder.answer("scroll down").model == "local-browser"
    # Conversational repeat cues must execute real scroll instead of falling to LLM!
    assert responder.answer("One more").model == "local-browser"
    assert responder.answer("Let's see if we scroll down one more time").model == "local-browser"
    assert responder.answer("Hey, you are not scrolling down").model == "local-browser"
    assert responder.answer("One little bit more").model == "local-browser"
    assert sum(1 for k, _ in browser.actions if k == "scroll") == 5

    # Descriptive selection must search matching words instead of blind index #1!
    assert responder.answer("Okay, select the song that has logical thing").model == "local-browser"
    assert ("click", "logical thing") in browser.actions
    # Explicit ordinal still selects index cleanly!
    assert responder.answer("Play the second song").model == "local-browser"
    assert ("click", "second") in browser.actions

    # Voice learning / reset controls
    assert responder.answer("learn my voice").model == "local-voice"
    assert responder.answer("reset my voice").model == "local-voice"
    assert enrolled == ["ok"]
    assert reset_calls == ["cleared"]


def test_stale_superseded_turn_does_not_emit_late_reply(tmp_path: Path) -> None:
    cfg = FifiConfig(memory_path=tmp_path / "mem.json")
    cfg.tts.enabled = False
    app = FifiDesktopApp(cfg)
    replies: list[ResponseEvent] = []
    app._bus.subscribe(ResponseEvent, replies.append)

    class _SlowResponder:
        def answer_stream(self, prompt: str, on_first_chunk: object = None, on_done: object = None):
            del on_first_chunk
            # Simulate user moving on and sending turn #2 while turn #1 was waiting!
            with app._turn_lock:
                app._turn_seq = 2
            res = FifiResponder._record_turn  # unused
            del res
            if callable(on_done):
                from fifi.core.responder import ResponderResult

                on_done(
                    ResponderResult(
                        reply="Late stale answer", latency_ms=30000.0, model="qwen2.5:3b"
                    )
                )
            yield "Late stale answer"

    app._responder = _SlowResponder()  # type: ignore[assignment]
    with app._turn_lock:
        app._turn_seq = 1
    app._process_prompt("old forgotten prompt", seq=1)
    assert replies == []


def test_strip_wake_wrappers_and_barge_in_interruption() -> None:
    assert strip_wake_wrappers("Open YouTube Fifi.") == "Open YouTube"
    assert (
        strip_wake_wrappers("Fifi, open the calculator for me")
        == "open the calculator for me"
    )

    clock = _FakeClock(0.1)
    loud_user = (np.sin(np.arange(1280, dtype=np.float32) * 0.25) * 4000).astype(np.int16)
    silence = np.zeros(1280, dtype=np.int16)
    # After 0.3s of speaking, user speaks loudly -> triggers barge-in & captures command cleanly
    frames = (
        [silence for _ in range(4)]
        + [loud_user for _ in range(5)]
        + [silence for _ in range(12)]
    )
    frame_iter = iter(frames)

    bus = EventBus()
    barge_events: list[BargeInEvent] = []
    transcripts: list[TranscriptEvent] = []
    bus.subscribe(BargeInEvent, barge_events.append)
    bus.subscribe(TranscriptEvent, transcripts.append)

    stt = _StubSTT(["stop and open youtube"])
    cfg = AudioConfig(
        chunk_samples=1280,
        activation_mode="continuous",
        barge_in_enabled=True,
        barge_in_rms_threshold=0.02,
        silence_timeout_sec=0.8,
        extended_silence_timeout_sec=2.0,
        interim_interval_sec=0.0,
        followup_window_sec=0.0,
    )

    pipeline: VoicePipeline

    def next_frame() -> NDArray[np.int16] | None:
        try:
            f = next(frame_iter)
            clock.advance()
            return f
        except StopIteration:
            pipeline._stop_event.set()
            return None

    pipeline = VoicePipeline(
        config=cfg,
        bus=bus,
        stt=stt,
        wake_word=None,
        frame_source=next_frame,
        clock=clock,
    )
    pipeline.set_speaking(True)
    pipeline.run_loop()

    assert len(barge_events) == 1
    assert any(t.is_final and t.text == "stop and open youtube" for t in transcripts)


def test_session_logger_writes_timestamped_lines(tmp_path: Path) -> None:
    log = SessionLogger(path=tmp_path / "logs" / "session.log", max_bytes=200)
    log.start_session()
    log.log("[FIFI ACTION | open_app] Chrome -> Opening Chrome.", also_stdout=False)
    content = log.path.read_text(encoding="utf-8")
    assert "Fifi Session Started" in content
    assert "[FIFI ACTION | open_app]" in content


def test_session_recorder_saves_wav_clips_and_events_with_pruning(tmp_path: Path) -> None:
    rec_root = tmp_path / "recordings"
    rec1 = SessionRecorder(root_dir=rec_root, max_sessions=2)
    d1 = rec1.start_session()
    assert d1 is not None

    rec2 = SessionRecorder(root_dir=rec_root, max_sessions=2)
    d2 = rec2.start_session()
    assert d2 is not None
    # Opening a third session prunes the oldest (d1) while keeping latest 2.
    rec3 = SessionRecorder(root_dir=rec_root, max_sessions=2)
    d3 = rec3.start_session()
    assert d3 is not None
    assert not d1.exists()

    tone = (np.sin(np.arange(1600, dtype=np.float32) * 0.2) * 0.25).astype(np.float32)
    wav_ok = rec3.record_audio_clip(
        "accepted", tone, meta={"text": "open youtube", "speaker_sim": 0.78}
    )
    wav_rej = rec3.record_audio_clip(
        "rejected", tone, meta={"text": "song lyric", "speaker_sim": 0.19}
    )
    rec3.record_event("action", action="browser_open", detail="YouTube", outcome="Opened YouTube.")
    rec3.record_event(
        "reply", prompt="open youtube", reply="Opened YouTube.", model="local-browser"
    )

    assert wav_ok is not None and wav_ok.exists()
    assert wav_rej is not None and wav_rej.exists()
    latest_dir, events = load_latest_session_events(rec_root)
    assert latest_dir == d3
    assert any(e.get("kind") == "audio_clip" and e.get("category") == "accepted" for e in events)
    assert any(e.get("kind") == "audio_clip" and e.get("category") == "rejected" for e in events)
    assert any(e.get("kind") == "action" and e.get("action") == "browser_open" for e in events)
    assert any(e.get("kind") == "reply" and e.get("reply") == "Opened YouTube." for e in events)


def test_screen_tile_question_canned_tail_and_debug_cli(tmp_path: Path) -> None:
    from fifi.cli import _build_parser, _format_event_line

    class _MockLLM:
        model_name = "qwen2.5:3b"

        def __init__(self, reply: str) -> None:
            self._reply = reply
            self.calls: list[list[ChatMessage]] = []

        def chat(
            self,
            messages: list[ChatMessage],
            tools: list[ToolDefinition] | None = None,
        ) -> LLMResponse:
            del tools
            self.calls.append(messages)
            return LLMResponse(content=self._reply, model=self.model_name)

        def chat_stream(self, messages: list[ChatMessage]) -> object:
            self.calls.append(messages)
            return iter(["I can hear you clearly. ", "How can I assist you further?"])

    screen = ScreenAwarenessEngine(
        browser_reader=lambda: {
            "url": "https://www.youtube.com/",
            "title": "YouTube",
            "elements": [
                {"index": 1, "role": "Link", "name": "First Video", "bbox": (0, 0, 10, 10)},
                {"index": 3, "role": "Link", "name": "Tile Three Song", "bbox": (0, 20, 10, 10)},
            ],
        },
        fg_fn=lambda: (99, "YouTube - Google Chrome", "chrome.exe", (0, 0, 1920, 1080)),
        windows_fn=lambda ex, lim: ["YouTube - Google Chrome"],
        uia_fn=lambda hwnd: [],
    )
    llm = _MockLLM("Tile 3 shows Tile Three Song. How can I assist you further?")
    resp = FifiResponder(llm, browser=_FakeBrowser(), screen=screen)  # type: ignore[arg-type]

    tile_res = resp.answer("what is in tile 3")
    assert "Tile Three Song" in tile_res.reply
    assert "assist you further" not in tile_res.reply.lower()

    stream_chunks = list(resp.answer_stream("can you hear me"))
    assert stream_chunks == ["I can hear you clearly."]

    assert resolve_app_target("calculator") is not None

    # Normal run (enabled=False) writes nothing; debug run logs screenshot events cleanly.
    normal_rec = SessionRecorder(root_dir=tmp_path / "norm_rec", enabled=False)
    assert normal_rec.start_session() is None
    assert normal_rec.reserve_screenshot_path("before") is None

    dbg_rec = SessionRecorder(root_dir=tmp_path / "dbg_rec", enabled=True)
    dbg_dir = dbg_rec.start_session()
    assert dbg_dir is not None
    shot = dbg_rec.reserve_screenshot_path("after_action")
    assert shot is not None
    shot.write_bytes(b"jpg")
    dbg_rec.record_screenshot("after_action", shot, width=1280, height=720)
    _, dbg_events = load_latest_session_events(tmp_path / "dbg_rec")
    shot_evs = [e for e in dbg_events if e.get("kind") == "screenshot"]
    assert len(shot_evs) == 1
    assert "SHOT" in _format_event_line(shot_evs[0])

    args = _build_parser().parse_args(["run", "--debug"])
    assert args.debug is True and args.headless is False


def test_compound_calculator_math_canned_tail_and_memory_guard(tmp_path: Path) -> None:
    from fifi.core.memory import UserMemoryStore
    from fifi.core.responder import _parse_spoken_math, _strip_canned_tails

    assert _parse_spoken_math("five times five") == ("5*5=", "5 * 5")
    assert _parse_spoken_math("the calculation of twenty five plus 12") == ("25+12=", "25 + 12")
    assert _parse_spoken_math("random words without math") is None

    assert (
        _strip_canned_tails(
            "I can help open apps. What would you like to do today?"
        )
        == "I can help open apps."
    )
    assert (
        _strip_canned_tails(
            "Your calculation is done. How else can I assist you today?"
        )
        == "Your calculation is done."
    )
    assert (
        _strip_canned_tails(
            "Set to five. Is there anything else you need help with today?"
        )
        == "Set to five."
    )

    calc_calls: list[tuple[str, str]] = []
    screen = ScreenAwarenessEngine(browser_reader=None)

    def fake_calc(key_seq: str, display_expr: str, app_opener: object) -> str:
        del app_opener
        calc_calls.append((key_seq, display_expr))
        return "Opened Calculator and computed 5 * 5, which equals 25."

    screen.run_calculator_expression = fake_calc  # type: ignore[method-assign]

    class _NoOpLLM:
        model_name = "qwen2.5:3b"

        def chat(
            self,
            messages: list[ChatMessage],
            tools: list[ToolDefinition] | None = None,
        ) -> LLMResponse:
            del messages, tools
            return LLMResponse(content="ok", model=self.model_name)

    mem = UserMemoryStore(path=tmp_path / "mem.json")
    resp = FifiResponder(_NoOpLLM(), memory=mem, screen=screen)
    res = resp.answer("Can you open the calculator and do the calculation of 5 times 5?")
    assert calc_calls == [("5*5=", "5 * 5")]
    assert "25" in res.reply

    # Spurious LLM preference saves without user memory intent must be blocked.
    resp._active_user_text = "open the cache later and into five times five"
    guard_msg = resp._run_tool(
        "remember_preference", {"key": "chat_clips_frequency", "value": "five"}
    )
    assert "Skipped saving" in guard_msg
    assert "chat_clips_frequency" not in mem.snapshot().preferences

    # Conversational wrappers, fuzzy song titles, popup dismiss, and Chrome clean-exit prefs.
    browser = _FakeBrowser()
    dismissed: list[str] = []
    screen.dismiss_foreground_popup = lambda: (  # type: ignore[method-assign]
        dismissed.append("closed") or "Closed the Close dialog."
    )
    resp2 = FifiResponder(_NoOpLLM(), browser=browser, screen=screen)  # type: ignore[arg-type]

    open_res = resp2.answer("Okay, so open the browser")
    assert open_res.model == "local-browser"
    assert browser.actions[-1] == ("open", ("", False, False))

    pop_res = resp2.answer("Fifi, close the restore pages")
    assert pop_res.model == "local-screen"
    assert dismissed == ["closed"]

    tile_play = resp2.answer(
        "Then I don't know, Fifi, there is a title which says, Far Far, Far "
        "please play that title. It will go to that song"
    )
    assert tile_play.model == "local-browser"
    assert browser.actions[-1] == ("click", "Far Far, Far")

    direct_play = resp2.answer("Okay, play Fa Fa Fa")
    assert direct_play.model == "local-browser"
    assert browser.actions[-1] == ("click", "Fa Fa Fa")

    import json as _json

    from fifi.tools.browser import BrowserController

    prof = tmp_path / "chrome_prof"
    prefs = prof / "Default" / "Preferences"
    prefs.parent.mkdir(parents=True)
    prefs.write_text(
        _json.dumps({"profile": {"exit_type": "Crashed", "exited_cleanly": False}}),
        encoding="utf-8",
    )
    BrowserController(profile_dir=prof)._mark_profile_clean_exit()
    cleaned = _json.loads(prefs.read_text(encoding="utf-8"))
    assert cleaned["profile"]["exit_type"] == "Normal"
    assert cleaned["profile"]["exited_cleanly"] is True

    # Lookahead keeps "two times five" as 2*5 while ignoring filler "and two five times five".
    calc_check = resp2.answer("Open the calculator and two five times five.")
    assert calc_check.model == "local-app"
    calc_calls_2: list[tuple[str, str]] = []
    screen.run_calculator_expression = (  # type: ignore[method-assign]
        lambda ks, de, ao: (calc_calls_2.append((ks, de)) or f"Computed {de}")
    )
    resp2.answer("Open the calculator and two times five.")
    resp2.answer("Open the calculator and two five times five.")
    assert calc_calls_2 == [("2*5=", "2 * 5"), ("5*5=", "5 * 5")]


def test_action_progress_tool_enforcement_and_navigation_verification() -> None:
    from fifi.tools.browser import BrowserController

    # 1. Filler tail words ('open youtube actually') still hit fast browser navigation cleanly.
    browser = _FakeBrowser()
    progress: list[str] = []

    class _HallucinateThenCallLLM:
        model_name = "gemma4:e2b"

        def __init__(self) -> None:
            self.calls = 0

        def chat(
            self,
            messages: list[ChatMessage],
            tools: list[ToolDefinition] | None = None,
        ) -> LLMResponse:
            del messages, tools
            self.calls += 1
            if self.calls == 1:
                return LLMResponse(content="Dimming your screen now.", model=self.model_name)
            if self.calls == 2:
                return LLMResponse(content="Dimming your screen right now.", model=self.model_name)
            return LLMResponse(content="Done.", model=self.model_name)

    responder = FifiResponder(
        llm=_HallucinateThenCallLLM(),
        browser=browser,  # type: ignore[arg-type]
        on_progress=progress.append,
    )
    yt = responder.answer("open youtube actually")
    assert yt.model == "local-browser"
    assert ("open", ("youtube", False, False)) in browser.actions
    assert any("youtube" in p.lower() for p in progress)

    # 2. Unsupported fake action claim without any tool call must never lie to the user.
    dim = responder.answer("dim my screen")
    assert "don't have a display brightness control" in dim.reply.lower()

    # 3. Retry with real tool call succeeds when the LLM initially emits empty-tool claim text.
    class _RetryToolLLM:
        model_name = "gemma4:e2b"

        def __init__(self) -> None:
            self.calls = 0

        def chat(
            self,
            messages: list[ChatMessage],
            tools: list[ToolDefinition] | None = None,
        ) -> LLMResponse:
            del messages, tools
            self.calls += 1
            if self.calls == 1:
                return LLMResponse(content="Opened youtube.", model=self.model_name)
            if self.calls == 2:
                return LLMResponse(
                    content="",
                    tool_calls=[
                        ToolCall(id="c1", name="browser_open", arguments={"target": "youtube"})
                    ],
                    model=self.model_name,
                )
            return LLMResponse(content="", model=self.model_name)

    browser2 = _FakeBrowser()
    retry_resp = FifiResponder(llm=_RetryToolLLM(), browser=browser2)  # type: ignore[arg-type]
    retry_res = retry_resp.answer("take me over to youtube please")
    assert ("open", ("youtube", False, False)) in browser2.actions
    assert "youtube" in retry_res.reply.lower()

    # 4. _verify_navigation refuses to falsely confirm when Chrome stays stuck on old host.
    class _StuckPage:
        url = "https://www.google.com/"

        def wait_for_url(self, predicate: object, timeout: int = 1500) -> None:
            del predicate, timeout

        def title(self) -> str:
            return "Google"

    ok, msg = BrowserController()._verify_navigation(
        _StuckPage(),
        "https://www.youtube.com",
        "https://www.google.com/",
        "YouTube",
    )
    assert ok is False
    assert "still on google" in msg.lower()


def test_desktop_harness_name_over_ordinal_calc_verify_and_tools(
    monkeypatch: object,
) -> None:
    from fifi.tools.desktop_harness import compute_expected_math

    assert compute_expected_math("5*5=") == "25"
    assert compute_expected_math("10+15=") == "25"
    assert compute_expected_math("12/4=") == "3"

    # Pressing 'five' in Calculator must match button 'Five', NOT ordinal item #5 ('Keep on top').
    calc_elements = [
        ScreenElement(index=1, name="Clear", role="Button", center_x=10, center_y=10, source="uia"),
        ScreenElement(
            index=2, name="Backspace", role="Button", center_x=20, center_y=10, source="uia"
        ),
        ScreenElement(
            index=3, name="Percent", role="Button", center_x=30, center_y=10, source="uia"
        ),
        ScreenElement(
            index=4, name="Divide by", role="Button", center_x=40, center_y=10, source="uia"
        ),
        ScreenElement(
            index=5, name="Keep on top", role="Button", center_x=50, center_y=10, source="uia"
        ),
        ScreenElement(
            index=6, name="Five", role="Button", center_x=60, center_y=60, source="uia"
        ),
        ScreenElement(
            index=7, name="Multiply by", role="Button", center_x=70, center_y=60, source="uia"
        ),
        ScreenElement(
            index=8, name="Equals", role="Button", center_x=80, center_y=80, source="uia"
        ),
        ScreenElement(
            index=9, name="Display is 0", role="Text", center_x=10, center_y=5, source="uia"
        ),
    ]
    screen = ScreenAwarenessEngine(
        fg_fn=lambda: (202, "Calculator", "applicationframehost.exe", (0, 0, 400, 600)),
        windows_fn=lambda _o, _l: ["Calculator"],
        uia_fn=lambda _h: calc_elements,
    )
    snap = screen.refresh_now(force_uia=True)
    assert snap.is_browser_foreground is False
    assert parse_ordinal_word("five") is None
    assert parse_ordinal_word("play the 2nd song") == 2
    assert parse_ordinal_word("click item 3") == 3

    matched_five = screen.match_element("five")
    assert matched_five is not None
    assert matched_five.name == "Five"

    # Calculator verification refuses to misreport '0' as the result of '5 * 5'.
    monkeypatch.setattr("fifi.tools.screen.click_screen_point", lambda _x, _y: True)  # type: ignore[attr-defined]
    monkeypatch.setattr("fifi.tools.screen.focus_window_by_name", lambda _n: 202)  # type: ignore[attr-defined]
    monkeypatch.setattr("fifi.tools.screen.send_hotkey", lambda _vk: True)  # type: ignore[attr-defined]
    res_zero = screen.run_calculator_expression("5*5=", "5 * 5", lambda _a: "Opened Calculator.")
    assert "instead of 25" in res_zero

    # Responder 'desktop_calc' tool and foreground Calculator click fast-path work cleanly.
    calc_calls: list[tuple[str, str]] = []
    screen.run_calculator_expression = (  # type: ignore[method-assign]
        lambda ks, de, _ao: (calc_calls.append((ks, de)) or "Opened Calculator, result is 25.")
    )
    clicked: list[str] = []
    screen.click_uia_match = lambda t: (clicked.append(t) or f"Clicked {t}.")  # type: ignore[method-assign]

    class _NoOpLLM:
        model_name = "gemma4:e2b"

        def chat(
            self,
            messages: list[ChatMessage],
            tools: list[ToolDefinition] | None = None,
        ) -> LLMResponse:
            del messages, tools
            return LLMResponse(content="ok", model=self.model_name)

    resp = FifiResponder(_NoOpLLM(), screen=screen)
    out = resp._run_tool("desktop_calc", {"expression": "five times five"})
    assert "25" in out
    assert calc_calls == [("5*5=", "5 * 5")]

    five_press = resp.answer("Can you press five now")
    assert five_press.model == "local-screen"
    assert clicked == ["five"]


def test_control_desktop_window_restore_exact_saved_rect_and_uia_fallback(
    monkeypatch: object,
) -> None:
    import sys
    from typing import Any

    mp: Any = monkeypatch

    if sys.platform != "win32":
        return

    from fifi.tools import desktop_harness as dh

    state = {
        "rect": (120, 90, 820, 610),
        "zoomed": False,
        "sw_restore_breaks": True,
        "moved": [],
        "sc_restore_sent": False,
    }

    class _FakeWin32Gui:
        @staticmethod
        def GetWindowRect(_hwnd: int) -> tuple[int, int, int, int]:
            return state["rect"]  # type: ignore[return-value]

        @staticmethod
        def IsIconic(_hwnd: int) -> bool:
            return False

        @staticmethod
        def ShowWindow(_hwnd: int, cmd: int) -> None:
            if cmd == 3:  # SW_MAXIMIZE / SHOWMAXIMIZED
                state["zoomed"] = True
                state["rect"] = (0, 0, 1920, 1040)
            elif cmd == 9 and not state["sw_restore_breaks"]:  # SW_RESTORE
                state["zoomed"] = False

        @staticmethod
        def PostMessage(_hwnd: int, _msg: int, wparam: int, _lparam: int) -> None:
            if wparam == 0xF120:  # SC_RESTORE
                state["sc_restore_sent"] = True
                state["zoomed"] = False
                state["rect"] = (240, 240, 1600, 960)

        @staticmethod
        def MoveWindow(_hwnd: int, x: int, y: int, w: int, h: int, _rep: bool) -> None:
            state["rect"] = (x, y, x + w, y + h)
            state["moved"].append((x, y, w, h))  # type: ignore[attr-defined]

    class _FakeWin32Con:
        SW_MINIMIZE = 6
        SW_MAXIMIZE = 3
        SW_RESTORE = 9
        SW_SHOWMAXIMIZED = 3
        SW_SHOWNORMAL = 1
        WM_SYSCOMMAND = 0x0112
        SC_RESTORE = 0xF120
        MONITOR_DEFAULTTONEAREST = 2

    class _FakeWin32Api:
        @staticmethod
        def MonitorFromWindow(_hwnd: int, _flags: int) -> int:
            return 1

        @staticmethod
        def GetMonitorInfo(_mon: int) -> dict[str, tuple[int, int, int, int]]:
            return {"Work": (0, 0, 1920, 1040), "Monitor": (0, 0, 1920, 1080)}

    mp.setitem(sys.modules, "win32gui", _FakeWin32Gui)
    mp.setitem(sys.modules, "win32con", _FakeWin32Con)
    mp.setitem(sys.modules, "win32api", _FakeWin32Api)
    mp.setattr(dh, "_find_target_window_hwnd", lambda _t: (777, "Calculator"))
    mp.setattr(dh, "_focus_hwnd", lambda _h: None)
    mp.setattr(dh, "_is_window_maximized", lambda _h: bool(state["zoomed"]))
    with dh._PRE_WINDOW_RECTS_LOCK:
        dh._PRE_WINDOW_RECTS.clear()

    max_msg = dh.control_desktop_window("calculator", "maximize")
    assert "Maximized" in max_msg
    assert state["zoomed"] is True
    res_msg = dh.control_desktop_window("calculator", "original_window_size")
    assert "Restored" in res_msg
    assert state["zoomed"] is False
    assert state["sc_restore_sent"] is True
    # Exact pre-maximize original rect (120, 90, 700x520) was restored!
    assert state["rect"] == (120, 90, 820, 610)
