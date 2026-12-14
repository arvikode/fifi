"""Model Context Protocol (MCP) server exposing FifiHarness to any external agent/planner."""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import json
import sys
import threading
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any, Literal

import anyio
from mcp.server.mcpserver import Context, MCPServer
from mcp.types import (
    CallToolResult,
    ContentBlock,
    ImageContent,
    TextContent,
    ToolAnnotations,
)
from mcp.types import (
    Tool as MCPTool,
)

from fifi.config import FifiConfig
from fifi.core.app import _build_core_runtime
from fifi.core.planner_trace import (
    PlannerActionTrace,
    PlannerImageArtifact,
    PlannerTraceEvent,
    compact_text,
    send_trace_to_pipe,
)
from fifi.core.recorder import SessionRecorder
from fifi.core.session_log import SessionLogger
from fifi.tools.fifi_harness import (
    FifiHarness,
    HarnessToolOutcome,
    _looks_like_failure,
    fifi_tool_definitions,
)

_TASK_WRAPPER_TOOLS: frozenset[str] = frozenset(
    {"start_task", "task_status", "resume_task", "cancel_task"}
)
_READ_ONLY_TOOLS: frozenset[str] = frozenset({"inspect_screen", "web_research"})
_OPEN_WORLD_TOOLS: frozenset[str] = frozenset({"browser_action", "web_research"})


def outcome_to_call_result(
    outcome: HarnessToolOutcome,
    *,
    is_error: bool = False,
) -> CallToolResult:
    """Convert one `HarnessToolOutcome` into MCP text + optional JPEG image blocks."""
    blocks: list[ContentBlock] = [TextContent(type="text", text=outcome.text)]
    if outcome.screenshot_jpeg:
        blocks.append(
            ImageContent(
                type="image",
                data=base64.b64encode(outcome.screenshot_jpeg).decode("ascii"),
                mime_type="image/jpeg",
            )
        )
    return CallToolResult(content=blocks, is_error=is_error)


def build_mcp_tools(*, include_task_tools: bool = False) -> list[MCPTool]:
    """Build MCP `Tool` schemas directly from `fifi_tool_definitions()`."""
    tools: list[MCPTool] = []
    for td in fifi_tool_definitions():
        if not include_task_tools and td.name in _TASK_WRAPPER_TOOLS:
            continue
        is_ro = td.name in _READ_ONLY_TOOLS
        annotations = ToolAnnotations(
            read_only_hint=is_ro,
            destructive_hint=False if is_ro else None,
            open_world_hint=td.name in _OPEN_WORLD_TOOLS,
        )
        tools.append(
            MCPTool(
                name=td.name,
                description=td.description,
                input_schema=dict(td.parameters),
                annotations=annotations,
            )
        )
    return tools


