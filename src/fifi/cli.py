"""CLI entrypoint for Fifi."""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
import time
from pathlib import Path
from typing import Literal

from fifi.audio.capture import list_input_devices
from fifi.config import FifiConfig
from fifi.core.app import FifiDesktopApp, FifiPlannerDebugApp
from fifi.core.improvement import ImprovementStore
from fifi.core.recorder import default_recordings_root, load_latest_session_events
from fifi.core.vault import DpapiCipher, PiiVault, VaultCipher, default_vault_paths


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fifi",
        description="Fifi — hands-free voice agent powered by Gemini Live.",
    )
    parser.add_argument("--config", type=Path, default=None, help="Path to config.yaml")
    sub = parser.add_subparsers(dest="command")

    run_p = sub.add_parser("run", help="Launch the Fifi voice overlay.")
    run_p.add_argument(
        "--mode",
        choices=["wake_word", "continuous", "push_to_talk"],
        default=None,
        help="Override activation mode for this session.",
    )
    run_p.add_argument(
        "--debug",
        action="store_true",
        help="Record .wav clips, screenshots, and events for each turn.",
    )
    run_p.add_argument(
        "--headless",
        action="store_true",
        help="Run without the desktop overlay (testing only).",
    )
    run_p.add_argument(
        "--planner-debug",
        action="store_true",
        help="Open the Fifi Planner Debug overlay alongside Fifi.",
    )

    pdbg_p = sub.add_parser(
        "planner-debug",
        help="Launch the standalone Fifi Planner Debug overlay (text directly to planner).",
    )
    pdbg_p.add_argument(
        "--long",
        action="store_true",
        help="Start with Long-form output enabled instead of Short-form.",
    )
    pdbg_p.add_argument(
        "--headless",
        action="store_true",
        help="Run without showing desktop windows (testing only).",
    )

    mcp_p = sub.add_parser(
        "mcp",
        help="Expose FifiHarness tools over Model Context Protocol (stdio or Streamable HTTP).",
    )
    mcp_p.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default="stdio",
        help="MCP transport mechanism (default: stdio).",
    )
    mcp_p.add_argument(
        "--host",
        default="127.0.0.1",
        help="Bind host when --transport streamable-http is used (default: 127.0.0.1).",
    )
    mcp_p.add_argument(
        "--port",
        type=int,
        default=8765,
        help="Bind port when --transport streamable-http is used (default: 8765).",
    )
    mcp_p.add_argument(
        "--no-playwright",
        action="store_true",
        help="Disable Playwright browser MCP child bridge (desktop UIA/screen tools only).",
    )
    mcp_p.add_argument(
        "--no-trace",
        action="store_true",
        help="Do not stream tool traces to the Fifi Planner Debug overlay pipe.",
    )
    mcp_p.add_argument(
        "--include-task-tools",
        action="store_true",
        help="Also expose start_task/task_status/resume_task/cancel_task wrapper tools.",
    )
    mcp_p.add_argument(
        "--print-config",
        action="store_true",
        help="Print ready-to-paste MCP client JSON for Antigravity, OpenCode, or standard clients.",
    )
    mcp_p.add_argument(
        "--client",
        choices=["standard", "opencode"],
        default="standard",
        help="Config format used with --print-config (default: standard).",
    )

    mon_p = sub.add_parser("monitor", help="Inspect the latest session event log.")
    mon_p.add_argument("--limit", type=int, default=40, help="Number of recent events to show.")
    mon_p.add_argument("--follow", action="store_true", help="Tail the log until Ctrl+C.")

    sub.add_parser("devices", help="List detected microphone input devices.")
    sub.add_parser("doctor", help="Check API key and audio setup.")
    voice_p = sub.add_parser(
        "voice-check", help="Score past recorded clips against the voice lock."
    )
    voice_p.add_argument(
        "--recordings-dir",
        type=Path,
        default=None,
        help="Recordings root to scan (default: %LOCALAPPDATA%\\fifi\\logs\\recordings).",
    )

    fb_p = sub.add_parser("feedback", help="Inspect Fifi's self-improvement queue.")
    fb_p.add_argument("--all", action="store_true", help="Include resolved items.")
    fb_p.add_argument("--resolve", default=None, help="Mark an entry ID as resolved.")
    fb_p.add_argument("--note", default="", help="Note to save with --resolve.")

    vault_p = sub.add_parser("vault", help="Manage the local PII vault.")
    vault_sub = vault_p.add_subparsers(dest="vault_command")
    vault_sub.add_parser("list", help="List stored keys and labels (never values).")
    vault_add = vault_sub.add_parser(
        "add", help="Store a value (read hidden from the terminal)."
    )
    vault_add.add_argument("key")
    vault_add.add_argument("--label", default="")
    vault_add.add_argument(
        "--public",
        action="store_true",
        help="Mark the value non-sensitive (no consent prompt when used).",
    )
    vault_rm = vault_sub.add_parser("remove", help="Delete an entry.")
    vault_rm.add_argument("key")
    vault_audit = vault_sub.add_parser(
        "audit", help="Show recent vault audit entries (keys only, never values)."
    )
    vault_audit.add_argument("--limit", type=int, default=20)

    redact_p = sub.add_parser(
        "redact", help="Scrub secrets from text artifacts (logs, JSONL files)."
    )
    redact_p.add_argument("paths", nargs="+", type=Path)

    eval_p = sub.add_parser(
        "eval", help="Replay scenario scripts and print per-scenario pass rates."
    )
    eval_p.add_argument(
        "--scenarios", type=Path, default=Path("evals/scenarios")
    )

    ew_p = sub.add_parser(
        "external-wait",
        help="Wait for an incoming task or resume from Gemini Live (PLANNER_PROVIDER=external).",
    )
    ew_p.add_argument(
        "--after-seq",
        type=int,
        default=None,
        help="Only return when request seq exceeds this sequence number.",
    )
    ew_p.add_argument(
        "--timeout",
        type=float,
        default=600.0,
        help="Maximum seconds to wait cleanly (default: 600).",
    )
    ew_p.add_argument("--dir", type=Path, default=None, help="Optional bridge directory override.")

    er_p = sub.add_parser(
        "external-reply",
        help="Send progress or completion back to Fifi Voice (PLANNER_PROVIDER=external).",
    )
    er_p.add_argument("--seq", type=int, default=None, help="Target request seq number.")
    er_p.add_argument(
        "--status",
        choices=["progress", "done", "needs_user", "ask_user", "failed", "cancelled"],
        default="done",
        help="Decision status for Fifi's active task (default: done).",
    )
    er_p.add_argument("--summary", default="", help="Compact result or progress summary.")
    er_p.add_argument("--question", default="", help="Question to ask user when needs_user.")
    er_p.add_argument("--options", nargs="*", default=[], help="Optional answer choices.")
    er_p.add_argument("--dir", type=Path, default=None, help="Optional bridge directory override.")

    es_p = sub.add_parser(
        "external-status",
        help="Inspect current external planner bridge request and reply JSON.",
    )
    es_p.add_argument("--dir", type=Path, default=None, help="Optional bridge directory override.")
    return parser


