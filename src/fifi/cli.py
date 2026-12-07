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
from fifi.providers.llm_openai import OpenAICompatibleLLMProvider


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fifi",
        description="Fifi — local-first, model-independent hands-free desktop agent.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Optional path to config.yaml",
    )
    sub = parser.add_subparsers(dest="command")

    run_p = sub.add_parser("run", help="Launch the always-on-top Fifi voice overlay.")
    run_p.add_argument(
        "--mode",
        choices=["wake_word", "continuous", "push_to_talk"],
        default=None,
        help="Override activation mode for this session.",
    )
    run_p.add_argument(
        "--model-size",
        default=None,
        help="Override faster-whisper model size (e.g. tiny.en, base.en, small.en).",
    )
    run_p.add_argument(
        "--debug",
        action="store_true",
        help=(
            "Debug mode: show visible overlay and record .wav clips, "
            "before/after screenshots, and events."
        ),
    )
    run_p.add_argument(
        "--headless",
        action="store_true",
        help="Run audio and responder without showing the desktop overlay (testing only).",
    )

    mon_p = sub.add_parser(
        "monitor",
        help="Inspect or follow recorded voice clips, transcripts, actions, & replies.",
    )
    mon_p.add_argument("--limit", type=int, default=40, help="Number of recent events to print.")
    mon_p.add_argument(
        "--follow",
        action="store_true",
        help="Continuously watch the newest session events.jsonl until Ctrl+C.",
    )

    sub.add_parser("devices", help="List detected microphone input devices.")
    sub.add_parser("doctor", help="Check local audio, Whisper STT, and Ollama endpoint readiness.")
    fb_p = sub.add_parser(
        "feedback",
        help="Inspect or resolve Fifi's queued self-improvement / RSI diagnostics.",
    )
    fb_p.add_argument("--all", action="store_true", help="Include already-resolved items.")
    fb_p.add_argument("--resolve", default=None, help="Mark the matching entry ID resolved.")
    fb_p.add_argument("--note", default="", help="Resolution note to save with --resolve.")
    return parser


def _cmd_devices() -> int:
    devices = list_input_devices()
    if not devices:
        print("No input microphone devices found.")
        return 1
    for dev in devices:
        marker = " (default)" if dev.is_default else ""
        print(
            f"[{dev.index}] {dev.name} | channels={dev.max_input_channels} "
            f"| rate={int(dev.default_samplerate)} Hz{marker}"
        )
    return 0


def _cmd_doctor(config: FifiConfig) -> int:
    devices = list_input_devices()
    print(f"Microphones detected: {len(devices)}")
    for dev in devices:
        if dev.is_default:
            print(f"Default mic: [{dev.index}] {dev.name}")

    llm = OpenAICompatibleLLMProvider(config.llm)
    try:
        llm_ok = llm.healthcheck()
    finally:
        llm.close()
    print(f"LLM endpoint ({config.llm.base_url}): {'OK' if llm_ok else 'OFFLINE / UNREACHABLE'}")
    stt_target = (
        config.stt.audio_model if config.stt.provider == "gemma4" else config.stt.model_size
    )
    print(
        f"Configured STT: {config.stt.provider} ({stt_target}, "
        f"{config.stt.device}/{config.stt.compute_type})"
    )
    print(
        f"Configured Wake Word: {config.audio.wake_word} "
        f"(engine={config.audio.wake_engine}, mode={config.audio.activation_mode})"
    )
    return 0


def _format_event_line(ev: dict[str, object]) -> str:
    ts = str(ev.get("ts", ""))[11:19]
    kind = str(ev.get("kind", "event"))
    if kind == "audio_clip":
        cat = str(ev.get("category", "clip")).upper()
        txt = str(ev.get("text", ""))
        sim = ev.get("speaker_sim", "")
        mp = ev.get("media_peak", "")
        wav = str(ev.get("wav", ""))
        return f"[{ts}] MIC-{cat} | sim={sim} media={mp} | {txt!r} -> {wav}"
    if kind == "screen_context":
        fg = ev.get("foreground") or ev.get("url") or "Desktop"
        return f"[{ts}] SCREEN    | {fg}"
    if kind == "action":
        return f"[{ts}] ACTION    | {ev.get('action')} {ev.get('detail')} -> {ev.get('outcome')}"
    if kind == "reply":
        return (
            f"[{ts}] REPLY     | {ev.get('model')} ({ev.get('latency_ms')}ms) -> {ev.get('reply')}"
        )
    if kind == "screenshot":
        return f"[{ts}] SHOT      | phase={ev.get('phase')} | {ev.get('path')}"
    return f"[{ts}] {kind.upper():9s} | {ev}"


def _cmd_monitor(limit: int = 40, follow: bool = False) -> int:
    session_dir, events = load_latest_session_events(default_recordings_root(), limit=limit)
    if session_dir is None:
        print("No captured recording sessions found yet under logs/recordings/.")
        return 1
    print(f"Monitoring session: {session_dir}")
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
        print(f"Resolved {resolve_id}." if ok else f"No matching item found for {resolve_id}.")
        return 0 if ok else 1
    entries = store.list_entries(status="all" if show_all else "open", limit=50)
    if not entries:
        print("Fifi self-improvement queue is empty.")
        return 0
    for item in entries:
        print(
            f"[{item.status.upper()}] {item.id} | {item.kind} -> {item.target_layer}\n"
            f"  prompt: {item.prompt}\n"
            f"  diagnosis: {item.diagnosis or '(none)'}\n"
            f"  suggested_fix: {item.suggested_fix or '(none)'}"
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
        if args.model_size is not None:
            chosen = str(args.model_size).strip()
            if chosen.lower().startswith("gemma"):
                config.stt.provider = "gemma4"
                config.stt.audio_model = chosen
            else:
                config.stt.provider = "faster_whisper"
                config.stt.model_size = chosen
        if args.debug:
            debug_mode = True
        headless = bool(args.headless)

    return FifiDesktopApp(config, debug=debug_mode).run(headless=headless)


if __name__ == "__main__":
    sys.exit(main())
