"""Delegate bounded coding or read-only architecture review tasks to OpenCode free models."""

from __future__ import annotations

import argparse
import contextlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

PLAN_MODELS: tuple[str, ...] = (
    "opencode/muse-ember-1.1-free#max",
    "opencode/deepseek-v4.1-flash-free#max",
    "opencode/nemotron-3.5-super-vl-free#xhigh",
    "opencode/subq-savant-1.4-free#max",
)

BUILD_MODELS: tuple[str, ...] = (
    "opencode/muse-ember-1.1-free#max",
    "opencode/deepseek-v4.1-flash-free#max",
    "opencode/subq-savant-1.4-free#max",
    "opencode/nemotron-3.5-super-vl-free#xhigh",
)

_MAX_INLINE_PROMPT_CHARS = 4000


def find_opencode_cli() -> Path | None:
    """Locate the installed OpenCode CLI without hardcoded user paths."""
    override = os.environ.get("OPENCODE_CLI", "").strip()
    if override and Path(override).is_file():
        return Path(override)

    for cmd_name in ("opencode", "opencode-cli"):
        resolved = shutil.which(cmd_name)
        if resolved:
            return Path(resolved)

    local_app = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    user_profile = Path(os.environ.get("USERPROFILE", str(Path.home())))
    app_data = Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming")))
    candidates: list[Path] = [
        local_app / "Programs" / "ai.opencode.desktop" / "resources" / "opencode-cli.exe",
        user_profile / ".opencode" / "bin" / "opencode.exe",
        user_profile / ".bun" / "bin" / "opencode.exe",
        app_data / "npm" / "opencode.cmd",
        user_profile / "scoop" / "shims" / "opencode.exe",
    ]
    nvm_dir = local_app / "nvm"
    if nvm_dir.is_dir():
        candidates.extend(sorted(nvm_dir.glob("*/node_modules/@opencode/cli/bin/opencode.exe")))

    for path in candidates:
        if path.is_file():
            return path
    return None


def _command_prefix(cli_path: Path) -> list[str]:
    if os.name == "nt" and cli_path.suffix.lower() in {".cmd", ".bat"}:
        return ["cmd.exe", "/d", "/c", str(cli_path)]
    return [str(cli_path)]


def build_command(
    cli_path: Path,
    *,
    prompt: str,
    model: str,
    mode: str,
    files: list[str],
    thinking: bool,
    json_output: bool,
) -> list[str]:
    """Construct non-blocking headless `opencode run` arguments."""
    cmd = [
        *_command_prefix(cli_path),
        "run",
        "--standalone",
        "--archived",
        "--agent",
        mode,
        "-m",
        model,
    ]
    if mode == "build":
        cmd.append("--auto")
    if thinking:
        cmd.append("--thinking")
    if json_output:
        cmd.extend(["--format", "json"])
    for item in files:
        cmd.extend(["--file", item])
    cmd.extend(["--", prompt])
    return cmd


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run a high-reasoning free OpenCode model for planning review or coding."
    )
    parser.add_argument(
        "prompt",
        nargs="?",
        help="Task or architecture prompt. Reads --prompt-file if omitted.",
    )
    parser.add_argument(
        "--prompt-file",
        type=Path,
        help="Read and attach task instructions from a UTF-8 file cleanly via --file.",
    )
    parser.add_argument(
        "--mode",
        choices=["plan", "build"],
        default="plan",
        help="OpenCode agent mode: 'plan' for read-only review, 'build' for edits (default: plan).",
    )
    parser.add_argument(
        "--model",
        help="Override model#variant (defaults to verified max-thinking free tier chain).",
    )
    parser.add_argument(
        "--fallback",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Retry secondary free models on failure (defaults True for plan mode, "
            "False for build mode to avoid dirtying edits across models)."
        ),
    )
    parser.add_argument(
        "--file",
        action="append",
        default=[],
        help="Attach file path(s) cleanly via OpenCode --file.",
    )
    parser.add_argument(
        "--thinking",
        action="store_true",
        help="Print model thinking blocks alongside response output.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit OpenCode `--format json` output.",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=180,
        help="Per-attempt timeout in seconds (default: 180).",
    )
    args = parser.parse_args(argv)

    inline_prompt = args.prompt or ""
    files = list(args.file)
    temp_prompt_path: Path | None = None

    if args.prompt_file is not None:
        if not args.prompt_file.is_file():
            print(f"Prompt file not found: {args.prompt_file}", file=sys.stderr)
            return 2
        files.append(str(args.prompt_file.resolve()))
        if not inline_prompt.strip():
            inline_prompt = (
                f"Follow the task instructions in the attached file {args.prompt_file.name}."
            )
    if not inline_prompt.strip():
        print("Provide a prompt argument or --prompt-file.", file=sys.stderr)
        return 2

    if len(inline_prompt) > _MAX_INLINE_PROMPT_CHARS:
        fd, raw_path = tempfile.mkstemp(prefix="opencode_prompt_", suffix=".md")
        os.close(fd)
        temp_prompt_path = Path(raw_path)
        temp_prompt_path.write_text(inline_prompt, encoding="utf-8")
        files.append(str(temp_prompt_path))
        inline_prompt = (
            f"Follow the task instructions in the attached file {temp_prompt_path.name}."
        )

    cli = find_opencode_cli()
    if cli is None:
        print(
            "OpenCode CLI not found. Set OPENCODE_CLI or install OpenCode.",
            file=sys.stderr,
        )
        return 1

    allow_fallback = (args.mode == "plan") if args.fallback is None else bool(args.fallback)
    defaults = PLAN_MODELS if args.mode == "plan" else BUILD_MODELS
    models = [args.model] if args.model else list(defaults)
    if args.model and allow_fallback:
        for fallback in defaults:
            if fallback != args.model:
                models.append(fallback)
    elif not allow_fallback:
        models = models[:1]

    last_err = ""
    try:
        for candidate in models:
            cmd = build_command(
                cli,
                prompt=inline_prompt,
                model=candidate,
                mode=args.mode,
                files=files,
                thinking=bool(args.thinking),
                json_output=bool(args.json),
            )
            try:
                proc = subprocess.run(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=args.timeout,
                    check=False,
                )
            except (subprocess.TimeoutExpired, OSError) as exc:
                last_err = f"{candidate} failed: {exc}"
                continue

            stdout_text = proc.stdout.strip()
            stderr_text = proc.stderr.strip()
            if proc.returncode == 0 and stdout_text:
                print(f"[opencode model={candidate} mode={args.mode}]", file=sys.stderr)
                print(stdout_text)
                return 0
            last_err = stderr_text or stdout_text or f"exit code {proc.returncode}"
    finally:
        if temp_prompt_path is not None:
            with contextlib.suppress(OSError):
                temp_prompt_path.unlink()

    print(f"All OpenCode attempts failed. Last error: {last_err}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
