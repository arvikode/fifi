---
name: fifi-dev
description: >-
  Single source of truth for building, testing, maintaining, and continuing the Fifi
  hands-free Windows voice assistant across sessions. Activate whenever resuming work
  on Fifi, planning or implementing Milestones 3-7, updating models/audio/UI, or
  recording a checkpoint after completing work.
---

# Fifi Development & Continuity Skill

This skill is the **canonical workspace hub** for Fifi. All project requirements,
architectural decisions, hardware benchmarks, and milestone status live here so any
agent or session can resume cleanly without duplicated docs.

## New Contributor Onboarding

If you just cloned the repo, do this first:

1. **Copy `.env.example` → `.env`** and set `GEMINI_API_KEY` to your free key from
   [aistudio.google.com/app/apikey](https://aistudio.google.com/app/apikey).
   That is the only credential the app needs for default (Gemini Live) mode.
2. **Install dependencies:** `uv sync --extra dev`
3. **Run:** `uv run fifi run` (or double-click `launch_fifi.bat`).
4. **Local-only mode** (no API key needed): install Ollama, `ollama pull gemma4:e2b`,
   then `uv run fifi run --local`.

For full setup details see [README.md](../../../../README.md).

## Agent Session Onboarding

Read these reference docs before designing or editing:

- [Requirements](./references/REQUIREMENTS.md) — User vision, `"Hey Fifi"` wake behavior, Milestones 1-7, hardware constraints.
- [Decisions & Benchmarks](./references/DECISIONS.md) — Empirical GPU/RAM/STT/TTS findings and pitfalls already solved.
- [Status & Roadmap](./references/STATUS_AND_ROADMAP.md) — Completed files, cached models, and specs for Milestones 3-7.

Check Fifi's queued self-improvement diagnostics if resuming to fix bugs:
`.\.venv\Scripts\python.exe -m fifi feedback`
(stored at `%LOCALAPPDATA%\fifi\improvement_queue.jsonl`; resolve finished items with `--resolve <id>`)

Run the verification helper before and after every change:
`.\.venv\Scripts\python.exe .agents\skills\fifi-dev\scripts\verify.py`

## Hard Operational Rules

- **Storage:** All models, caches, and downloaded assets go under `%LOCALAPPDATA%\fifi\`
  on `C:\`. Never hardcode absolute paths like `C:\Users\<name>\...`.
- **VRAM budget (4 GB target):**
  - Keep idle GPU at **0%** — CPU `SileroVADGate` runs before any STT/LLM work.
  - Cap `num_ctx` at `4096` and route Ollama via native `/api/chat`
    (Ollama `/v1` ignores `options.num_ctx`).
  - Use the dual-tier split: fast-reflex `llm` + on-demand deep-reasoning `deep_llm`.
    Default models are `gemma4:e2b` for both tiers (fits 100% on 4 GB VRAM).
- **No secrets in source:** API keys and tokens are loaded at runtime from `.env` or
  environment variables. `.env` is gitignored and never committed.
- **Windows Desktop Testing:** Agent subshells run on an isolated Windows desktop
  (`WinSta0\exebox-...`). Tell the user to run `launch_fifi.bat` or
  `uv run fifi run` on their real desktop (`WinSta0\Default`).
- **Model-Independent Harness:** Never hardcode model-specific logic into the agent
  orchestration layer. Keep adapters behind `src/fifi/providers/base.py` and
  personalization inside `src/fifi/core/memory.py`.

## Checkpoint Maintenance Protocol (Mandatory)

After completing any milestone, architectural decision, model/config change, or major bugfix:

1. Work on a dedicated feature/fix branch off `main` (`git checkout -b <branch>`),
   keeping `main` clean as the last verified working checkpoint.
2. Run `verify.py` and confirm `ruff`, `mypy`, and `pytest` all pass.
3. Update [Status & Roadmap](./references/STATUS_AND_ROADMAP.md) (check off completed
   items; update module inventory and `C:\` free space if models changed).
4. Record any new architectural decision or empirical benchmark in
   [Decisions & Benchmarks](./references/DECISIONS.md).
5. Update [Requirements](./references/REQUIREMENTS.md) if the user added or changed
   scope, then merge the verified branch cleanly back into `main`.
