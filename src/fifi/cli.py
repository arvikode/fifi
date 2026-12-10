"""CLI entrypoint for Fifi."""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Literal

from fifi.audio.capture import list_input_devices
from fifi.config import FifiConfig
from fifi.core.app import FifiDesktopApp
from fifi.core.improvement import ImprovementStore
from fifi.core.recorder import default_recordings_root, load_latest_session_events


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

    mon_p = sub.add_parser("monitor", help="Inspect the latest session event log.")
    mon_p.add_argument("--limit", type=int, default=40, help="Number of recent events to show.")
    mon_p.add_argument("--follow", action="store_true", help="Tail the log until Ctrl+C.")

    sub.add_parser("devices", help="List detected microphone input devices.")
    sub.add_parser("doctor", help="Check API key and audio setup.")

    fb_p = sub.add_parser("feedback", help="Inspect Fifi's self-improvement queue.")
    fb_p.add_argument("--all", action="store_true", help="Include resolved items.")
    fb_p.add_argument("--resolve", default=None, help="Mark an entry ID as resolved.")
    fb_p.add_argument("--note", default="", help="Note to save with --resolve.")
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
        print("No recorded sessions found under logs/recordings/.")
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

    headless = False
    debug_mode = bool(config.debug)
    if args.command == "run":
        if args.mode is not None:
            mode: Literal["wake_word", "continuous", "push_to_talk"] = args.mode
            config.audio.activation_mode = mode
        if args.debug:
            debug_mode = True
        headless = bool(args.headless)

    return FifiDesktopApp(config, debug=debug_mode).run(headless=headless)


if __name__ == "__main__":
    sys.exit(main())
