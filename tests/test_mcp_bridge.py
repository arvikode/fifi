"""Tests for MCP tool bridge compaction, safety filtering, and responder routing."""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from mcp.types import CallToolResult, TextContent

from fifi.config import MCPConfig
from fifi.core.memory import UserMemoryStore
from fifi.core.notes import NoteManager
from fifi.core.responder import _UNVERIFIED_ACTION_CLAIM_RE, FifiResponder
from fifi.core.skills import SkillKnowledgeStore
from fifi.providers.base import ChatMessage, LLMResponse, ToolCall, ToolDefinition
from fifi.providers.tts_common import clean_for_speech
from fifi.tools import desktop_harness
from fifi.tools.mcp_bridge import (
    PLAYWRIGHT_ALLOWED_TOOLS,
    MCPToolBridge,
    _coerce_tool_args,
    _compact_tool_schema,
    _mark_chrome_clean_exit,
    _playwright_snapshot_needs_settle,
    _prune_aria_yaml_lines,
    compact_playwright_output,
    compact_windows_output,
    default_playwright_mcp_root,
    match_aria_ref_for_target,
    match_playwright_page_item,
    normalize_mcp_result,
    parse_playwright_snapshot,
    resolve_playwright_mcp_command,
)
from fifi.tools.screen import ScreenAwarenessEngine


class _ScriptedLLM:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[list[ChatMessage], list[ToolDefinition] | None]] = []

    def healthcheck(self) -> bool:
        return True

    def chat(
        self,
        messages: list[ChatMessage],
        tools: list[ToolDefinition] | None = None,
    ) -> LLMResponse:
        self.calls.append((list(messages), tools))
        if not self._responses:
            return LLMResponse(content="Done.", model="fake-llm")
        return self._responses.pop(0)


def _make_responder(
    tmp_path: Path, llm: _ScriptedLLM, bridge: MCPToolBridge
) -> FifiResponder:
    return FifiResponder(
        llm=llm,
        memory=UserMemoryStore(path=tmp_path / "memory.json"),
        browser=None,
        screen=None,
        skills=SkillKnowledgeStore(user_dir=tmp_path / "skills"),
        notes=NoteManager(notes_dir=tmp_path / "notes"),
        mcp_bridge=bridge,
    )


def test_compact_playwright_output_strips_code_and_prunes_snapshot(tmp_path: Path) -> None:
    snap_dir = tmp_path / "snapshots"
    snap_dir.mkdir(parents=True)
    for idx in range(10):
        f = snap_dir / f"page-2026-01-01T00-00-0{idx}.yml"
        f.write_text('- heading "Old"\n', encoding="utf-8")
        os.utime(f, (1000 + idx, 1000 + idx))

    latest = snap_dir / "page-2026-01-01T00-00-99.yml"
    lines = [
        '- generic [ref=e1]:',
        '  - heading "Example Domain" [level=1] [ref=e2]',
        '  - generic: decorative filler text line without interactive role',
        '  - textbox "Search box" [ref=e3]',
        '  - button "Submit Query" [ref=e4]',
        '  - link "Learn more" [ref=e5]:',
        '    - /url: https://www.iana.org/help/example-domains',
    ]
    for n in range(10, 80):
        lines.append(f'  - generic: non interactive filler item number {n}')
    latest.write_text("\n".join(lines), encoding="utf-8")
    os.utime(latest, (5000, 5000))

    raw = (
        "### Ran Playwright code\n"
        "```js\nawait page.goto('https://example.com');\n```\n"
        "- Page URL: https://example.com/\n"
        f"- [Snapshot]({latest})"
    )
    compact = compact_playwright_output(raw, snapshot_dir=snap_dir, max_chars=900)

    assert "Ran Playwright code" not in compact
    assert "await page.goto" not in compact
    assert '[ref=e2]' in compact
    assert '[ref=e3]' in compact
    assert '[ref=e4]' in compact
    assert '[ref=e5]' in compact
    assert len(compact) <= 900
    assert len(list(snap_dir.glob("page-*.yml"))) <= 8


def test_compact_windows_output_unwraps_fastmcp_list_and_budgets() -> None:
    wrapped = '["Window: Calculator\\nButton [1]: Five\\nButton [2]: Equals"]'
    unwrapped = compact_windows_output(wrapped, max_chars=500)
    assert unwrapped == "Window: Calculator\nButton [1]: Five\nButton [2]: Equals"

    long_raw = "\n".join(f"Control [{i}]: Item label text number {i}" for i in range(120))
    budgeted = compact_windows_output(long_raw, max_chars=450, max_lines=12)
    assert len(budgeted) <= 450
    assert "more lines omitted" in budgeted


def test_normalize_mcp_result_handles_error_and_text() -> None:
    err_res = CallToolResult(
        content=[TextContent(type="text", text="element detached")],
        isError=True,
    )
    assert normalize_mcp_result("playwright", "browser_click", err_res) == (
        "MCP tool error: element detached"
    )

    ok_res = CallToolResult(
        content=[
            TextContent(
                type="text",
                text="### Ran Playwright code\n```js\nx()\n```\nClicked button.",
            )
        ],
        isError=False,
    )
    assert normalize_mcp_result("playwright", "browser_click", ok_res) == "Clicked button."