class FifiHarnessMCPServer(MCPServer):
    """MCP server wrapping `FifiHarness` so any agent or planner can drive Windows/browser."""

    def __init__(
        self,
        harness: FifiHarness,
        *,
        include_task_tools: bool = False,
        trace_pipe: str | None = "fifi-planner-debug-trace",
        on_close: Callable[[], None] | None = None,
        lifespan: Callable[[MCPServer[Any]], Any] | None = None,
    ) -> None:
        super().__init__(
            name="fifi-harness",
            title="Fifi Desktop & Browser Harness",
            instructions=(
                "Use inspect_screen first to see the live desktop/window screenshot and UIA "
                "tree, then call click_screen, drag_screen, scroll_screen, type_text, "
                "press_hotkey, window_control, browser_action, or calculator_math cleanly."
            ),
            lifespan=lifespan,
        )
        self._harness = harness
        self._include_task_tools = include_task_tools
        self._trace_pipe = trace_pipe
        self._on_close = on_close
        self._lock = threading.Lock()
        self._closed = False
        self._step_seq = 0
        self._tools = build_mcp_tools(include_task_tools=include_task_tools)
        self._allowed_names = frozenset(t.name for t in self._tools)

    async def list_tools(self) -> list[MCPTool]:
        """Return exposed Fifi harness tool schemas."""
        return list(self._tools)

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        context: Context[Any, Any] | None = None,
    ) -> CallToolResult:
        """Execute one harness tool call on a worker thread and return text + screenshot."""
        del context
        if name not in self._allowed_names:
            return CallToolResult(
                content=[TextContent(type="text", text=f"Unknown Fifi harness tool {name!r}.")],
                is_error=True,
            )
        args = dict(arguments or {})
        return await anyio.to_thread.run_sync(self._run_tool_sync, name, args)

    def _run_tool_sync(self, name: str, args: dict[str, Any]) -> CallToolResult:
        with self._lock:
            self._step_seq += 1
            turn_idx = self._step_seq
            planned_event = PlannerTraceEvent(
                task_id="mcp-planner",
                turn_index=turn_idx,
                phase="planned",
                goal=f"MCP: {name}",
                model="external-mcp-agent",
                provider="mcp",
                sent_summary=f"{name}({compact_text(json.dumps(args), 120)})",
                sent_payload_json=json.dumps({"tool": name, "args": args}, indent=2),
                received_short=f"STEPS: {name}",
                decision_kind="steps",
                actions=(PlannerActionTrace(tool=name, args=args, status="running"),),
            )
            t0 = time.monotonic()
            exc: Exception | None = None
            outcome: HarnessToolOutcome | None = None
            world_summary = ""
            try:
                outcome = self._harness.execute_tool(name, args)
                world_summary = self._harness.world_summary()
            except Exception as err:
                exc = err
            dt_ms = round((time.monotonic() - t0) * 1000.0, 1)

        self._emit_trace(planned_event)
        if exc is not None or outcome is None:
            err_msg = str(exc or "Tool execution failed")
            self._emit_trace(
                PlannerTraceEvent(
                    task_id="mcp-planner",
                    turn_index=turn_idx,
                    phase="action_finished",
                    goal=f"MCP: {name}",
                    model="external-mcp-agent",
                    provider="mcp",
                    received_short=compact_text(err_msg, 160),
                    received_raw=err_msg,
                    error=err_msg,
                    actions=(
                        PlannerActionTrace(
                            tool=name,
                            args=args,
                            status="failed",
                            ok=False,
                            output=err_msg,
                            duration_ms=dt_ms,
                        ),
                    ),
                    latency_ms=dt_ms,
                )
            )
            return CallToolResult(
                content=[TextContent(type="text", text=f"Error executing {name}: {err_msg}")],
                is_error=True,
            )

        ok = not _looks_like_failure(outcome.text)
        after_img = (
            PlannerImageArtifact(
                label=f"After {name}",
                jpeg_bytes=outcome.screenshot_jpeg,
                width=outcome.screenshot_width,
                height=outcome.screenshot_height,
            )
            if outcome.screenshot_jpeg
            else None
        )
        self._emit_trace(
            PlannerTraceEvent(
                task_id="mcp-planner",
                turn_index=turn_idx,
                phase="action_finished",
                goal=f"MCP: {name}",
                model="external-mcp-agent",
                provider="mcp",
                received_short=compact_text(outcome.text, 160),
                received_raw=outcome.text,
                actions=(
                    PlannerActionTrace(
                        tool=name,
                        args=args,
                        status="ok" if ok else "failed",
                        ok=ok,
                        output=outcome.text,
                        world_summary=world_summary,
                        duration_ms=dt_ms,
                        after_image=after_img,
                    ),
                ),
                latency_ms=dt_ms,
            )
        )
        return outcome_to_call_result(outcome)

    def _emit_trace(self, event: PlannerTraceEvent) -> None:
        if not self._trace_pipe:
            return
        with contextlib.suppress(Exception):
            send_trace_to_pipe(event, pipe_name=self._trace_pipe)

    def close(self) -> None:
        """Close harness resources idempotently when shut down."""
        if self._closed:
            return
        self._closed = True
        if self._on_close is not None:
            with contextlib.suppress(Exception):
                self._on_close()
        else:
            with contextlib.suppress(Exception):
                self._harness.close()


