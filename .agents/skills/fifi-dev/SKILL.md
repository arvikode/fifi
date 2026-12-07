---
name: fifi-dev
description: >-
  Single source of truth for building, testing, maintaining, and continuing the Fifi
  hands-free Windows voice assistant across sessions. Activate whenever resuming work
  on Fifi, planning or implementing Milestones 3-7, updating models/audio/UI, or
  recording a checkpoint after completing work.
---

# Fifi Development & Continuity Skill

This skill is the **canonical workspace hub** for Fifi (the repository root).
All project requirements, architectural decisions, hardware benchmarks, and milestone
status live here so any agent or session can resume cleanly without duplicated docs.

## Quick Onboarding

1. Read the reference docs in this skill before designing or editing:
   - [Requirements](./references/REQUIREMENTS.md) — User vision, `"Hey Fifi"` wake behavior, Milestones 1-7, hardware constraints.
   - [Decisions & Benchmarks](./references/DECISIONS.md) — Empirical GPU/RAM/STT/TTS findings and pitfalls already solved.
   - [Status & Roadmap](./references/STATUS_AND_ROADMAP.md) — Completed files, cached models, and specs for Milestones 3-7.
2. Check Fifi's queued self-improvement / RSI diagnostics if resuming to fix bugs:
   `.\.venv\Scripts\python.exe -m fifi feedback` (stored on `C:\` at `%LOCALAPPDATA%\fifi\improvement_queue.jsonl`; resolve finished items with `--resolve <id>`).
3. Run the verification helper script before and after changes:
   [verify.py](./scripts/verify.py) (`.\.venv\Scripts\python.exe .agents\skills\fifi-dev\scripts\verify.py`)

## Hard Operational Rules

- **Storage:** Keep all models, caches, and dependencies on **`C:\` ONLY** (`%LOCALAPPDATA%\fifi\models`). Never store models or runtimes on `D:\` (portable HDD).
- **Hardware Safety (31.73 GB RAM, 4 GB VRAM Quadro T2000 Max-Q):**
  - Keep idle GPU usage at **0%** (CPU `SileroVADGate` before Whisper).
  - Cap `num_ctx` at `4096` and route Ollama via native `/api/chat` (Ollama `/v1` ignores `options.num_ctx`).
  - Use the dual-tier model split: **`qwen2.5:3b`** (`100% GPU`, fast reflex) + **`qwen3.5:4b`** (on-demand deep reasoning / screen vision).
- **Windows Desktop Testing:** Agent subshells run on an isolated Windows Desktop (`WinSta0\exebox-...`). Never attempt to bypass desktop isolation; tell the user to run `launch_fifi.bat` or `.\.venv\Scripts\fifi.exe run` on their real desktop (`WinSta0\Default`).
- **Model-Independent Harness:** Never hardcode model-specific hacks into agent orchestration; keep adapters behind `src/fifi/providers/base.py` and personalization inside `src/fifi/core/memory.py`.

## Checkpoint Maintenance Protocol (Mandatory)

After completing any milestone, architectural decision, model/config change, or major bugfix:
1. Work on a dedicated feature/fix branch off `main` (`git checkout -b <branch>`), keeping `main` clean as the last verified working checkpoint.
2. Run `.\.venv\Scripts\python.exe .agents\skills\fifi-dev\scripts\verify.py` and confirm `ruff`, `mypy`, and `pytest` all pass.
3. Update [Status & Roadmap](./references/STATUS_AND_ROADMAP.md) (check off completed items, update module/file inventory and remaining `C:\` space if models changed).
4. Record any new architectural decision or empirical benchmark in [Decisions & Benchmarks](./references/DECISIONS.md).
5. Update [Requirements](./references/REQUIREMENTS.md) if the user added or changed scope, then merge the verified branch cleanly back into `main`.
