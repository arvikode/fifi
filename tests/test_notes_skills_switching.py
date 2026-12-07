"""Tests for skills knowledge store, structured Notepad ideation, Skip Ad, and app switching."""

from __future__ import annotations

import json
from pathlib import Path

from fifi.config import FifiConfig, MCPConfig
from fifi.core.app import FifiDesktopApp
from fifi.core.memory import UserMemoryStore
from fifi.core.notes import NoteManager
from fifi.core.responder import FifiResponder, _parse_spoken_math, _strip_canned_tails
from fifi.core.skills import SkillKnowledgeStore
from fifi.providers.base import ChatMessage, LLMResponse, ToolCall, ToolDefinition
from fifi.tools.mcp_bridge import MCPToolBridge
from fifi.tools.screen import ScreenAwarenessEngine


class _FakeBrowserWithSkip:
    def __init__(self, *, youtube_open: bool = True) -> None:
        self.youtube_open = youtube_open
        self.actions: list[tuple[str, object]] = []

    def is_running(self) -> bool:
        return True

    def has_site_tab(self, host_hint: str) -> bool:
        return self.youtube_open and "youtube" in host_hint.lower()

    def open_browser(
        self, target: str = "", *, new_tab: bool = False, new_window: bool = False
    ) -> str:
        if "youtube" in target.lower():
            self.youtube_open = True
        self.actions.append(("open", (target, new_tab, new_window)))
        return f"Opened {target or 'Chrome'}."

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

    def skip_youtube_ad(self, wait_seconds: float = 8.0) -> str:
        self.actions.append(("skip_ad", wait_seconds))
        return "Skipped the YouTube ad."

    def switch_tab(self, target: str) -> str:
        self.actions.append(("switch_tab", target))
        return f"Switched to {target}."

    def close_current_tab(self) -> str:
        self.actions.append(("close_tab", None))
        return "Closed tab."

    def summarize_page(self) -> str:
        return "YouTube Watch Page"

    def capture_screen_context(self) -> dict[str, object]:
        return {
            "url": "https://www.youtube.com/watch?v=abc" if self.youtube_open else "https://google.com",
            "title": "YouTube" if self.youtube_open else "Google",
            "tabs": ["YouTube", "Google"] if self.youtube_open else ["Google"],
            "elements": [],
            "snippet": "",
        }


def test_skill_store_preloads_context_and_saves_custom_skills(tmp_path: Path) -> None:
    store = SkillKnowledgeStore(user_dir=tmp_path / "skills")
    skills = store.list_skills()
    names = {s.name for s in skills}
    assert {
        "user-workspace-context",
        "youtube-controls",
        "note-taking-ideation",
        "app-tab-switching",
    } <= names

    yt_ctx = store.select_prompt_context(
        "press skip when it pops up",
        active_url="https://www.youtube.com/watch?v=123",
    )
    assert "user-workspace-context" in yt_ctx
    assert "browser_skip_ad" in yt_ctx

    saved = store.save_user_skill(
        "spotify-tricks",
        "Press Space to pause Spotify playback cleanly.",
        triggers=["spotify", "music"],
        apps=["spotify.exe"],
    )
    assert saved.exists()
    sp_ctx = store.select_prompt_context("pause spotify", active_app="spotify.exe")
    assert "spotify-tricks" in sp_ctx
    assert "Press Space" in sp_ctx