def _cmd_devices() -> int:
    devices = list_input_devices()
    if not devices:
        print("No microphone devices found.")
        return 1
    for dev in devices:
        marker = " (default)" if dev.is_default else ""
        print(
            f"[{dev.index}] {dev.name} "
            f"| channels={dev.max_input_channels} "
            f"| rate={int(dev.default_samplerate)} Hz{marker}"
        )
    return 0


def _cmd_doctor(config: FifiConfig) -> int:
    devices = list_input_devices()
    print(f"Microphones detected: {len(devices)}")
    for dev in devices:
        if dev.is_default:
            print(f"  Default mic: [{dev.index}] {dev.name}")

    key = config.live.api_key
    if key:
        print(f"VOICE_API_KEY: set ({len(key)} chars) ✓")
    else:
        print("VOICE_API_KEY: NOT SET ✗")
        print("  → Copy .env.example to .env and add your VOICE_API_KEY.")
        print("  → Gemini: https://aistudio.google.com/app/apikey")
        print("  → Claude: https://console.anthropic.com/settings/keys")

    print(f"Model: {config.live.model}")
    print(f"Wake mode: {config.audio.activation_mode}")
    return 0 if key else 1


def _format_event_line(ev: dict[str, object]) -> str:
    ts = str(ev.get("ts", ""))[11:19]
    kind = str(ev.get("kind", "event"))
    if kind == "audio_clip":
        return (
            f"[{ts}] MIC   | {str(ev.get('category', '')).upper()} "
            f"sim={ev.get('speaker_sim', '')} | {ev.get('text', '')!r}"
        )
    if kind == "action":
        return f"[{ts}] ACT   | {ev.get('action')} {ev.get('detail')} -> {ev.get('outcome')}"
    if kind == "reply":
        return (
            f"[{ts}] REPLY | {ev.get('model')} "
            f"({ev.get('latency_ms')}ms) -> {ev.get('reply')}"
        )
    if kind == "screenshot":
        return f"[{ts}] SHOT  | phase={ev.get('phase')} | {ev.get('path')}"
    return f"[{ts}] {kind.upper():9s} | {ev}"


