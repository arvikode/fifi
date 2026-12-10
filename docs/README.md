# Fifi Documentation

Complete documentation for Fifi 3-Tier Architecture.

---

## Documentation Location

**All documentation is in the SKILL file**:
- **[../.agents/skills/fifi-dev/SKILL.md](../.agents/skills/fifi-dev/SKILL.md)** - Complete guide (read this!)

This is the single source of truth for:
- Setup and installation
- Architecture and system design
- Configuration (all providers)
- Development workflow
- Testing procedures
- Troubleshooting

**Start here**: Read SKILL.md from top to bottom, section by section.

---

## Quick Links

### Essential References
- **[SKILL.md](../.agents/skills/fifi-dev/SKILL.md)** - Master document
- **[references/REQUIREMENTS.md](../.agents/skills/fifi-dev/references/REQUIREMENTS.md)** - System constraints
- **[references/DECISIONS.md](../.agents/skills/fifi-dev/references/DECISIONS.md)** - Architecture decisions
- **[references/STATUS_AND_ROADMAP.md](../.agents/skills/fifi-dev/references/STATUS_AND_ROADMAP.md)** - Current status

### Configuration
- **[../.env.example](../.env.example)** - Environment variables
- **[../config.example.yaml](../config.example.yaml)** - Configuration options

---

## For New Contributors

```powershell
# 1. Read the master doc
Get-Content .agents\skills\fifi-dev\SKILL.md

# 2. Set up API keys
copy .env.example .env
# Edit .env: VOICE_API_KEY=your_key

# 3. Run Fifi
uv run fifi run
```

---

## For Agents

**Session onboarding**:
1. Load skill: `skill::fifi-dev`
2. Read SKILL.md sections 1-11
3. Check references/STATUS_AND_ROADMAP.md
4. Start coding

**Before every commit**:
```powershell
.\.venv\Scripts\python.exe .agents\skills\fifi-dev\scripts\verify.py
```

---

**Version**: 1.0 (Model-Agnostic)  
**Last Updated**: 2025-01-17
