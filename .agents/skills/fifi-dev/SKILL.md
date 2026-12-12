---
name: fifi-dev
description: >-
  Single source of truth for building, testing, and maintaining Fifi.
  Activate at the start of any coding or planning session.
---

# Fifi Development Skill

**Complete guide for building, testing, and maintaining Fifi voice agent with 3-tier architecture.**

---

## Table of Contents

1. [Overview](#overview)
2. [Branches](#branches)
3. [Quick Setup](#quick-setup)
4. [Architecture](#architecture)
5. [Configuration](#configuration)
6. [Development Workflow](#development-workflow)
7. [Testing](#testing)
8. [Reference Documents](#reference-documents)
9. [Troubleshooting](#troubleshooting)

---

## Overview

Fifi is a hands-free voice agent for Windows that uses:
- **Voice Provider** (Gemini Live) - Real-time transcription
- **3-Tier Routing** - CLI → Desktop → Browser → Computer Use
- **Computer Use Provider** (Gemini or Claude) - Vision-based spatial automation

**Key Innovation**: 90% actions use free tiers (CUA, Playwright), 10% use AI-powered Computer Use.

---

## Branches

| Branch | Description | Use Case |
|--------|-------------|----------|
| **`main`** | Gemini Live cloud runtime (canonical) | Most users, simplest setup |
| `feat/gemini-live-only` | Experimental Gemini features | Testing |

**Default**: `main` branch (this document)

---

## Quick Setup

### For New Contributors (3 steps)

```powershell
# 1. Configure API keys
copy .env.example .env
# Edit .env and set:
#   VOICE_API_KEY=your_key
#   COMPUTER_USE_API_KEY=your_key
# Get Gemini keys at https://aistudio.google.com/app/apikey

# 2. Install dependencies
uv sync --extra dev

# 3. Run Fifi
uv run fifi run
```

**No model downloads. No GPU needed.**

### For Agents (Session Onboarding)

Before designing or editing:
1. Read [references/REQUIREMENTS.md](./references/REQUIREMENTS.md)
2. Read [references/DECISIONS.md](./references/DECISIONS.md)
3. Read [references/STATUS_AND_ROADMAP.md](./references/STATUS_AND_ROADMAP.md)

**Always run before and after changes**:
```powershell
.\.venv\Scripts\python.exe .agents\skills\fifi-dev\scripts\verify.py
```

---

## Architecture

### System Overview

```
User Voice Input
  ↓
Voice Provider (Gemini Live) - Transcription
  ↓
TierRouter - Pattern matching + context awareness
  ↓
TierOrchestrator - Execute with fallback
  ├─→ Tier 1: CLI (20% actions, free, <100ms)
  ├─→ Tier 2: Desktop CUA (40% actions, free, 200-500ms)
  ├─→ Tier 3: Browser Playwright (30% actions, free, 300-800ms)
  └─→ Tier 4: Computer Use (10% actions, $0.002/action, 1-3s)
       ├─→ Gemini 4 Live (shared planner model for now)
       └─→ Claude 3.5 Sonnet (alternative)
```

### Core Components

**1. Voice Provider** (`src/fifi/providers/gemini_live.py`)
- Real-time audio transcription
- Uses Gemini 4 Live model
- API Key: `VOICE_API_KEY` or `GEMINI_API_KEY`

**2. Tier Router** (`src/fifi/core/tier_router.py`)
- Analyzes user intent
- Routes to optimal tier (CLI/Desktop/Browser/Computer Use)
- Returns: `RoutingDecision(tier, reason, confidence, fallback_tier)`

**3. Tier Orchestrator** (`src/fifi/core/tier_orchestrator.py`)
- Executes action in chosen tier
- Automatic fallback if primary fails
- Supports single-turn and multi-turn modes

**4. Computer Use Provider** (`src/fifi/providers/computer_use_gemini.py`)
- Vision-based GUI automation
- Supports Gemini and Claude models
- API Key: `COMPUTER_USE_API_KEY` or provider-specific

### Tier Details

| Tier | Use Case | Tools | Accuracy | Cost | Latency |
|------|----------|-------|----------|------|---------|
| **CLI** | System commands | subprocess, Win32 | 95% | $0 | <100ms |
| **Desktop** | Labeled UI | CUA, Windows MCP | 85% | $0 | 200-500ms |
| **Browser** | Web navigation | Playwright MCP | 90% | $0 | 300-800ms |
| **Computer Use** | Spatial tasks | Gemini/Claude API | 60-80% | $0.002-$0.015 | 1-3s |

**Examples**:
- "What time is it?" → CLI
- "Click the Save button" → Desktop CUA
- "Go to YouTube" → Browser Playwright
- "Draw a circle in Paint" → Computer Use (vision)

### Multi-Turn Mode

For complex tasks (drawing, multi-step workflows):

```
Turn 1: Capture screenshot → Plan action → Execute
Turn 2: Capture screenshot → Plan next action → Execute
Turn 3: Capture screenshot → Plan next action → Execute
...
Turn N: Task complete (is_complete=true)
```

**Configuration**: `max_turns: 50` in config.yaml

---

## Configuration

### Environment Variables (.env)

**Required**:
```bash
# Voice provider (Gemini Live by default)
VOICE_API_KEY=your_key

# Computer use provider (shares the Live model for now)
COMPUTER_USE_API_KEY=your_key
```

**Optional** (provider-specific):
```bash
# For explicit Gemini usage
GEMINI_API_KEY=your_key

# For Claude Computer Use
ANTHROPIC_API_KEY=your_key
```

**Key Priority** (voice):
1. `config.yaml` → `live.api_key`
2. Environment `VOICE_API_KEY`
3. Environment `GEMINI_API_KEY` (backward compat)
4. `.env` file

**Key Priority** (computer use, provider=gemini):
1. `config.yaml` → `computer_use.api_key`
2. Environment `COMPUTER_USE_API_KEY`
3. Environment `GEMINI_COMPUTER_USE_API_KEY` (legacy)
4. `.env` file
5. Fallback to `VOICE_API_KEY`

**Key Priority** (computer use, provider=claude):
1. Provider-specific: `ANTHROPIC_API_KEY`
2. Generic: `COMPUTER_USE_API_KEY`
3. Fallback to `VOICE_API_KEY`

### Configuration File (config.yaml)

```yaml
# Voice settings (Gemini Live)
live:
  model: gemini-4-live
  voice_name: Aoede
  stream_vision_fps: 1.0

# Computer Use settings
computer_use:
  enabled: true
  provider: gemini                # gemini | claude
  model: gemini-4-live           # shares the Live model; swap in a CU model later
  environment: desktop            # browser | desktop | mobile
  confidence_threshold: 0.75      # 0.0-1.0, higher = use less often
  max_turns: 50                   # Max actions for complex tasks
  timeout_seconds: 30.0

# MCP settings (CUA + Playwright)
mcp:
  enabled: true
  playwright_enabled: true
  windows_enabled: true

# Safety
safety:
  allow_delete: false
  confirm_destructive: true
```

**Provider Models**:
- **Gemini**: `gemini-4-live` (shared with the Live conversation; current default)
- **Gemini**: `gemini-4-hydrogen` ($0.002/action, 70% accuracy)
- **Gemini**: `gemini-4-neon` ($0.003/action, 75% accuracy)
- **Claude**: `claude-3-5-sonnet-20241022` ($0.015/action, 80% accuracy)

### Configuration Examples

**Example 1: Gemini for Everything**
```bash
# .env
VOICE_API_KEY=your_gemini_key
COMPUTER_USE_API_KEY=your_gemini_key  # Same key
```

**Example 2: Gemini + Claude**
```bash
# .env
VOICE_API_KEY=your_gemini_key
ANTHROPIC_API_KEY=your_claude_key
```
```yaml
# config.yaml
computer_use:
  provider: claude
  model: claude-3-5-sonnet-20241022
```

**Example 3: Separate Quota Management**
```bash
# .env
VOICE_API_KEY=your_key_1          # High volume (voice)
COMPUTER_USE_API_KEY=your_key_2   # Low volume (computer use)
```

---

## Development Workflow

### File Structure

```
puppet/
├── src/fifi/
│   ├── core/
│   │   ├── app.py              # Main application
│   │   ├── tier_router.py      # Intent routing
│   │   └── tier_orchestrator.py # Tier execution
│   ├── providers/
│   │   ├── gemini_live.py      # Gemini Live voice
│   │   └── computer_use_gemini.py # Computer Use
│   ├── tools/
│   │   ├── cua_bridge.py       # Windows UIA automation
│   │   ├── mcp_bridge.py       # MCP server bridge
│   │   └── fifi_harness.py    # 12 automation tools
│   └── config.py               # Configuration loading
├── tests/
│   └── test_tier_integration.py
├── .agents/skills/fifi-dev/
│   ├── SKILL.md                # This file
│   ├── references/
│   │   ├── REQUIREMENTS.md
│   │   ├── DECISIONS.md
│   │   └── STATUS_AND_ROADMAP.md
│   └── scripts/
│       └── verify.py           # Linting + type checking
├── .env                        # API keys (gitignored)
├── .env.example                # Key template
├── config.yaml                 # Custom settings (gitignored)
├── config.example.yaml         # Default settings
├── SETUP.md                    # Installation guide
├── ARCHITECTURE.md             # System design
├── TESTING.md                  # Testing guide
└── COMPLETE.md                 # Implementation summary
```

### Adding a New Feature

1. **Plan**
   - Read `references/REQUIREMENTS.md` for constraints
   - Check `references/DECISIONS.md` for prior choices
   - Update `references/STATUS_AND_ROADMAP.md` if needed

2. **Branch**
   ```powershell
   git checkout main
   git pull
   git checkout -b feat/your-feature
   ```

3. **Implement**
   - Write code following existing patterns
   - Add docstrings (Google style)
   - Type hints required (`mypy --strict`)

4. **Test**
   ```powershell
   # Run verification (ruff + mypy + pytest)
   .\.venv\Scripts\python.exe .agents\skills\fifi-dev\scripts\verify.py
   ```

5. **Commit**
   ```powershell
   git add .
   git commit -m "feat: add your feature"
   git push -u origin feat/your-feature
   ```

6. **Checkpoint**
   - Update `references/STATUS_AND_ROADMAP.md`
   - Merge to main: `git checkout main && git merge feat/your-feature`

### Modifying Routing Logic

**File**: `src/fifi/core/tier_router.py`

Add new patterns:
```python
# Add to appropriate pattern list
_VISION_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"\bdraw\s+(a|an|the)\s+\w+", "Drawing task"),
    # Add your pattern here:
    (r"\byour\s+pattern\b", "Your reason"),
)
```

**Always verify**:
```python
decision = route_intent("your test input")
assert decision.tier == ExecutionTier.COMPUTER_USE
```

### Adding a New Provider

1. Create provider file: `src/fifi/providers/your_provider.py`

2. Implement required methods:
```python
class YourComputerUseProvider:
    def plan_action(self, screenshot, user_prompt, viewport_width, viewport_height):
        """Plan next action."""
        pass
    
    def execute_task_multi_turn(self, screenshot, user_prompt, ...):
        """Execute full task until complete."""
        pass
```

3. Update `src/fifi/config.py`:
```python
# In FifiConfig.load():
if cfg.computer_use.provider == "your_provider":
    # Check for YOUR_PROVIDER_API_KEY
    cu_key = os.environ.get("YOUR_PROVIDER_API_KEY", "").strip()
```

4. Update `config.example.yaml`:
```yaml
computer_use:
  provider: your_provider     # gemini | claude | your_provider
  model: your-model-name
```

---

## Testing

### Quick Tests

```powershell
# 1. Voice transcription (CLI tier)
uv run fifi run
Say: "Hey Fifi, what time is it?"
Expected: CLI responds with time

# 2. Desktop automation (Desktop tier)
Say: "Hey Fifi, open Calculator"
Expected: Calculator opens

# 3. Computer Use (critical test)
Say: "Hey Fifi, draw a circle in Paint"
Expected: Circle drawn with 60-70% accuracy
```

### Integration Tests

```powershell
# Run full test suite
uv run pytest tests/ -v

# Integration tests only
uv run pytest tests/test_tier_integration.py -v
```

### Verification Script

**Always run before commit**:
```powershell
.\.venv\Scripts\python.exe .agents\skills\fifi-dev\scripts\verify.py
```

Checks:
- `ruff check src tests` - Code linting
- `mypy --strict src` - Type checking
- `pytest -m "not integration"` - Unit tests

### Measuring Accuracy

**Manual Method** (20 drawing tasks):
```
1. "Draw a circle" - Success/Fail
2. "Draw a square" - Success/Fail
...
20. "Draw a heart" - Success/Fail

Accuracy = (Successes / 20) × 100%
Target: 60-70%
```

**Log Analysis**:
```powershell
# Check tier usage
Get-Content "$env:LOCALAPPDATA\fifi\logs\fifi_session.log" | Select-String "tier_orchestrator:route"

# Count Computer Use actions
$cu = (Get-Content "$env:LOCALAPPDATA\fifi\logs\fifi_session.log" | Select-String "tier=computer_use").Count
$total = (Get-Content "$env:LOCALAPPDATA\fifi\logs\fifi_session.log" | Select-String "tier_orchestrator:route").Count
Write-Host "Computer Use: $cu / $total = $(($cu/$total*100).ToString('0.0'))%"

# Target: <15%
```

### Cost Monitoring

```powershell
# Count Computer Use actions today
$today = Get-Date -Format "yyyy-MM-dd"
$cu_actions = (Get-Content "$env:LOCALAPPDATA\fifi\logs\fifi_session.log" | Select-String "computer_use:planned_action" | Select-String $today).Count

# Calculate cost (Gemini: $0.002/action)
$cost = $cu_actions * 0.002
Write-Host "Computer Use actions today: $cu_actions"
Write-Host "Estimated cost: `$$cost"

# Target: <$0.50/day for 8-hour workday
```

---

## Reference Documents

### Core References (Read Before Coding)

1. **[references/REQUIREMENTS.md](./references/REQUIREMENTS.md)**
   - System requirements
   - Constraints (Windows-only, cloud-first, etc.)
   - Non-negotiable rules

2. **[references/DECISIONS.md](./references/DECISIONS.md)**
   - Architecture decisions (ADRs)
   - Model benchmarks
   - Why certain approaches were chosen/rejected

3. **[references/STATUS_AND_ROADMAP.md](./references/STATUS_AND_ROADMAP.md)**
   - Current status
   - Completed milestones
   - Upcoming features
   - Known issues

### Implementation Docs (Root Directory)

4. **[SETUP.md](../../../SETUP.md)** - Installation and configuration
5. **[ARCHITECTURE.md](../../../ARCHITECTURE.md)** - System design deep dive
6. **[TESTING.md](../../../TESTING.md)** - Testing procedures
7. **[COMPLETE.md](../../../COMPLETE.md)** - Implementation summary

### Configuration References

8. **[.env.example](../../../.env.example)** - Environment variable template
9. **[config.example.yaml](../../../config.example.yaml)** - Configuration options

---

## Troubleshooting

### "No API key configured"

**Check**:
```powershell
# Verify .env exists
Test-Path .env

# Check keys are set
Get-Content .env | Select-String "API_KEY"
```

**Fix**: Add keys to `.env` (no quotes needed):
```bash
VOICE_API_KEY=AIzaSy...
COMPUTER_USE_API_KEY=AIzaSy...
```

### "API 401 Unauthorized"

**Causes**:
- Invalid API key
- Expired key
- Wrong provider key (e.g., using Gemini key with provider=claude)

**Fix**:
1. Verify key at provider console
2. Regenerate if needed
3. Update `.env`
4. Restart Fifi

### "Computer Use not being used"

**Check routing decision**:
```powershell
Get-Content "$env:LOCALAPPDATA\fifi\logs\fifi_session.log" | Select-String "tier_orchestrator:route"
```

**Adjust confidence threshold**:
```yaml
# config.yaml
computer_use:
  confidence_threshold: 0.60  # Lower = use more often (default: 0.75)
```

### "Drawing accuracy <60%"

**Possible causes**:
1. Using wrong model (check `computer_use.model` in config)
2. Screenshot quality too low (increase `vision_max_width`)
3. Viewport too small (maximize Paint window)

**Check logs**:
```powershell
Get-Content "$env:LOCALAPPDATA\fifi\logs\fifi_session.log" | Select-String "computer_use:planned_action"
```

### "Costs higher than expected"

**Analyze usage**:
```powershell
# Check Computer Use percentage
$logs = Get-Content "$env:LOCALAPPDATA\fifi\logs\fifi_session.log"
$total = ($logs | Select-String "tier_orchestrator:route").Count
$cu = ($logs | Select-String "tier=computer_use").Count
Write-Host "Computer Use: $(($cu/$total*100).ToString('0.0'))% (target: <15%)"
```

**Fix**:
- Increase `confidence_threshold` to 0.80 or 0.85
- Review routing patterns (may be over-routing to Computer Use)

---

## Runtime Notes

`main` is cloud-first and runs entirely on the Gemini Live runtime:
- Gemini Live for voice input and spoken output.
- MCP servers for automation (CUA + Playwright via MCP).
- Computer Use for spatial tasks.

---

## Git Workflow

### Keep main clean (working checkpoints only)

```powershell
# Always start feature branches from main
git checkout main
git pull
git checkout -b feat/your-feature

# Develop and test
# ... make changes ...
.\.venv\Scripts\python.exe .agents\skills\fifi-dev\scripts\verify.py

# Commit to feature branch
git add .
git commit -m "feat: your feature"

# When ready and verified, merge to main
git checkout main
git merge feat/your-feature
git push

# Delete feature branch
git branch -d feat/your-feature
```

### Never commit to main directly

**Rule**: Main must always be in a working state (verify.py passes).

### Checkpoint updates

After major milestones, update:
```powershell
# Update references
notepad .agents\skills\fifi-dev\references\STATUS_AND_ROADMAP.md
notepad .agents\skills\fifi-dev\references\DECISIONS.md

# Commit checkpoint
git add .agents\skills\fifi-dev\references
git commit -m "docs: update status checkpoint"
```

---

## Performance Targets

| Metric | Target | How to Measure |
|--------|--------|----------------|
| **Drawing accuracy** | 60-70% | Manual test 20 drawings |
| **Computer Use usage** | <15% of actions | Log analysis |
| **Daily cost** | <$0.50 | Action count × $0.002 |
| **Latency per action** | <3s average | Log timestamps |
| **Test suite** | 100% pass | `pytest tests/` |
| **Verify script** | Pass | `verify.py` |

---

## Quick Reference

### Common Commands

```powershell
# Start Fifi
uv run fifi run

# Run tests
uv run pytest tests/ -v

# Verify code quality
.\.venv\Scripts\python.exe .agents\skills\fifi-dev\scripts\verify.py

# Check logs
Get-Content "$env:LOCALAPPDATA\fifi\logs\fifi_session.log" -Tail 50

# Check tier usage
Get-Content "$env:LOCALAPPDATA\fifi\logs\fifi_session.log" | Select-String "tier="

# Check API calls
Get-Content "$env:LOCALAPPDATA\fifi\logs\fifi_session.log" | Select-String "computer_use:planned_action"

# Inspect target-grounding stages in the newest debug recording
$recording = Get-ChildItem "$env:LOCALAPPDATA\fifi\logs\recordings" -Directory |
    Sort-Object Name -Descending | Select-Object -First 1
Get-Content (Join-Path $recording.FullName "events.jsonl") |
    ForEach-Object { $_ | ConvertFrom-Json } |
    Where-Object kind -eq "grounding_debug" |
    Select-Object ts, trace_id, stage, result, target, method, foreground_process,
        candidate_count, element_count, matched, screen_point, pixel_diff, error_type, error
```

Grounding events share a `trace_id` for each inspect/click attempt. They record whether DOM,
world-graph, UIA, or vision lookup matched; UIA/vision errors; the selected coordinate source;
the actual screen point; and whether the screen changed after the click. Events are written only
when debug recording is enabled and pass through the normal telemetry redaction.

### Key Files to Check

**Before coding**:
- `references/REQUIREMENTS.md` - Constraints
- `references/DECISIONS.md` - Prior choices
- `references/STATUS_AND_ROADMAP.md` - Current state

**Configuration**:
- `.env` - API keys
- `config.yaml` - Settings (create from `config.example.yaml`)

**Core logic**:
- `src/fifi/core/tier_router.py` - Routing patterns
- `src/fifi/core/tier_orchestrator.py` - Execution logic
- `src/fifi/providers/computer_use_gemini.py` - Computer Use API

---

**Version**: 1.0 (Model-Agnostic)  
**Last Updated**: 2025-01-17  
**Status**: Production-ready

**Agent Note**: This is the definitive guide. All other docs (SETUP.md, ARCHITECTURE.md, etc.) are expansions of sections here. Read this skill first, refer to other docs for details.
