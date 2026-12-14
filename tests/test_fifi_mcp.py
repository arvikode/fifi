"""Tests for FifiHarness MCP server (stdio + Streamable HTTP schemas, images, and CLI)."""

from __future__ import annotations

import base64
import ctypes
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import ImageContent, TextContent
from PIL import Image

from fifi.cli import _build_parser, main
from fifi.mcp_server import (
    FifiHarnessMCPServer,
    build_mcp_tools,
    outcome_to_call_result,
    render_mcp_client_config,
)
from fifi.tools import apps as apps_mod
from fifi.tools import fifi_harness as harness_mod
from fifi.tools import screen as screen_mod
from fifi.tools.fifi_harness import FifiHarness, ViewportCapture


def _sample_jpeg(width: int = 120, height: int = 80) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), (40, 80, 120)).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def test_mcp_tool_catalog_and_outcome_image_encoding() -> None:
    tools = build_mcp_tools(include_task_tools=False)
    names = {tool.name for tool in tools}
    assert {
        "inspect_screen",
        "click_screen",
        "drag_screen",
        "scroll_screen",
        "type_text",
        "press_hotkey",
        "window_control",
        "browser_action",
        "calculator_math",
    }.issubset(names)
    assert "start_task" not in names

    with_tasks = build_mcp_tools(include_task_tools=True)
    assert "start_task" in {tool.name for tool in with_tasks}

    jpg = _sample_jpeg()
    harness = FifiHarness(
        capture_fn=lambda: ViewportCapture(jpg, 0, 0, 120, 80),
        fg_fn=lambda: (1, "Desktop", "explorer.exe", (0, 0, 120, 80)),
        windows_fn=lambda _o, _l: ["Desktop"],
        uia_target_fn=lambda *_args: None,
        focus_label_fn=lambda: "",
    )
    server = FifiHarnessMCPServer(harness, trace_pipe=None)

    async def _exercise() -> None:
        listed = await server.list_tools()
        assert len(listed) == len(tools)

        inspect_res = await server.call_tool("inspect_screen", {})
        assert inspect_res.is_error is False
        assert isinstance(inspect_res.content[0], TextContent)
        assert "VIEWPORT RIGHT NOW" in inspect_res.content[0].text
        assert isinstance(inspect_res.content[1], ImageContent)
        assert inspect_res.content[1].mime_type == "image/jpeg"
        assert base64.b64decode(inspect_res.content[1].data) == jpg

        unknown_res = await server.call_tool("nonexistent_tool", {})
        assert unknown_res.is_error is True

        def _boom(_name: str, _args: dict[str, Any]) -> Any:
            raise RuntimeError("boom")

        orig_exec = harness.execute_tool
        harness.execute_tool = _boom  # type: ignore[method-assign]
        try:
            err_res = await server.call_tool("inspect_screen", {})
            assert err_res.is_error is True
            assert isinstance(err_res.content[0], TextContent)
            assert "boom" in err_res.content[0].text
        finally:
            harness.execute_tool = orig_exec  # type: ignore[method-assign]

    closed_count = 0

    def _on_close() -> None:
        nonlocal closed_count
        closed_count += 1

    server._on_close = _on_close
    try:
        anyio.run(_exercise)
    finally:
        server.close()
        server.close()
    assert closed_count == 1

    no_img = outcome_to_call_result(harness_mod.HarnessToolOutcome(text="Only text"))
    assert len(no_img.content) == 1
    assert isinstance(no_img.content[0], TextContent)
    assert server.streamable_http_app() is not None


def test_mcp_stdio_roundtrip_e2e(tmp_path: Path) -> None:
    """Spawn a real stdio MCP server subprocess and invoke tools via mcp.ClientSession."""
    server_script = tmp_path / "stdio_harness_server.py"
    server_script.write_text(
        "\n".join(
            [
                "import io",
                "from PIL import Image",
                "from fifi.mcp_server import FifiHarnessMCPServer",
                "from fifi.tools.fifi_harness import FifiHarness, ViewportCapture",
                "buf = io.BytesIO()",
                "Image.new('RGB', (80, 60), (15, 30, 45)).save(buf, format='JPEG')",
                "jpg = buf.getvalue()",
                "harness = FifiHarness(",
                "    capture_fn=lambda: ViewportCapture(jpg, 0, 0, 80, 60),",
                "    fg_fn=lambda: (5, 'Paint', 'mspaint.exe', (0, 0, 80, 60)),",
                "    windows_fn=lambda _o, _l: ['Paint'],",
                "    uia_target_fn=lambda *_args: None,",
                "    focus_label_fn=lambda: '',",
                ")",
                "srv = FifiHarnessMCPServer(harness, trace_pipe=None)",
                "try:",
                "    srv.run(transport='stdio')",
                "finally:",
                "    srv.close()",
            ]
        ),
        encoding="utf-8",
    )

    async def _run_client() -> None:
        params = StdioServerParameters(
            command=sys.executable,
            args=[str(server_script)],
        )
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            init_res = await session.initialize()
            assert init_res.server_info.name == "fifi-harness"

            tools_res = await session.list_tools()
            tool_names = {t.name for t in tools_res.tools}
            assert "inspect_screen" in tool_names
            assert "drag_screen" in tool_names

            call_res = await session.call_tool("inspect_screen", {})
            assert not call_res.is_error
            assert isinstance(call_res.content[0], TextContent)
            assert "Paint" in call_res.content[0].text
            assert isinstance(call_res.content[1], ImageContent)
            assert base64.b64decode(call_res.content[1].data).startswith(b"\xff\xd8")

    anyio.run(_run_client)