def test_structured_ideation_notes_revisit_reorg_and_cross_app_resume(tmp_path: Path) -> None:
    responses = [
        LLMResponse(
            content=json.dumps(
                {
                    "action": "add_point",
                    "title": "Fifi Architecture Notes",
                    "heading": "Local Skill Context",
                    "details": ["Use markdown skill files instead of expensive fine-tuning"],
                    "reply": "Added pointer 1 on local skill context.",
                }
            ),
            model="gemma4:e2b",
        ),
        LLMResponse(
            content=json.dumps(
                {
                    "action": "add_point",
                    "heading": "YouTube Ad Skipping",
                    "details": ["Wait for Skip countdown and click Skip automatically"],
                    "reply": "Added pointer 2 on YouTube ad skipping.",
                }
            ),
            model="gemma4:e2b",
        ),
        LLMResponse(
            content=json.dumps(
                {
                    "action": "update_point",
                    "point_index": 1,
                    "new_details": ["Load skills dynamically based on active app and URL"],
                    "reply": "Updated pointer 1 under Local Skill Context.",
                }
            ),
            model="gemma4:e2b",
        ),
        LLMResponse(
            content=json.dumps(
                {
                    "action": "replace_all",
                    "title": "Fifi Architecture Notes",
                    "points": [
                        {
                            "heading": "Local Skill Context",
                            "details": [
                                "Use markdown skill files instead of fine-tuning",
                                "Load skills dynamically by active app and URL",
                            ],
                        },
                        {
                            "heading": "YouTube Ad Skipping",
                            "details": ["Wait for Skip countdown and click Skip automatically"],
                        },
                        {
                            "heading": "Cross-App Continuity",
                            "details": ["Preserve note session while browsing YouTube"],
                        },
                    ],
                    "reply": "Added cross-app continuity and reorganized your notes for clarity.",
                }
            ),
            model="gemma4:e2b",
        ),
    ]

    class _NotesLLM:
        model_name = "gemma4:e2b"

        def __init__(self) -> None:
            self.calls: list[list[ChatMessage]] = []

        def chat(
            self,
            messages: list[ChatMessage],
            tools: list[ToolDefinition] | None = None,
        ) -> LLMResponse:
            del tools
            self.calls.append(messages)
            return responses.pop(0)

    notepad_buf = {"text": "", "writes": 0, "new_tabs": 0}

    def fake_reader() -> str:
        return str(notepad_buf["text"])

    def fake_writer(text: str, new_tab: bool) -> str:
        notepad_buf["text"] = text
        notepad_buf["writes"] = int(notepad_buf["writes"]) + 1
        if new_tab:
            notepad_buf["new_tabs"] = int(notepad_buf["new_tabs"]) + 1
        return "Updated Notepad."

    browser = _FakeBrowserWithSkip(youtube_open=False)
    notes = NoteManager(notes_dir=tmp_path / "notes")
    skills = SkillKnowledgeStore(user_dir=tmp_path / "skills")
    llm = _NotesLLM()
    responder = FifiResponder(
        llm=llm,
        memory=UserMemoryStore(path=tmp_path / "mem.json"),
        browser=browser,  # type: ignore[arg-type]
        skills=skills,
        notes=notes,
        notepad_reader=fake_reader,
        notepad_writer=fake_writer,
    )

    # 1. Start taking notes -> opens Notepad cleanly
    r_start = responder.answer("Hey Fifi, take notes")
    assert r_start.model == "local-notes"
    assert notes.active_mode is True
    assert int(notepad_buf["writes"]) == 1

    # 2. Spoken ideation sentences -> summarized as pointers (not verbatim dump)
    r1 = responder.answer(
        "So um basically instead of training we should use skill files for local context"
    )
    assert "pointer 1" in r1.reply.lower()
    assert "Local Skill Context" in str(notepad_buf["text"])

    r2 = responder.answer("Also it should press skip on YouTube ads automatically when they pop up")
    assert "pointer 2" in r2.reply.lower()
    assert "2. YouTube Ad Skipping" in str(notepad_buf["text"])

    # 3. Revisit old pointer 1 and add more items under it
    r3 = responder.answer(
        "Go back to the first point and add that skills load dynamically by active app"
    )
    assert "pointer 1" in r3.reply.lower()
    assert "Load skills dynamically" in str(notepad_buf["text"])

    # 4. User switches away to YouTube -> pauses active dictation while preserving the note!
    r_yt = responder.answer("Open YouTube")
    assert r_yt.model == "local-browser"
    assert notes.active_mode is False
    assert len(notes.snapshot().points) == 2

    # 5. User presses Skip on YouTube ad!
    r_skip = responder.answer("skip")
    assert r_skip.model == "local-browser"
    assert ("skip_ad", 8.0) in browser.actions

    # 6. From YouTube, user asks to take notes again -> resumes existing note & updates Notepad!
    r_resume = responder.answer("take notes again")
    assert r_resume.model == "local-notes"
    assert notes.active_mode is True
    assert "2 pointers" in r_resume.reply

    # 7. Periodic readability & rearrangement check triggers on next update!
    r4 = responder.answer("Add that switching between YouTube and Notepad preserves note state")
    assert "reorganized" in r4.reply.lower()
    assert "3. Cross-App Continuity" in str(notepad_buf["text"])
    assert "readability" in llm.calls[-1][0].content.lower()

    # 8. Starting a fresh new note archives the old one cleanly
    r_new = responder.answer("start a new note about weekend groceries")
    assert r_new.model == "local-notes"
    assert "Weekend Groceries Notes" in str(notepad_buf["text"])
    assert int(notepad_buf["new_tabs"]) == 1
    assert list((tmp_path / "notes" / "history").glob("*.txt"))