def _cmd_monitor(limit: int = 40, follow: bool = False) -> int:
    session_dir, events = load_latest_session_events(default_recordings_root(), limit=limit)
    if session_dir is None:
        print(f"No recorded sessions found under {default_recordings_root()}.")
        return 1
    print(f"Session: {session_dir}")
    for ev in events:
        print(_format_event_line(ev))
    if not follow:
        return 0
    seen = len(events)
    try:
        while True:
            time.sleep(0.6)
            _, latest = load_latest_session_events(default_recordings_root(), limit=200)
            if len(latest) > seen:
                for ev in latest[seen:]:
                    print(_format_event_line(ev), flush=True)
                seen = len(latest)
    except KeyboardInterrupt:
        return 0


def _cmd_feedback(
    config: FifiConfig,
    *,
    show_all: bool = False,
    resolve_id: str | None = None,
    note: str = "",
) -> int:
    store = ImprovementStore(
        path=config.memory_path.parent / "improvement_queue.jsonl"
        if config.memory_path is not None
        else None
    )
    if resolve_id:
        ok = store.resolve(resolve_id, note=note)
        print(f"Resolved {resolve_id}." if ok else f"No match found for {resolve_id}.")
        return 0 if ok else 1
    entries = store.list_entries(status="all" if show_all else "open", limit=50)
    if not entries:
        print("Self-improvement queue is empty.")
        return 0
    for item in entries:
        print(
            f"[{item.status.upper()}] {item.id} | {item.kind} -> {item.target_layer}\n"
            f"  prompt: {item.prompt}\n"
            f"  diagnosis: {item.diagnosis or '(none)'}\n"
            f"  fix: {item.suggested_fix or '(none)'}"
        )
    return 0


def _cli_vault_paths() -> tuple[Path, Path]:
    """Where the CLI reads/writes the vault (overridable in tests)."""
    return default_vault_paths()


def _cli_cipher() -> VaultCipher:
    """At-rest cipher for CLI access (DPAPI on Windows; overridable in tests)."""
    return DpapiCipher()


def _read_secret(prompt: str) -> str:
    """Read a vault value without echoing it to the terminal."""
    import getpass

    return getpass.getpass(prompt)


def _read_audit(path: Path, *, limit: int = 20) -> list[dict[str, object]]:
    """Return the newest audit rows; values are never stored in the audit log."""
    if not path.exists():
        return []
    rows: list[dict[str, object]] = []
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    for line in lines[-max(1, limit) :]:
        with contextlib.suppress(json.JSONDecodeError):
            obj = json.loads(line)
            if isinstance(obj, dict):
                rows.append(obj)
    return rows


def _cmd_vault(args: argparse.Namespace) -> int:
    vault_path, audit_path = _cli_vault_paths()
    command = str(getattr(args, "vault_command", "") or "")
    if command == "audit":
        rows = _read_audit(audit_path, limit=int(args.limit))
        if not rows:
            print(f"No audit entries yet ({audit_path}).")
            return 0
        for row in rows:
            print(f"{row.get('action', '?')}: {row.get('key', '?')}")
        return 0

    vault = PiiVault(vault_path, _cli_cipher(), audit_path=audit_path)
    try:
        vault.unlock()
    except Exception as exc:
        print(f"Could not unlock the vault at {vault_path}: {exc}")
        return 1

    if command == "list":
        keys = vault.keys()
        if not keys:
            print(f"Vault is empty: {vault_path}")
            return 0
        labels = vault.labels()
        for key in keys:
            label = labels.get(key, "")
            print(f"{key}" + (f"  ({label})" if label else ""))
        return 0
    if command == "add":
        key = str(args.key)
        value = _read_secret(f"Value for {key} (hidden): ")
        if not value:
            print("No value entered; nothing saved.")
            return 1
        try:
            vault.put(
                key,
                value,
                label=str(args.label or ""),
                sensitive=not bool(args.public),
            )
        except ValueError as exc:
            print(f"Refused: {exc}")
            return 1
        print(f"Saved '{key}' in {vault_path}")
        return 0
    if command == "remove":
        key = str(args.key)
        removed = vault.remove(key)
        print(f"Removed '{key}'." if removed else f"No entry named '{key}'.")
        return 0 if removed else 1
    print("Use: fifi vault list | add KEY | remove KEY | audit")
    return 1