def test_coerce_tool_args_normalizes_small_llm_quirks() -> None:
    pw_click = _coerce_tool_args("playwright", "browser_click", {"ref": "e13"})
    assert pw_click == {"target": "e13"}

    pw_type = _coerce_tool_args(
        "playwright", "browser_type", {"ref": "e5", "text": "hello", "submit": "true"}
    )
    assert pw_type == {"target": "e5", "text": "hello", "submit": True}

    win_click = _coerce_tool_args(
        "windows",
        "Click",
        {"label": "7", "clicks": "2", "wheel_times": "4", "clear": "true"},
    )
    assert win_click == {"label": 7, "clicks": 2, "wheel_times": 4, "clear": True}


def test_mcp_bridge_allowlist_and_command_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = MCPConfig(
        enabled=True,
        windows_tools=["Snapshot", "PowerShell", "Registry", "App", "Click"],
        playwright_user_data_dir=tmp_path / "profile",
        playwright_output_dir=tmp_path / "snaps",
    )
    bridge = MCPToolBridge(cfg)
    try:
        assert bridge.is_tool("browser_navigate") is True
        assert bridge.is_tool("win_snapshot") is True
        assert bridge.is_tool("win_app") is True
        assert bridge.is_tool("win_click") is True
        assert bridge.is_tool("win_powershell") is False
        assert bridge.is_tool("win_power_shell") is False
        assert bridge.is_tool("win_registry") is False
        assert bridge.call_tool("win_powershell", {"command": "whoami"}) == (
            "MCP tool 'win_powershell' is not enabled."
        )

        pw_only = bridge.tool_definitions(include_playwright=True, include_windows=False)
        assert [t.name for t in pw_only] == list(PLAYWRIGHT_ALLOWED_TOOLS)

        win_only = bridge.tool_definitions(include_playwright=False, include_windows=True)
        assert all(t.name.startswith("win_") for t in win_only)
        assert {t.name for t in win_only} == {"win_snapshot", "win_app", "win_click"}
    finally:
        bridge.close()

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert default_playwright_mcp_root() == tmp_path / "fifi" / "mcp"
    fake_bin = tmp_path / "fifi" / "mcp" / "node_modules" / ".bin" / "playwright-mcp.cmd"
    fake_bin.parent.mkdir(parents=True)
    fake_bin.write_text("@echo off\r\n", encoding="utf-8")
    assert resolve_playwright_mcp_command() == [str(fake_bin)]
    assert resolve_playwright_mcp_command("custom-pw.cmd") == ["custom-pw.cmd"]


def test_responder_mcp_fast_paths_and_scoped_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = MCPConfig(
        enabled=True,
        playwright_user_data_dir=tmp_path / "profile",
        playwright_output_dir=tmp_path / "snaps",
    )
    bridge = MCPToolBridge(cfg)
    calls: list[tuple[str, dict[str, Any]]] = []

    def _fake_call(name: str, arguments: dict[str, Any] | None = None) -> str:
        args = dict(arguments or {})
        calls.append((name, args))
        return f"Executed {name} cleanly."

    monkeypatch.setattr(bridge, "call_tool", _fake_call)
    llm = _ScriptedLLM([])
    responder = _make_responder(tmp_path, llm, bridge)
    try:
        scoped = responder._tools_for_turn("open youtube")
        scoped_names = {t.name for t in scoped}
        assert "browser_navigate" in scoped_names
        assert "win_snapshot" not in scoped_names
        assert len(scoped) <= 20

        desktop_scoped = responder._tools_for_turn("switch to notepad window")
        desktop_names = {t.name for t in desktop_scoped}
        assert "win_snapshot" in desktop_names
        assert "browser_navigate" not in desktop_names
        assert len(desktop_scoped) <= 20

        r1 = responder.answer("open youtube")
        assert calls[-1] == ("browser_navigate", {"url": "https://www.youtube.com"})
        assert "Executed browser_navigate" in r1.reply

        r2 = responder.answer("search google for playwright mcp")
        assert calls[-1] == (
            "browser_navigate",
            {"url": "https://www.google.com/search?q=playwright+mcp"},
        )
        assert "Executed browser_navigate" in r2.reply

        r3 = responder.answer("open a new tab")
        assert calls[-1] == ("browser_tabs", {"action": "new"})
        assert "Executed browser_tabs" in r3.reply
    finally:
        bridge.close()


