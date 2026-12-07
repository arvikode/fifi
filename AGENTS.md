# Fifi Project Rules

This repository builds **Fifi**, a local-first, model-independent hands-free desktop voice agent for Windows.

## Continuity & Checkpoint Maintenance
- **Single Source of Truth:** Activate and consult `.agents/skills/fifi-dev/SKILL.md` (and its `references/` files) at the start of any coding or planning session.
- **Auto-Update on Checkpoints:** Whenever you finish a milestone, change default models/config, solve a non-trivial bug, or alter architecture, update `.agents/skills/fifi-dev/references/STATUS_AND_ROADMAP.md` and `.agents/skills/fifi-dev/references/DECISIONS.md` before concluding.
- **No Duplication:** Keep all roadmap, requirement, and ADR updates inside `.agents/skills/fifi-dev/references/` rather than creating parallel status docs elsewhere.
- **Git Branch & Main Checkpoint Rule:** Keep `main` exclusively on clean, verified working checkpoints (`verify.py` green). Start any future feature, refactor, or bugfix on a new branch off `main` (`git checkout -b <branch>`), verify everything cleanly, and merge back into `main`.

## Non-Negotiable Constraints
- Use **`C:\` ONLY** for models and caches (`D:\` is a portable HDD).
- Respect the **4 GB VRAM** Quadro T2000 Max-Q budget (`num_ctx <= 4096`, CPU VAD gating, dual-tier `qwen2.5:3b` + `qwen3.5:4b`).
- Verify every change with `.\.venv\Scripts\python.exe .agents\skills\fifi-dev\scripts\verify.py` (`ruff`, `mypy --strict`, offscreen `pytest`).