def _cmd_voice_check(recordings_dir: Path | None = None) -> int:
    from fifi.audio.speaker import SpeakerVerifier
    from fifi.audio.voice_gate import validate_voice_lock

    report = validate_voice_lock(
        SpeakerVerifier(),
        recordings_dir or default_recordings_root(),
        log=print,
    )
    print(report.render())
    if not report.available:
        return 0
    return 0 if report.pass_rate >= 0.8 else 1


def _cmd_redact(paths: list[Path]) -> int:
    from fifi.core.redaction import redact_artifact

    for path in paths:
        changed = redact_artifact(path)
        print(f"{path}: {changed} line(s) redacted")
    return 0


def _cmd_eval(scenarios_dir: Path) -> int:
    from fifi.core.replay import (
        SimulatedPaintExecutor,
        load_scenarios,
        render_report,
        run_scenarios,
    )

    scenarios = load_scenarios(scenarios_dir)
    if not scenarios:
        print(f"No replay scenarios found in {scenarios_dir}.")
        return 1
    reports = run_scenarios(scenarios, SimulatedPaintExecutor)
    print(render_report(reports))
    return 0 if all(report.ok for report in reports) else 1


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    config = FifiConfig.load(args.config)

    if args.command == "devices":
        return _cmd_devices()
    if args.command == "doctor":
        return _cmd_doctor(config)
    if args.command == "feedback":
        return _cmd_feedback(
            config,
            show_all=bool(args.all),
            resolve_id=args.resolve,
            note=str(args.note or ""),
        )
    if args.command == "monitor":
        return _cmd_monitor(limit=int(args.limit), follow=bool(args.follow))
    if args.command == "vault":
        return _cmd_vault(args)
    if args.command == "voice-check":
        return _cmd_voice_check(args.recordings_dir)
    if args.command == "redact":
        return _cmd_redact([Path(p) for p in args.paths])
    if args.command == "eval":
        return _cmd_eval(Path(args.scenarios))
    if args.command == "external-wait":
        from fifi.core.external_bridge import wait_for_external_request

        req = wait_for_external_request(
            after_seq=args.after_seq,
            timeout=float(args.timeout),
            bridge_dir=args.dir,
        )
        if req is None:
            print(json.dumps({"timeout": True}))
            return 2
        print(json.dumps(req, ensure_ascii=True, indent=2))
        return 0
    if args.command == "external-reply":
        from fifi.core.external_bridge import send_external_reply

        out = send_external_reply(
            status=str(args.status),
            summary=str(args.summary),
            seq=args.seq,
            question=str(args.question),
            options=list(args.options),
            bridge_dir=args.dir,
        )
        print(json.dumps(out, ensure_ascii=True, indent=2))
        return 0
    if args.command == "external-status":
        from fifi.core.external_bridge import read_external_state

        print(json.dumps(read_external_state(bridge_dir=args.dir), ensure_ascii=True, indent=2))
        return 0
    if args.command == "planner-debug":
        return FifiPlannerDebugApp(config, verbose=bool(args.long)).run(
            headless=bool(args.headless)
        )
    if args.command == "mcp":
        from fifi.mcp_server import render_mcp_client_config, run_fifi_mcp_server

        transport: Literal["stdio", "streamable-http"] = args.transport
        client_format: Literal["standard", "opencode"] = args.client
        if args.print_config:
            print(
                json.dumps(
                    render_mcp_client_config(
                        transport=transport,
                        host=str(args.host),
                        port=int(args.port),
                        enable_playwright=not bool(args.no_playwright),
                        client_format=client_format,
                    ),
                    indent=2,
                )
            )
            return 0
        return run_fifi_mcp_server(
            config,
            transport=transport,
            host=str(args.host),
            port=int(args.port),
            include_task_tools=bool(args.include_task_tools),
            trace_pipe=None if args.no_trace else "fifi-planner-debug-trace",
            enable_playwright=not bool(args.no_playwright),
        )

    headless = False
    debug_mode = bool(config.debug)
    planner_debug = False
    if args.command == "run":
        if args.mode is not None:
            mode: Literal["wake_word", "continuous", "push_to_talk"] = args.mode
            config.audio.activation_mode = mode
        if args.debug:
            debug_mode = True
        headless = bool(args.headless)
        planner_debug = bool(args.planner_debug)

    return FifiDesktopApp(
        config,
        debug=debug_mode,
        planner_debug=planner_debug,
    ).run(headless=headless)


if __name__ == "__main__":
    sys.exit(main())