def test_responder_mcp_snapshot_to_click_chaining(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = MCPConfig(
        enabled=True,
        playwright_user_data_dir=tmp_path / "profile",
        playwright_output_dir=tmp_path / "snaps",
    )
    bridge = MCPToolBridge(cfg)
    calls: list[tuple[str, dict[str, Any]]] = []

    def _fake_call(name: str, arguments: dict[str, Any] | None = None) -> str:
        args = dict(arguments or {})
        calls.append((name, args))
        if name == "browser_snapshot":
            return '- heading "Example Domain" [ref=e2]\n- link "Learn more" [ref=e12]'
        if name == "browser_click":
            return "Clicked link 'Learn more'."
        return "Done."

    monkeypatch.setattr(bridge, "call_tool", _fake_call)
    llm = _ScriptedLLM(
        [
            LLMResponse(
                tool_calls=[ToolCall(id="c1", name="browser_snapshot", arguments={})],
                model="fake-llm",
            ),
            LLMResponse(
                tool_calls=[ToolCall(id="c2", name="browser_click", arguments={"target": "e12"})],
                model="fake-llm",
            ),
            LLMResponse(content="I clicked Learn more in Chrome.", model="fake-llm"),
        ]
    )
    responder = _make_responder(tmp_path, llm, bridge)
    try:
        res = responder.answer("click Learn more on the current chrome page")
        assert calls == [
            ("browser_snapshot", {}),
            ("browser_click", {"target": "e12"}),
        ]
        assert "Learn more" in res.reply
        assert len(llm.calls) == 3
        second_round_tool_msg = [m for m in llm.calls[1][0] if m.role == "tool"]
        assert any("[ref=e12]" in m.content for m in second_round_tool_msg)
    finally:
        bridge.close()


def test_compact_inline_yaml_and_match_frame_refs() -> None:
    inline = (
        "### Page\n- Page URL: https://www.iana.org/help/example-domains\n### Snapshot\n"
        "```yaml\n"
        "- generic [active] [ref=e1]:\n"
        + "\n".join(f'  - paragraph [ref=p{i}]: verbose filler line {i}' for i in range(40))
        + '\n  - link "Domains" [ref=f1e9] [cursor=pointer]\n'
        '  - button "Accept" [ref=f1e14]\n'
        "```\n"
    )
    compact = compact_playwright_output(inline, max_chars=900)
    assert '[ref=f1e9]' in compact
    assert '[ref=f1e14]' in compact
    assert match_aria_ref_for_target(inline, "Domains") == "f1e9"
    assert match_aria_ref_for_target(inline, "Accept") == "f1e14"


def test_responder_instant_greetings_capabilities_and_no_idle_filler(tmp_path: Path) -> None:
    class _StreamingChatLLM(_ScriptedLLM):
        def chat_stream(
            self,
            messages: list[ChatMessage],
            tools: list[ToolDefinition] | None = None,
        ) -> Iterator[str]:
            del tools
            self.calls.append((list(messages), None))
            time.sleep(0.08)
            yield "Here is a crisp reply."

    llm = _StreamingChatLLM([])
    responder = FifiResponder(
        llm=llm,
        memory=UserMemoryStore(path=tmp_path / "memory.json"),
        skills=SkillKnowledgeStore(user_dir=tmp_path / "skills"),
        notes=NoteManager(notes_dir=tmp_path / "notes"),
        progress_filler_delay_sec=0.02,
    )

    r_hi = responder.answer("Hi Fifi")
    r_cap = responder.answer("What can you do?")
    r_date = responder.answer("What's the date today?")
    assert r_hi.model == "local-chat"
    assert r_cap.model == "local-chat"
    assert "Today is " in r_date.reply
    assert len(llm.calls) == 0

    chunks = list(responder.answer_stream("Tell me a fun fact"))
    assert chunks == ["Here is a crisp reply."]
    assert not any("One second" in c for c in chunks)


def test_responder_browser_spoken_reply_and_basic_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = MCPConfig(
        enabled=True,
        playwright_user_data_dir=tmp_path / "profile",
        playwright_output_dir=tmp_path / "snaps",
    )
    bridge = MCPToolBridge(cfg)
    calls: list[tuple[str, dict[str, Any]]] = []

    def _fake_call(name: str, arguments: dict[str, Any] | None = None) -> str:
        args = dict(arguments or {})
        calls.append((name, args))
        if name == "browser_tabs" and args.get("action") == "list":
            return (
                "- 0: (current) [Google](https://www.google.com)\n"
                "- 1: [YouTube](https://www.youtube.com)"
            )
        if name == "browser_tabs" and args.get("action") in {"new", "select", "close"}:
            return (
                "### Result\n- 0: [Google](https://www.google.com/)\n"
                "- 1: (current) [](about:blank)\n### Events\n- New console entries: log.txt#L1"
            )
        if name == "browser_navigate":
            return (
                "### Page\n- Page URL: https://www.google.com/\n- Page Title: Google\n"
                '### Snapshot\n  - link "About" [ref=e4] [cursor=pointer]\n'
                '  - link "हिन्दी" [ref=e9]'
            )
        return "### Page\n- Page URL: https://www.google.com/\n- Page Title: Google\nDone."

    monkeypatch.setattr(bridge, "call_tool", _fake_call)
    responder = _make_responder(tmp_path, _ScriptedLLM([]), bridge)
    try:
        r_open = responder.answer("So can you open browser?")
        assert r_open.reply == "Opened Chrome in Chrome."
        assert "###" not in r_open.reply
        assert "[ref=" not in r_open.reply

        r_back = responder.answer("go back")
        assert calls[-1] == ("browser_navigate_back", {})
        assert "Went back" in r_back.reply

        r_ref = responder.answer("refresh the page")
        assert calls[-1] == ("browser_press_key", {"key": "F5"})
        assert "Refreshed" in r_ref.reply

        r_scr = responder.answer("scroll down")
        assert calls[-1] == ("browser_press_key", {"key": "PageDown"})
        assert "Scrolled down" in r_scr.reply

        r_tab = responder.answer("next tab")
        assert calls[-1] == ("browser_tabs", {"action": "select", "index": 1})
        assert r_tab.reply == "Switched to YouTube."
    finally:
        bridge.close()


def test_responder_and_mcp_window_maximize_minimize_fullscreen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded: list[tuple[str, str]] = []

    def _fake_win_ctrl(target: str, action: str) -> str:
        recorded.append((target, action))
        return f"OK {action} {target or 'active'}."

    monkeypatch.setattr("fifi.core.responder.control_desktop_window", _fake_win_ctrl)
    monkeypatch.setattr("fifi.tools.mcp_bridge.control_desktop_window", _fake_win_ctrl)

    cfg = MCPConfig(
        enabled=True,
        playwright_user_data_dir=tmp_path / "profile",
        playwright_output_dir=tmp_path / "snaps",
    )
    bridge = MCPToolBridge(cfg)
    responder = _make_responder(tmp_path, _ScriptedLLM([]), bridge)
    try:
        assert "maximize calculator" in responder.answer("Maximize the calculator").reply
        assert "fullscreen calculator" in (
            responder.answer("put the calculator in full screen mode").reply
        )
        assert "minimize active" in responder.answer("minimize this window").reply
        assert "snap_right chrome" in responder.answer("snap chrome to the right").reply
        assert bridge.call_tool("win_app", {"mode": "maximize", "name": "calculator"}) == (
            "OK maximize calculator."
        )
        assert recorded == [
            ("calculator", "maximize"),
            ("calculator", "fullscreen"),
            ("", "minimize"),
            ("chrome", "snap_right"),
            ("calculator", "maximize"),
        ]
    finally:
        bridge.close()


def test_clean_for_speech_strips_aria_snapshot_tags() -> None:
    raw = (
        "### Page\n- Page URL: https://www.google.com/\n- Page Title: Google\n"
        '### Snapshot\n- link "About" [ref=e4] [cursor=pointer]'
    )
    spoken = clean_for_speech(raw)
    assert "###" not in spoken
    assert "[ref=" not in spoken
    assert "Page URL" not in spoken
    assert "Google" in spoken


def test_chrome_clean_exit_cdp_reuse_and_fullscreen_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefs = tmp_path / "profile" / "Default" / "Preferences"
    prefs.parent.mkdir(parents=True)
    prefs.write_text(
        json.dumps({"profile": {"exit_type": "Crashed", "exited_cleanly": False}}),
        encoding="utf-8",
    )
    _mark_chrome_clean_exit(tmp_path / "profile")
    repaired = json.loads(prefs.read_text(encoding="utf-8"))
    assert repaired["profile"]["exit_type"] == "Normal"
    assert repaired["profile"]["exited_cleanly"] is True

    fake_bin = tmp_path / "playwright-mcp.cmd"
    fake_bin.write_text("@echo off\r\n", encoding="utf-8")

    cfg = MCPConfig(
        enabled=True,
        playwright_command=str(fake_bin),
        playwright_user_data_dir=tmp_path / "profile",
        playwright_output_dir=tmp_path / "snaps",
        playwright_window_mode="fullscreen",
        playwright_cdp_url="http://127.0.0.1:9222",
    )
    bridge = MCPToolBridge(cfg)
    try:
        monkeypatch.setattr("fifi.tools.mcp_bridge._cdp_endpoint_reachable", lambda _u: False)
        spec_new = bridge._build_spec("playwright")
        assert spec_new is not None
        assert "--config" in spec_new.params.args
        assert "--user-data-dir" in spec_new.params.args
        cfg_file = Path(spec_new.params.args[spec_new.params.args.index("--config") + 1])
        loaded = json.loads(cfg_file.read_text(encoding="utf-8"))
        launch_args = loaded["browser"]["launchOptions"]["args"]
        assert "--start-fullscreen" in launch_args
        assert "--remote-debugging-port=9222" in launch_args
        assert loaded["browser"]["contextOptions"] == {"viewport": None}

        monkeypatch.setattr("fifi.tools.mcp_bridge._cdp_endpoint_reachable", lambda _u: True)
        spec_reuse = bridge._build_spec("playwright")
        assert spec_reuse is not None
        assert "--cdp-endpoint" in spec_reuse.params.args
        assert "--user-data-dir" not in spec_reuse.params.args
    finally:
        bridge.close()

    # Verify explicit "open youtube in full screen mode" toggles fullscreen via responder.
    win_calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "fifi.core.responder.control_desktop_window",
        lambda tgt, act: win_calls.append((tgt, act)) or "Toggled fullscreen.",
    )
    bridge2 = MCPToolBridge(cfg)
    monkeypatch.setattr(bridge2, "call_tool", lambda n, a=None: "Executed.")
    responder = _make_responder(tmp_path, _ScriptedLLM([]), bridge2)
    try:
        r = responder.answer("open youtube in full screen mode")
        assert win_calls == [("chrome", "fullscreen")]
        assert "Executed" in r.reply or "Opened youtube" in r.reply
    finally:
        bridge2.close()