def test_mcp_cli_config_and_win32_fixes(capsys: Any, monkeypatch: Any) -> None:
    parser = _build_parser()
    parsed = parser.parse_args(
        ["mcp", "--transport", "streamable-http", "--port", "9001", "--no-playwright"]
    )
    assert parsed.command == "mcp"
    assert parsed.transport == "streamable-http"
    assert parsed.port == 9001
    assert parsed.no_playwright is True

    cfg_http = render_mcp_client_config(transport="streamable-http", port=9001)
    assert cfg_http["mcpServers"]["fifi-harness"]["url"] == "http://127.0.0.1:9001/mcp"

    assert main(["mcp", "--print-config", "--no-playwright"]) == 0
    printed = json.loads(capsys.readouterr().out)
    cmd_args = printed["mcpServers"]["fifi-harness"]["args"]
    assert cmd_args == ["-m", "fifi.cli", "mcp", "--no-playwright"]

    assert main(["mcp", "--print-config", "--client", "opencode", "--no-playwright"]) == 0
    oc_printed = json.loads(capsys.readouterr().out)
    oc_srv = oc_printed["mcp"]["servers"]["fifi-harness"]
    assert oc_srv["type"] == "local"
    assert oc_srv["protocol"] == "2026-07-28"
    assert oc_srv["command"][1:] == ["-m", "fifi.cli", "mcp", "--no-playwright"]

    # Workspace plugin launcher resolves repo .venv from pluginRoot cwd (cmd.exe /d /c ...).
    plugin_root = Path(__file__).resolve().parent.parent / ".agents" / "plugins" / "fifi-harness"
    plugin_cfg = json.loads((plugin_root / "mcp_config.json").read_text(encoding="utf-8"))
    srv_cfg = plugin_cfg["mcpServers"]["fifi-harness"]
    assert (plugin_root / "scripts" / "launch_mcp.cmd").exists()
    import subprocess

    proc = subprocess.run(
        [srv_cfg["command"], *srv_cfg["args"], "--print-config"],
        cwd=plugin_root,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "fifi-harness" in json.loads(proc.stdout)["mcpServers"]

    # SetCursorPos denial returns False cleanly instead of claiming click/drag succeeded.
    monkeypatch.setattr(harness_mod.sys, "platform", "win32")
    monkeypatch.setattr(screen_mod.sys, "platform", "win32")
    monkeypatch.setattr(
        ctypes,
        "windll",
        SimpleNamespace(user32=SimpleNamespace(SetCursorPos=lambda *_a: 0)),
        raising=False,
    )
    assert harness_mod._perform_win32_mouse_click(100, 100) is False
    assert harness_mod._perform_win32_mouse_drag(100, 100, 200, 200) is False
    assert screen_mod.click_screen_point(100, 100) is False

    # mspaint maps to Windows 11 Store app name 'paint'.
    seen_queries: list[str] = []
    monkeypatch.setattr(apps_mod, "_lookup_app_path_registry", lambda _e: None)
    monkeypatch.setattr(apps_mod.shutil, "which", lambda _e: None)
    monkeypatch.setattr(apps_mod, "_lookup_start_menu_shortcut", lambda _q: None)
    monkeypatch.setattr(
        apps_mod,
        "_lookup_start_apps",
        lambda q: seen_queries.append(q) or ("Paint", r"shell:AppsFolder\Microsoft.Paint!App"),
    )
    resolved = apps_mod.resolve_app_target("mspaint", include_store_apps=True)
    assert resolved == ("Paint", r"shell:AppsFolder\Microsoft.Paint!App")
    assert seen_queries == ["paint"]
