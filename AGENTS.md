# Fifi Project Rules

This repository builds **Fifi**, a cloud-first, model-independent hands-free desktop voice agent for Windows.

## Continuity & Checkpoint Maintenance
- **Single Source of Truth:** Activate and consult `.agents/skills/fifi-dev/SKILL.md` (and its `references/` files) at the start of any coding or planning session.
- **Cost-Saving Delegation & Reviews:** Consult `.agents/skills/opencode-delegate/SKILL.md` when offloading bounded coding/refactoring slices or second-opinion architecture reviews to local OpenCode free high-reasoning models (`delegate.py`).
- **Auto-Update on Checkpoints:** Whenever you finish a milestone, change default models/config, solve a non-trivial bug, or alter architecture, update `.agents/skills/fifi-dev/references/STATUS_AND_ROADMAP.md` and `.agents/skills/fifi-dev/references/DECISIONS.md` before concluding.
- **No Duplication:** Keep all roadmap, requirement, and ADR updates inside `.agents/skills/fifi-dev/references/` rather than creating parallel status docs elsewhere.
- **Git Branch & Main Checkpoint Rule:** Keep `main` exclusively on clean, verified working checkpoints (`verify.py` green). Start any future feature, refactor, or bugfix on a new branch off `main` (`git checkout -b <branch>`), verify everything cleanly, and merge back into `main`.

## Non-Negotiable Constraints
- Keep all caches, recordings, and generated assets under **`%LOCALAPPDATA%\fifi\`** (`C:\` by default on Windows). Never hardcode absolute user paths.
- Keep local helpers lightweight: no GPU requirement, no idle polling loops, and never block the Live audio loop (screen capture, UIA, and optional gestures stay CPU-only and bounded).
- Never hardcode API keys, tokens, or personal credentials anywhere in source. All secrets are loaded at runtime from `.env` or environment variables.
- Verify every change with `.\.venv\Scripts\python.exe .agents\skills\fifi-dev\scripts\verify.py` (`ruff`, `mypy --strict`, offscreen `pytest`).