def test_close_browser_fast_path_and_automation_infobar_suppressed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_bin = tmp_path / "playwright-mcp.cmd"
    fake_bin.write_text("@echo off\r\n", encoding="utf-8")

    cfg = MCPConfig(
        enabled=True,
        playwright_command=str(fake_bin),
        playwright_user_data_dir=tmp_path / "profile",
        playwright_output_dir=tmp_path / "snaps",
        playwright_cdp_url="http://127.0.0.1:9222",
    )
    bridge = MCPToolBridge(cfg)
    monkeypatch.setattr("fifi.tools.mcp_bridge._cdp_endpoint_reachable", lambda _u: False)
    spec = bridge._build_spec("playwright")
    assert spec is not None
    cfg_file = Path(spec.params.args[spec.params.args.index("--config") + 1])
    loaded = json.loads(cfg_file.read_text(encoding="utf-8"))
    ignore_args = loaded["browser"]["launchOptions"]["ignoreDefaultArgs"]
    assert "--enable-automation" in ignore_args
    assert "--disable-blink-features=AutomationControlled" in ignore_args

    calls: list[tuple[str, dict[str, Any] | None]] = []
    monkeypatch.setattr(
        bridge,
        "call_tool",
        lambda name, args=None: calls.append((name, args)) or "Closed the browser.",
    )
    llm = _ScriptedLLM([])
    responder = _make_responder(tmp_path, llm, bridge)
    try:
        reply = responder.answer("Close the browser")
        assert llm.calls == []
        assert calls and calls[0][0] == "browser_close"
        assert "Closed" in reply.reply or "closed" in reply.reply.lower()
    finally:
        bridge.close()