def render_mcp_client_config(
    *,
    python_exe: str | None = None,
    transport: Literal["stdio", "streamable-http"] = "stdio",
    host: str = "127.0.0.1",
    port: int = 8765,
    enable_playwright: bool = True,
    client_format: Literal["standard", "opencode"] = "standard",
) -> dict[str, Any]:
    """Generate a portable MCP config block for Antigravity, standard clients, or OpenCode."""
    if client_format == "opencode":
        if transport == "streamable-http":
            return {
                "mcp": {
                    "servers": {
                        "fifi-harness": {
                            "type": "remote",
                            "url": f"http://{host}:{port}/mcp",
                        }
                    }
                }
            }
        exe = python_exe or sys.executable
        args = ["-m", "fifi.cli", "mcp"]
        if not enable_playwright:
            args.append("--no-playwright")
        return {
            "mcp": {
                "servers": {
                    "fifi-harness": {
                        "type": "local",
                        "protocol": "2026-07-28",
                        "command": [exe, *args],
                    }
                }
            }
        }
    if transport == "streamable-http":
        return {"mcpServers": {"fifi-harness": {"url": f"http://{host}:{port}/mcp"}}}
    exe = python_exe or sys.executable
    args = ["-m", "fifi.cli", "mcp"]
    if not enable_playwright:
        args.append("--no-playwright")
    return {"mcpServers": {"fifi-harness": {"command": exe, "args": args}}}


def create_runtime_mcp_server(
    config: FifiConfig,
    *,
    include_task_tools: bool = False,
    trace_pipe: str | None = "fifi-planner-debug-trace",
    enable_playwright: bool = True,
    stdout_logs: bool = False,
) -> FifiHarnessMCPServer:
    """Create a live `FifiHarnessMCPServer` backed by Fifi's runtime stores."""
    effective_config = (
        config
        if enable_playwright
        else dataclasses.replace(
            config,
            mcp=dataclasses.replace(config.mcp, enabled=False),
        )
    )
    log = SessionLogger(default_stdout=stdout_logs)
    recorder = SessionRecorder(enabled=bool(effective_config.debug))
    if stdout_logs:
        log.log("[FIFI MCP] Starting FifiHarness MCP server...")
    core = _build_core_runtime(effective_config, log, recorder, init_planner=False)
    try:
        core.win_events.start()

        server_ref: list[FifiHarnessMCPServer] = []

        @contextlib.asynccontextmanager
        async def _lifespan(_app: MCPServer[Any]) -> AsyncIterator[None]:
            try:
                yield
            finally:
                if server_ref:
                    server_ref[0].close()
                else:
                    core.close()

        server = FifiHarnessMCPServer(
            core.harness,
            include_task_tools=include_task_tools,
            trace_pipe=trace_pipe,
            on_close=core.close,
            lifespan=_lifespan,
        )
        server_ref.append(server)
        return server
    except Exception:
        core.close()
        raise


def run_fifi_mcp_server(
    config: FifiConfig,
    *,
    transport: Literal["stdio", "streamable-http"] = "stdio",
    host: str = "127.0.0.1",
    port: int = 8765,
    include_task_tools: bool = False,
    trace_pipe: str | None = "fifi-planner-debug-trace",
    enable_playwright: bool = True,
) -> int:
    """Run the FifiHarness MCP server until client EOF or Ctrl+C."""
    stdout_logs = transport != "stdio"
    server = create_runtime_mcp_server(
        config,
        include_task_tools=include_task_tools,
        trace_pipe=trace_pipe,
        enable_playwright=enable_playwright,
        stdout_logs=stdout_logs,
    )
    try:
        if transport == "streamable-http":
            if Path(sys.argv[0]).name:
                print(
                    f"[FIFI MCP] Streamable HTTP listening at http://{host}:{port}/mcp",
                    file=sys.stderr,
                    flush=True,
                )
            server.run(transport="streamable-http", host=host, port=port)
        else:
            server.run(transport="stdio")
    except KeyboardInterrupt:
        pass
    finally:
        server.close()
    return 0
