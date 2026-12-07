"""Tests for silent background web research, universal skill context, and problem solving."""

from __future__ import annotations

from pathlib import Path

import httpx

from fifi.config import MCPConfig
from fifi.core.memory import UserMemoryStore
from fifi.core.notes import NoteManager
from fifi.core.responder import FifiResponder
from fifi.core.skills import SkillKnowledgeStore
from fifi.providers.base import ChatMessage, LLMResponse, ToolCall, ToolDefinition
from fifi.tools.mcp_bridge import MCPToolBridge
from fifi.tools.web_research import web_research


def test_web_research_searches_ddg_and_extracts_doc_excerpt_skipping_captcha() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "html.duckduckgo.com" in url:
            cap_href = "//duckduckgo.com/l/?uddg=https%3A%2F%2Fdocs.example.com%2Fcaptcha"
            note_href = "//duckduckgo.com/l/?uddg=https%3A%2F%2Fdocs.example.com%2Fnotepad"
            html = (
                '<div class="results">'
                f'<a class="result__a" href="{cap_href}">Blocked Doc</a>'
                '<a class="result__snippet">Verify human first.</a>'
                f'<a class="result__a" href="{note_href}">Notepad Shortcuts</a>'
                '<a class="result__snippet">Use Ctrl+Shift+W to toggle word wrap.</a>'
                "</div>"
            )
            return httpx.Response(200, text=html, headers={"content-type": "text/html"})
        if "docs.example.com/captcha" in url:
            return httpx.Response(
                200,
                text="<html><body>Please complete reCAPTCHA to verify you are human.</body></html>",
                headers={"content-type": "text/html"},
            )
        if "docs.example.com/notepad" in url:
            body = (
                "<html><head><title>Notepad Help</title></head><body>"
                "<nav>Header Nav</nav>"
                "<main><p>Open View menu or press Alt+V then W to toggle Word Wrap in "
                "Windows Notepad quickly and cleanly.</p></main>"
                "</body></html>"
            )
            return httpx.Response(200, text=body, headers={"content-type": "text/html"})
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(_handler)) as client:
        out = web_research("notepad toggle word wrap shortcut", client=client)

    assert "Notepad Shortcuts" in out
    assert "Word Wrap in Windows Notepad" in out
    assert "reCAPTCHA" not in out
    assert "Header Nav" not in out


def test_web_research_parses_yahoo_search_cards() -> None:
    ru = "https%3a%2f%2fsupport.google.com%2fchrome%2fanswer%2f95464"
    yahoo_html = (
        '<div class="algo-sr relsrch Sr">'
        '<div class="compTitle">'
        f'<a href="https://r.search.yahoo.com/_ylt=1/RU={ru}/RK=2/RS=abc">'
        '<h3><span>Browse in Dark mode - Google Chrome Help</span></h3></a></div>'
        '<div class="compText"><p>At the bottom right of a New Tab page, select Customize '
        "Chrome, then choose Dark theme.</p></div></div>"
    )

    def _yahoo_handler(request: httpx.Request) -> httpx.Response:
        if "search.yahoo.com" in str(request.url):
            return httpx.Response(200, text=yahoo_html, headers={"content-type": "text/html"})
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(_yahoo_handler)) as client:
        out = web_research("Chrome dark mode setting", client=client)

    assert "Browse in Dark mode - Google Chrome Help" in out
    assert "https://support.google.com/chrome/answer/95464" in out
    assert "Customize Chrome" in out


def test_universal_skill_always_loaded_and_responder_chains_research_to_action(
    tmp_path: Path, monkeypatch: object
) -> None:
    store = SkillKnowledgeStore(user_dir=tmp_path / "skills")
    ctx = store.select_prompt_context(
        "enable word wrap in this unfamiliar editor",
        active_app="Notepad.exe",
    )
    assert "windows-universal" in ctx
    assert "web_research" in ctx

    hotkeys_sent: list[str] = []
    monkeypatch.setattr(  # type: ignore[attr-defined]
        "fifi.core.responder.send_desktop_hotkey",
        lambda keys: hotkeys_sent.append(keys) or f"Pressed {keys}.",
    )
    monkeypatch.setattr(  # type: ignore[attr-defined]
        "fifi.core.responder.web_research",
        lambda q: f"Docs for {q}: press Alt+Z to toggle word wrap in the View menu.",
    )

    class _ResearchThenActLLM:
        def __init__(self) -> None:
            self.calls: list[list[ChatMessage]] = []

        def healthcheck(self) -> bool:
            return True

        def chat(
            self,
            messages: list[ChatMessage],
            tools: list[ToolDefinition] | None = None,
        ) -> LLMResponse:
            del tools
            self.calls.append(list(messages))
            if len(self.calls) == 1:
                return LLMResponse(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="call_1",
                            name="web_research",
                            arguments={"query": "toggle word wrap shortcut"},
                        )
                    ],
                    model="fake-llm",
                )
            if len(self.calls) == 2:
                return LLMResponse(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="call_2",
                            name="desktop_hotkey",
                            arguments={"keys": "Alt+Z"},
                        )
                    ],
                    model="fake-llm",
                )
            return LLMResponse(content="Word wrap is now toggled on.", model="fake-llm")

    responder = FifiResponder(
        llm=_ResearchThenActLLM(),  # type: ignore[arg-type]
        memory=UserMemoryStore(path=tmp_path / "mem.json"),
        skills=store,
        notes=NoteManager(notes_dir=tmp_path / "notes"),
    )
    res = responder.answer("Turn on word wrap in this editor")
    assert hotkeys_sent == ["Alt+Z"]
    assert "toggled on" in res.reply

    # Confirm web_research is exposed even when MCP bridge filters toolsets.
    bridge = MCPToolBridge(MCPConfig(enabled=True))
    try:
        mcp_responder = FifiResponder(
            llm=_ResearchThenActLLM(),  # type: ignore[arg-type]
            mcp_bridge=bridge,
        )
        tools = mcp_responder._tools_for_turn("figure out how to export this")
        tool_names = {t.name for t in tools}
        assert "web_research" in tool_names
    finally:
        bridge.close()