def test_compact_tool_schema_prunes_bloat_and_flattens_anyof() -> None:
    raw = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "mode": {
                "type": "string",
                "description": "M" * 120,
                "default": "launch",
            },
            "coordinate": {
                "anyOf": [
                    {"type": "array", "items": {"type": "integer"}},
                    {"type": "null"},
                ],
                "description": "Screen coordinate tuple.",
            },
        },
        "required": ["mode"],
    }
    compacted = _compact_tool_schema(raw)
    assert "additionalProperties" not in compacted
    props = compacted["properties"]
    assert len(props["mode"]["description"]) <= 68
    assert "anyOf" not in props["coordinate"]
    assert props["coordinate"]["type"] == "array"
    assert compacted["required"] == ["mode"]


class _HTTP400LLM(_ScriptedLLM):
    def __init__(
        self,
        responses: list[LLMResponse],
        *,
        fail_when_tools: bool = True,
        always_fail: bool = False,
    ) -> None:
        super().__init__(responses)
        self._fail_when_tools = fail_when_tools
        self._always_fail = always_fail

    def chat(
        self,
        messages: list[ChatMessage],
        tools: list[ToolDefinition] | None = None,
    ) -> LLMResponse:
        self.calls.append((list(messages), tools))
        if self._always_fail or (self._fail_when_tools and tools is not None):
            req = httpx.Request("POST", "http://127.0.0.1:11434/api/chat")
            resp = httpx.Response(400, json={"error": "context length exceeded"})
            raise httpx.HTTPStatusError("400 Bad Request", request=req, response=resp)
        if not self._responses:
            return LLMResponse(content="Done.", model="gemma4:e2b")
        return self._responses.pop(0)


def test_http_400_context_overflow_never_reports_ollama_offline(tmp_path: Path) -> None:
    bridge = MCPToolBridge(MCPConfig(enabled=False))
    # 1) _run_llm_turn recovers via compact tools=None retry and never returns model="offline".
    llm_retry = _HTTP400LLM([LLMResponse(content="Compact recovery ok.", model="gemma4:e2b")])
    r1 = _make_responder(tmp_path, llm_retry, bridge)
    res1 = r1.answer("Explain how electric motors work")
    assert "Compact recovery ok." in res1.reply
    assert res1.model != "offline"
    assert "Ollama is running" not in res1.reply

    # 2) Even when every retry returns HTTP 400, report context overflow, not offline.
    llm_fail = _HTTP400LLM([], always_fail=True)
    deep_fail = _HTTP400LLM([], always_fail=True)
    r2 = FifiResponder(
        llm=llm_fail,
        deep_llm=deep_fail,
        memory=UserMemoryStore(path=tmp_path / "mem2.json"),
        browser=None,
        screen=None,
        skills=SkillKnowledgeStore(user_dir=tmp_path / "skills2"),
        notes=NoteManager(notes_dir=tmp_path / "notes2"),
        mcp_bridge=bridge,
    )
    res2 = r2.answer("Explain how electric motors work")
    assert res2.model != "offline"
    assert "Ollama is running" not in res2.reply

    deep_resp, _outcomes, deep_model = r2._run_deep_brain(
        "No, I meant full screen",
        [ChatMessage(role="system", content="base system")],
        [],
    )
    assert deep_model != "offline"
    assert "Ollama is running" not in deep_resp.content
    bridge.close()


def test_is_window_maximized_avoids_win32gui_iszoomed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "win32gui", SimpleNamespace())
    assert desktop_harness._is_window_maximized(0) is False


def test_win_app_coerces_app_name_and_action_aliases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _coerce_tool_args(
        "windows", "App", {"app_name": "Calculator", "action": "maximize"}
    ) == {
        "name": "Calculator",
        "mode": "maximize",
    }
    recorded: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "fifi.tools.mcp_bridge.control_desktop_window",
        lambda target, action: recorded.append((target, action)) or f"OK {action} {target}.",
    )
    bridge = MCPToolBridge(
        MCPConfig(
            enabled=True,
            playwright_enabled=False,
            windows_enabled=True,
            playwright_user_data_dir=tmp_path / "profile",
            playwright_output_dir=tmp_path / "snaps",
        )
    )
    try:
        out = bridge.call_tool("win_app", {"app_name": "Calculator", "mode": "fullscreen"})
        assert out == "OK fullscreen Calculator."
        assert recorded == [("Calculator", "fullscreen")]
    finally:
        bridge.close()