def test_skip_ad_switching_tool_chaining_math_and_echo_guard(tmp_path: Path) -> None:
    # 1. Spoken math with echoed result after "equals" must not concatenate digits!
    assert _parse_spoken_math("6 times 6 equals 36") == ("6*6=", "6 * 6")
    assert _parse_spoken_math("five times five equals") == ("5*5=", "5 * 5")
    assert (
        _strip_canned_tails(
            "You have YouTube open. Is there anything specific you would like me to do?"
        )
        == "You have YouTube open."
    )

    # 2. Multi-step chained tool calls ("switch to youtube and skip the ad")
    class _ChainedSwitchAndSkipLLM:
        model_name = "gemma4:e2b"

        def __init__(self) -> None:
            self.round = 0

        def chat(
            self,
            messages: list[ChatMessage],
            tools: list[ToolDefinition] | None = None,
        ) -> LLMResponse:
            del messages, tools
            self.round += 1
            if self.round == 1:
                return LLMResponse(
                    content="",
                    tool_calls=[
                        ToolCall(id="t1", name="switch_app", arguments={"app_name": "youtube"})
                    ],
                    model=self.model_name,
                )
            if self.round == 2:
                return LLMResponse(
                    content="",
                    tool_calls=[ToolCall(id="t2", name="browser_skip_ad", arguments={})],
                    model=self.model_name,
                )
            return LLMResponse(
                content="Switched to YouTube and skipped the ad.",
                model=self.model_name,
            )

    browser = _FakeBrowserWithSkip(youtube_open=True)
    screen = ScreenAwarenessEngine(
        browser_reader=browser.capture_screen_context,
        fg_fn=lambda: (101, "Notepad", "notepad.exe", (0, 0, 800, 600)),
        windows_fn=lambda _o, _l: ["Notepad", "YouTube - Google Chrome"],
        uia_fn=lambda _h: [],
    )
    resp = FifiResponder(
        llm=_ChainedSwitchAndSkipLLM(),
        browser=browser,  # type: ignore[arg-type]
        screen=screen,
        notes=NoteManager(notes_dir=tmp_path / "notes"),
        skills=SkillKnowledgeStore(user_dir=tmp_path / "skills"),
    )

    res = resp.answer("Go back to YouTube and skip the ad when it pops up")
    assert ("open", ("youtube", False, False)) in browser.actions
    assert ("skip_ad", 8.0) in browser.actions
    assert "skipped the ad" in res.reply.lower()

    # 3. Direct fast-path switching & YouTube skip
    assert resp.answer("switch to the youtube tab").model == "local-browser"
    assert ("switch_tab", "youtube") in browser.actions
    assert resp.answer("press skip when it pops up").model == "local-browser"

    # 4. Self-TTS echo suppression catches echoed Calculator playback while keeping "stop"
    cfg = FifiConfig(memory_path=tmp_path / "mem2.json")
    cfg.tts.enabled = False
    app = FifiDesktopApp(cfg)
    app._last_spoken_text = (
        "Opening Calculator and entering 5 * 5 25. Opened Calculator, pressed 5 * 5 25, "
        "and the result is 2,625."
    )
    import time as _time

    app._last_spoken_at = _time.monotonic()
    assert app._is_recent_tts_echo("5 times 525 equals 2625") is True
    assert app._is_recent_tts_echo("stop") is False
    assert app._is_recent_tts_echo("open youtube and search music") is False


