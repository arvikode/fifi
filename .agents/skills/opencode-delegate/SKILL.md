---
name: opencode-delegate
description: >-
  Plan with Antigravity and offload bounded coding slices, test generation, and
  independent architecture critiques to local OpenCode free high-reasoning models
  via `opencode-cli.exe` to minimize API cost. Activate when delegating bulk coding
  or seeking a second architectural opinion.
---

# OpenCode Free-Model Delegation & Architecture Review

Use **Antigravity** as the lead architect, planner, diff reviewer, and verification
gate (`verify.py`), while delegating bounded implementation work and periodic
architecture second opinions to **OpenCode** free high-reasoning models.

## Verified Model Tiers (`opencode v2.5.1`)

Default reasoning chains use max/xhigh thinking budgets (`#max` / `#xhigh`):

1. **`opencode/muse-ember-1.1-free#max`** (primary architect & coder)
   - Active, 1M context, 270k output, tools + image/video/pdf, `reasoningEffort: max`.
2. **`opencode/deepseek-v4.1-flash-free#max`** (fast coding worker / fallback reviewer)
   - Active, 200k context, 32k output, tools + image, `reasoningEffort: max`.
3. **`opencode/nemotron-3.5-super-vl-free#xhigh`** (vision/MCP desktop worker & cross-check)
   - Active, 1M context, 131k output, tools + image, `reasoningEffort: xhigh`.
4. **`opencode/subq-savant-1.4-free#max`** (large-context backup, 4M context, beta)

> Do not default to `opencode/tidepool-alpha-free` unless re-checked; upstream
> availability checks failed during benchmarking.

## How to Invoke From Antigravity

Always run via the repo wrapper so `OPENCODE_CLI` discovery stays portable, empty
`stdin` prevents Windows hangs, and `--standalone --archived` isolates runs from
the user's live OpenCode session list:

### 1. Read-Only Architecture Critique (`--mode plan`)
```powershell
.\.venv\Scripts\python.exe .agents\skills\opencode-delegate\scripts\delegate.py --mode plan --file src\fifi\mcp_server.py "Review threading, error handling, and shutdown edge cases. Concise bullets only."
```

### 2. Bounded Implementation Slice (`--mode build`)
- Always create a feature branch off `main` first (`AGENTS.md` rule).
- Specify exact target files, invariants (`verify.py`, `%LOCALAPPDATA%\fifi\`, no hardcoded user paths), and non-goals.
```powershell
.\.venv\Scripts\python.exe .agents\skills\opencode-delegate\scripts\delegate.py --mode build --prompt-file scratch_task.txt
```
- Always inspect `git diff` and run `.\.venv\Scripts\python.exe .agents\skills\fifi-dev\scripts\verify.py` before merging back to `main`.

## `fifi-harness` Inside OpenCode (`opencode.json`)

- Repo config at `opencode.json` registers `fifi-harness` with `"protocol": "2026-07-28"`
  (required for `mcp` SDK `2.3.0` compatibility with OpenCode v2.5.1).
- Global registration (`opencode mcp add --global` + `"protocol": "2026-07-28"`)
  exposes `fifi-harness` inside **OpenCode Desktop (`OpenCode.exe`)** as well.
- Note: CLI `opencode` runs started from inside Antigravity `run_command` still
  inherit Antigravity's terminal desktop boundary; launch **OpenCode Desktop**
  directly (e.g. with `opencode/nemotron-3.5-super-vl-free#xhigh` or
  `opencode/muse-ember-1.1-free#max`) to drive live Windows apps like MS Paint.