def test_bring_into_view_filler_open_and_win_app_launch_reuses_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    focused: list[str] = []
    opened: list[str] = []
    bridge = MCPToolBridge(
        MCPConfig(
            enabled=True,
            playwright_enabled=True,
            windows_enabled=True,
            playwright_user_data_dir=tmp_path / "profile",
            playwright_output_dir=tmp_path / "snaps",
        )
    )
    pw_calls: list[tuple[str, dict[str, Any] | None]] = []
    monkeypatch.setattr(
        bridge,
        "call_tool",
        lambda name, args=None: pw_calls.append((name, args)) or "Opened Chrome.",
    )
    llm = _ScriptedLLM([])
    responder = FifiResponder(
        llm=llm,
        memory=UserMemoryStore(path=tmp_path / "memory.json"),
        skills=SkillKnowledgeStore(user_dir=tmp_path / "skills"),
        notes=NoteManager(notes_dir=tmp_path / "notes"),
        mcp_bridge=bridge,
        app_opener=lambda app: opened.append(app) or f"Opened {app}.",
        window_focuser=lambda tgt: focused.append(tgt) or 101,
    )
    try:
        r1 = responder.answer("Bring the calculator into view")
        r2 = responder.answer("Bring the calculator interview")
        assert "Switched to calculator" in r1.reply
        assert "Switched to calculator" in r2.reply
        assert opened == []
        assert focused == ["calculator", "calculator"]

        r3 = responder.answer("Open, uh, browser")
        r4 = responder.answer("Open Broza")
        assert len(pw_calls) == 2
        assert pw_calls[0][0] == "browser_navigate"
        assert pw_calls[1][0] == "browser_navigate"
        assert "Chrome" in r3.reply
        assert "Chrome" in r4.reply
        assert llm.calls == []
    finally:
        bridge.close()

    # Also verify MCP win_app with omitted mode focuses an existing open window instead of launch.
    bridge2 = MCPToolBridge(
        MCPConfig(
            enabled=True,
            playwright_enabled=False,
            windows_enabled=True,
            playwright_user_data_dir=tmp_path / "profile2",
            playwright_output_dir=tmp_path / "snaps2",
        )
    )
    try:
        monkeypatch.setattr("fifi.tools.mcp_bridge.focus_window_reliable", lambda tgt: 555)
        out = bridge2.call_tool("win_app", {"app_name": "Calculator"})
        assert "Brought your open Calculator window into view" in out
    finally:
        bridge2.close()


def test_multi_window_close_disambiguation_and_open_count(tmp_path: Path) -> None:
    open_windows: list[tuple[int, str, str]] = [
        (111, "Calculator", "applicationframehost.exe"),
        (222, "Calculator", "applicationframehost.exe"),
    ]
    closed_hwnds: list[int] = []

    def fake_closer(hwnd: int) -> bool:
        closed_hwnds.append(hwnd)
        open_windows[:] = [w for w in open_windows if w[0] != hwnd]
        return True

    bridge = MCPToolBridge(MCPConfig(enabled=False))
    responder = FifiResponder(
        llm=_ScriptedLLM([]),
        memory=UserMemoryStore(path=tmp_path / "memory.json"),
        skills=SkillKnowledgeStore(user_dir=tmp_path / "skills"),
        notes=NoteManager(notes_dir=tmp_path / "notes"),
        mcp_bridge=bridge,
        app_closer=lambda app: f"Fallback closed {app}.",
        window_lister=lambda tgt: list(open_windows) if "calc" in tgt.lower() else [],
        window_closer=fake_closer,
    )
    try:
        cnt = responder.answer("Is there one more calculator?")
        assert "2 calculator windows open" in cnt.reply

        ask = responder.answer("Close the calculator")
        assert "2 calculator windows open" in ask.reply
        assert closed_hwnds == []

        pick = responder.answer("the second one")
        assert closed_hwnds == [222]
        assert "second" in pick.reply and "1 still open" in pick.reply

        # Re-open a 2nd window and test closing both after prompt.
        open_windows.append((333, "Calculator", "applicationframehost.exe"))
        ask2 = responder.answer("Close the calculator")
        assert "2 calculator windows open" in ask2.reply
        both = responder.answer("both")
        assert sorted(closed_hwnds) == [111, 222, 333]
        assert "Closed all 2 calculator windows" in both.reply
    finally:
        bridge.close()


def test_active_site_youtube_search_duckduckgo_default_and_captcha_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = MCPConfig(
        enabled=True,
        playwright_user_data_dir=tmp_path / "profile",
        playwright_output_dir=tmp_path / "snaps",
    )
    bridge = MCPToolBridge(cfg)
    nav_calls: list[tuple[str, dict[str, Any]]] = []
    fg_title = ["YouTube - Google Chrome"]

    def _fake_call(name: str, arguments: dict[str, Any] | None = None) -> str:
        args = dict(arguments or {})
        nav_calls.append((name, args))
        url = str(args.get("url") or "")
        if "google.com/search" in url and "blocked" in url:
            return (
                "### Page\n"
                "- Page URL: https://www.google.com/sorry/index?continue=https://www.google.com\n"
                "- Page Title: https://www.google.com/search?q=blocked\n"
                "### Snapshot\n- checkbox \"I'm not a robot\" [ref=e2]\n"
            )
        return f"### Page\n- Page URL: {url}\n- Page Title: Results\n### Snapshot\n"

    monkeypatch.setattr(bridge, "call_tool", _fake_call)
    monkeypatch.setattr(bridge, "is_tool", lambda n: n.startswith(("browser_", "win_")))

    screen = ScreenAwarenessEngine(
        fg_fn=lambda: (404, fg_title[0], "chrome.exe", (0, 0, 1200, 800)),
        windows_fn=lambda _o, _l: [fg_title[0]],
        uia_fn=lambda _h: [],
    )
    screen.refresh_now()
    deep_calls: list[str] = []

    class _DeepShouldNotBypassCaptcha:
        model_name = "gemma4:e2b"

        def chat(self, *_a: object, **_k: object) -> Any:
            deep_calls.append("called")
            raise AssertionError("Deep brain must not run on CAPTCHA blocks")

    responder = FifiResponder(
        llm=_ScriptedLLM([]),
        deep_llm=_DeepShouldNotBypassCaptcha(),  # type: ignore[arg-type]
        memory=UserMemoryStore(path=tmp_path / "memory.json"),
        screen=screen,
        skills=SkillKnowledgeStore(user_dir=tmp_path / "skills"),
        notes=NoteManager(notes_dir=tmp_path / "notes"),
        mcp_bridge=bridge,
    )
    try:
        # 1. Saying "Search for ..." while YouTube is open searches YouTube, NOT Google.
        yt = responder.answer("Search for lo fi music")
        assert nav_calls[-1] == (
            "browser_navigate",
            {"url": "https://www.youtube.com/results?search_query=lo+fi+music"},
        )
        assert "youtube" in yt.reply.lower()

        # 2. Outside YouTube/specific sites, generic search uses DuckDuckGo (no Google bot wall).
        fg_title[0] = "Untitled - Notepad"
        screen.refresh_now()
        ddg = responder.answer("Search for python release notes")
        assert nav_calls[-1] == (
            "browser_navigate",
            {"url": "https://duckduckgo.com/?q=python+release+notes"},
        )
        assert "duckduckgo" in ddg.reply.lower()

        # 3. If a page hits Google /sorry/index or reCAPTCHA, Fifi stops cleanly and informs user.
        cap = responder.answer("Search google for blocked test")
        assert "captcha" in cap.reply.lower() or "human-verification" in cap.reply.lower()
        assert "searching google" not in cap.reply.lower()
        assert deep_calls == []
    finally:
        bridge.close()