def test_unrequested_notes_blocked_complaints_exit_and_compound_close_and_shrink(
    tmp_path: Path, monkeypatch: object
) -> None:
    closed_apps: list[str] = []
    win_calls: list[tuple[str, str]] = []
    monkeypatch.setattr(  # type: ignore[attr-defined]
        "fifi.core.responder.control_desktop_window",
        lambda tgt, act: win_calls.append((tgt, act)) or f"{act} {tgt}".strip(),
    )

    class _BadNotesLLM:
        def __init__(self) -> None:
            self.calls = 0

        def healthcheck(self) -> bool:
            return True

        def chat(
            self,
            messages: list[ChatMessage],
            tools: list[ToolDefinition] | None = None,
        ) -> LLMResponse:
            del messages, tools
            self.calls += 1
            if self.calls == 1:
                return LLMResponse(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="n1",
                            name="notes_action",
                            arguments={"action": "new", "content": "Ranking criteria"},
                        )
                    ],
                    model="fake",
                )
            return LLMResponse(content="Done.", model="fake")

    notes = NoteManager(notes_dir=tmp_path / "notes")
    bridge = MCPToolBridge(MCPConfig(enabled=True))
    try:
        resp = FifiResponder(
            llm=_BadNotesLLM(),  # type: ignore[arg-type]
            notes=notes,
            skills=SkillKnowledgeStore(user_dir=tmp_path / "skills"),
            mcp_bridge=bridge,
            app_closer=lambda name: closed_apps.append(name) or f"Closed {name}.",
            window_lister=lambda _t: [],
            notepad_writer=lambda _txt, _new_tab: "Updated Notepad",
        )
        # 1) Tool filtering omits notes_action when prompt doesn't mention notes/notepad.
        tools = resp._tools_for_turn("Let's rank the calculator")
        assert "notes_action" not in {t.name for t in tools}

        # 2) Even if LLM hallucinates notes_action, _run_tool blocks it unless explicitly requested.
        resp.answer("Let's rank the calculator")
        assert notes.active_mode is False

        # 3) When active notes mode IS started, complaints exit note mode cleanly instead of adding.
        resp.answer("Take notes on Q4 release plan")
        assert notes.active_mode is True
        complaint = resp.answer("I did not ask you to spin up notes")
        assert notes.active_mode is False
        assert "stopped note-taking" in complaint.reply.lower()

        # 4) Compound close ("close the notes, close the calculator please") closes both cleanly.
        notes.set_active_mode(True)
        res_close = resp.answer("close the notes, close the calculator please")
        assert notes.active_mode is False
        assert closed_apps == ["notepad", "calculator"]
        assert "notepad" in res_close.reply.lower() and "calculator" in res_close.reply.lower()

        # 5) "shrink the calculator" routes cleanly to window shrink control.
        resp.answer("shrink the calculator")
        assert win_calls[-1] == ("calculator", "shrink")

        # 6) Natural "restore ... to original window size" variants resolve clean targets.
        win_calls.clear()
        for phrase in (
            "restore to original window size",
            "restore the calculator to original window size",
            "restore it back to normal size",
            "bring calculator back to original size",
            "put calculator back to original size",
        ):
            resp.answer(phrase)
        assert win_calls == [
            ("", "restore"),
            ("calculator", "restore"),
            ("", "restore"),
            ("calculator", "restore"),
            ("calculator", "restore"),
        ]
    finally:
        bridge.close()