def test_youtube_aria_pruning_extraction_and_fuzzy_playback_matching() -> None:
    tabs = "\n".join(
        f'          - tab "Category {i}" [ref=e{70 + i}] [cursor=pointer]' for i in range(22)
    )
    yaml_tree = (
        "- generic [ref=e2]:\n"
        "  - banner [ref=e5]:\n"
        '    - button "Guide" [pressed] [ref=e9] [cursor=pointer]\n'
        '    - link "YouTube Home" [ref=e12] [cursor=pointer]:\n'
        "      - /url: /\n"
        '    - combobox "Search" [ref=e30]\n'
        "  - main [ref=e61]:\n"
        "    - generic [ref=e68]:\n"
        "      - tablist [ref=e70]:\n"
        f"{tabs}\n"
        '      - button "Next" [ref=e179] [cursor=pointer]\n'
        "    - generic [ref=e189]:\n"
        "      - generic [ref=e191]:\n"
        '        - button [pressed] [ref=e196] [cursor=pointer]\n'
        "        - 'link \"Ad: Apple Holiday.\" [ref=e201] [cursor=pointer]':\n"
        "          - /url: /watch?v=XmNUH1bw5Uc\n"
        "        - generic [ref=e221]: Sponsored\n"
        '        - link "Apple India" [ref=e224] [cursor=pointer]:\n'
        "          - /url: /@AppleIndia\n"
        "    - generic [ref=e232]:\n"
        '      - heading [level=3] [ref=e256]:\n'
        '        - link "Bindaas Video Song | Jailer 2 | Rajinikanth 4 minutes, 11 seconds"'
        ' [ref=e257]:\n'
        "          - /url: /watch?v=POgI73j8W48\n"
        "      - group [ref=e260]:\n"
        '        - link "Sun TV" [ref=e263]:\n'
        "          - /url: /@suntv\n"
        '      - button "More actions" [ref=e270]\n'
        '      - heading [level=3] [ref=e296]:\n'
        '        - link "Ashna Surprise Entry | Warner Bros Day 6 16 minutes" [ref=e297]:\n'
        "          - /url: /watch?v=OtZf8tWoKYI\n"
        '      - heading "Shorts" [level=2] [ref=e361]\n'
        "      - generic [ref=e368]:\n"
        '        - heading [level=3] [ref=e379]:\n'
        '          - link "Crazy Short Clip" [ref=e380]:\n'
        "            - /url: /shorts/tKmPczmxFbk\n"
        '      - heading [level=3] [ref=e339]:\n'
        '        - link "Gukesh vs Sindarov | Game 11 | FIDE 2026" [ref=e340]:\n'
        "          - /url: /watch?v=X-EB_tYuEqI\n"
        '      - heading [level=3] [ref=e584]:\n'
        '        - link "Alaakaa Loova (Tamil) Video Song | OM | Dhanush | Sai Pallavi'
        ' 4 minutes, 13 seconds" [ref=e585]:\n'
        "          - /url: /watch?v=srSGDJOz4BM\n"
        "      - heading [level=3] [ref=e899]:\n"
        "        - 'link \"LIVE: World Chess Broadcast\" [ref=e900]':\n"
        "          - /url: /watch?v=DjurPaX-TEc\n"
    )
    pruned = _prune_aria_yaml_lines(yaml_tree, max_lines=30, max_chars=1200)
    assert "[ref=e257]" in pruned
    assert "[ref=e585]" in pruned
    assert "[ref=e900]" in pruned
    assert "Category 21" not in pruned

    raw_doc = (
        "### Page\n"
        "- Page URL: https://www.youtube.com/\n"
        "- Page Title: YouTube\n"
        f"```yaml\n{yaml_tree}\n```"
    )
    url, title, items = parse_playwright_snapshot(raw_doc)
    assert url == "https://www.youtube.com/"
    assert title == "YouTube"

    m_alakalua = match_playwright_page_item(items, query="Alakalua", ordinal=3)
    assert m_alakalua is not None and m_alakalua.ref == "e585"

    # Guard: single-letter words like 'a' in unrelated titles must not outscore real matches.
    m_actor = match_playwright_page_item(items, query="featuring Sai Pallavi")
    assert m_actor is not None and m_actor.ref == "e585"

    m_first = match_playwright_page_item(items, query="", ordinal=1)
    assert m_first is not None and m_first.ref == "e257"

    m_third = match_playwright_page_item(items, query="", ordinal=3)
    assert m_third is not None and m_third.ref == "e340"

    assert match_aria_ref_for_target(yaml_tree, "Alakalua") == "e585"
    assert _playwright_snapshot_needs_settle(
        "- Page URL: https://www.youtube.com/results?search_query=go+easy",
        "- banner [ref=f4e3]:\n  - searchbox [ref=f4e5]",
    )
    assert not _playwright_snapshot_needs_settle(
        "- Page URL: https://www.google.com/sorry/index",
        '- checkbox "I\'m not a robot" [ref=e2]',
    )


def test_mcp_browser_playback_ordinal_named_screen_context_and_no_hallucination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snap_dir = tmp_path / "snaps"
    snap_dir.mkdir(parents=True)
    snap_yml = snap_dir / "page-2026-12-07T15-12-59-858Z.yml"
    snap_yml.write_text(
        "- main [ref=e61]:\n"
        '  - heading [level=3] [ref=e256]:\n'
        '    - link "Go Easy - Dua Lipa 3 minutes, 12 seconds" [ref=e257]:\n'
        "      - /url: /watch?v=go_easy_1\n"
        '  - heading [level=3] [ref=e296]:\n'
        '    - link "Second Track Live 4 minutes" [ref=e297]:\n'
        "      - /url: /watch?v=second_2\n"
        '  - heading [level=3] [ref=e584]:\n'
        '    - link "Alaakaa Loova (Tamil) Video Song | OM 4 minutes, 13 seconds" [ref=e585]:\n'
        "      - /url: /watch?v=srSGDJOz4BM\n",
        encoding="utf-8",
    )

    cfg = MCPConfig(
        enabled=True,
        playwright_user_data_dir=tmp_path / "profile",
        playwright_output_dir=snap_dir,
    )
    bridge = MCPToolBridge(cfg)
    calls: list[tuple[str, dict[str, Any]]] = []

    def _fake_call(name: str, arguments: dict[str, Any] | None = None) -> str:
        args = dict(arguments or {})
        calls.append((name, args))
        if name in {"browser_navigate", "browser_snapshot"}:
            return (
                "### Page\n"
                "- Page URL: https://www.youtube.com/results?search_query=Dua+Lipa+Go+Easy\n"
                "- Page Title: Dua Lipa Go Easy - YouTube\n"
                "### Snapshot\n"
                f"- [Snapshot]({snap_yml})\n"
            )
        if name == "browser_click":
            return (
                "### Page\n"
                "- Page URL: https://www.youtube.com/watch?v=playing\n"
                "- Page Title: Playing Video - YouTube\n"
            )
        return "Done."

    monkeypatch.setattr(bridge, "call_tool", _fake_call)
    monkeypatch.setattr(bridge, "is_tool", lambda n: n.startswith(("browser_", "win_")))

    screen = ScreenAwarenessEngine(
        browser_reader=bridge.capture_browser_context,
        fg_fn=lambda: (404, "YouTube - Google Chrome", "chrome.exe", (0, 0, 1200, 800)),
        windows_fn=lambda _o, _l: ["YouTube - Google Chrome"],
        uia_fn=lambda _h: [],
    )
    # Hallucinated LLM responses without tool calls must be intercepted, never spoken verbatim.
    halluc_llm = _ScriptedLLM(
        [
            LLMResponse(content="Playing the first song now.", model="gemma4:e2b"),
            LLMResponse(content="Visible items shown.", model="gemma4:e2b"),
        ]
    )
    responder = FifiResponder(
        llm=halluc_llm,
        memory=UserMemoryStore(path=tmp_path / "memory.json"),
        screen=screen,
        skills=SkillKnowledgeStore(user_dir=tmp_path / "skills"),
        notes=NoteManager(notes_dir=tmp_path / "notes"),
        mcp_bridge=bridge,
    )
    try:
        r_named = responder.answer("Play the third song that says Alakalua")
        assert r_named.model == "local-browser"
        assert ("browser_click", {"target": "e585"}) in calls
        assert "Alaakaa Loova" in r_named.reply

        # Live screen engine must now hold rendered browser URL, title & video items, NOT Chrome UI.
        snap_now = screen.latest()
        assert "youtube.com" in snap_now.browser_url
        assert any(el.role == "Video" and "Go Easy" in el.name for el in snap_now.elements)

        calls.clear()
        r_first = responder.answer("Now play the first song")
        assert r_first.model == "local-browser"
        assert ("browser_click", {"target": "e257"}) in calls
        assert "Go Easy" in r_first.reply

        calls.clear()
        r_click = responder.answer("Click the second video")
        assert r_click.model == "local-browser"
        assert ("browser_click", {"target": "e297"}) in calls
        assert "Second Track Live" in r_click.reply

        # Skill prompt adapted for MCP never tells Gemma to call nonexistent browser_skip_ad.
        msgs = responder._build_messages("Play YouTube video")
        assert "browser_skip_ad" not in msgs[0].content

        # Zero-tool hallucination "Playing ..." is blocked by _UNVERIFIED_ACTION_CLAIM_RE.
        assert _UNVERIFIED_ACTION_CLAIM_RE.search("Playing the first song now.")
        enforced_resp, had_tools = responder._enforce_tool_or_honest_reply(
            "Play something",
            [ChatMessage(role="user", content="Play something")],
            LLMResponse(content="Playing the first song now.", model="gemma4:e2b"),
        )
        assert had_tools is False
        assert "checked your live screen" in enforced_resp.content.lower()

        screen_q = responder.answer("What's on the screen?")
        assert "Go Easy" in screen_q.reply or "Visible items" in screen_q.reply
    finally:
        bridge.close()
