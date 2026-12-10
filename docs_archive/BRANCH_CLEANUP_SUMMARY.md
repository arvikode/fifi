# Branch Cleanup Summary - Local Model Code Removed

**Date**: 2025-01-17  
**Branch**: `main`  
**Action**: Removed all local model references to keep main as Gemini Live only

---

## Branch Strategy

Fifi now has **two distinct branches**:

### 1. `main` Branch (Gemini Live Only)
- **Voice**: Gemini 4 Live (cloud)
- **Spatial Actions**: Gemini 4 Hydrogen Computer Use (cloud)
- **Automation**: CUA + Playwright + Windows MCP
- **Requirements**: Google AI Studio API key, internet connection
- **Local Models**: ❌ None
- **GPU**: ❌ Not required

### 2. `local-and-cloud` Branch (Dual Mode)
- **Voice Options**: Gemini Live OR Whisper (local)
- **LLM Options**: Gemini OR Ollama (local)
- **TTS Options**: Gemini OR Kokoro (local)
- **Mode Switching**: `fifi run` (cloud) or `fifi run --local` (offline)
- **Requirements**: Can run fully offline
- **Local Models**: ✅ Whisper, Ollama, Kokoro
- **GPU**: Optional (for faster local inference)

---

## Changes Made to `main` Branch

### File: `.env.example`

**Removed:**
```bash
# Optional overrides for Fifi settings (nested keys use __ delimiter)
# Uncomment and edit to override defaults from config.yaml.

FIFI_LLM__BASE_URL=http://127.0.0.1:11434/v1
FIFI_LLM__MODEL=qwen2.5:3b
# FIFI_LLM__API_KEY=ollama

# Optional deep reasoning / screen vision tier
FIFI_DEEP_LLM__BASE_URL=http://127.0.0.1:11434/v1
FIFI_DEEP_LLM__MODEL=qwen3.5:4b
# FIFI_DEEP_LLM__THINK=false

# FIFI_STT__MODEL_SIZE=small.en
# FIFI_STT__DEVICE=cpu
# FIFI_STT__COMPUTE_TYPE=int8

# FIFI_TTS__PROVIDER=auto
# FIFI_TTS__VOICE=af_heart
```

**Kept:**
```bash
# Google AI Studio API key — required for Gemini Live voice mode.
GEMINI_API_KEY=

# Optional: Separate API key for Gemini Computer Use
# GEMINI_COMPUTER_USE_API_KEY=

# FIFI_SAFETY__ALLOW_DELETE=false
```

**Reasoning**: Main branch is Gemini-only, no local LLM/STT/TTS.

---

### File: `docs/ARCHITECTURE_3_TIER.md`

**Before:**
```markdown
### Q: Does this work offline?
**A**: No. Computer Use requires Gemini/Claude API calls. The local pipeline (`--local` mode) doesn't support spatial tasks.
```

**After:**
```markdown
### Q: Does this work offline?
**A**: No. Gemini Live and Computer Use both require internet connection and Google AI API access.
```

**Reasoning**: No mention of `--local` mode on main branch.

---

### File: `docs/README.md`

**Before:**
```markdown
### Q: Does this work offline?
**A**: No. Computer Use requires Gemini API (internet). Local mode disabled.
```

**After:**
```markdown
### Q: Does this work offline?
**A**: No. Gemini Live and Computer Use both require internet and Google AI API access.
```

**Reasoning**: Clearer that the entire main branch is cloud-only.

---

### File: `docs/NEXT_STEPS.md`

**Removed:**
```markdown
- [ ] Test offline mode (gracefully disable Computer Use)
```

**Reasoning**: No offline mode on main branch.

---

## Verification

### ✅ Files Checked and Clean

| File | Status | Notes |
|------|--------|-------|
| `src/fifi/config.py` | ✅ Clean | No local model config classes |
| `src/fifi/providers/*.py` | ✅ Clean | No Whisper, Ollama, Kokoro providers |
| `config.example.yaml` | ✅ Clean | No LLM/STT/TTS sections |
| `.env.example` | ✅ Cleaned | Removed all FIFI_LLM/STT/TTS vars |
| `README.md` | ✅ Clean | Points to `local-and-cloud` branch for offline |
| `docs/*.md` | ✅ Cleaned | Removed `--local` mode mentions |

### ❌ NOT Removed (Intentional)

| Item | Location | Reason |
|------|----------|--------|
| Offline section | `README.md` lines 118-127 | Correctly points users to `local-and-cloud` branch |
| Local branch mention | Various docs | Helps users find the right branch for their needs |

---

## User Experience

### Users Want Cloud Only (Main Branch)
```powershell
git checkout main
uv sync --extra dev
# Add GEMINI_API_KEY to .env
uv run fifi run
```

**Gets:**
- Gemini Live voice (best quality)
- Gemini Computer Use (spatial tasks)
- No local models, no GPU needed
- Simple setup (just API key)

---

### Users Want Offline Option (Local-and-Cloud Branch)
```powershell
git checkout local-and-cloud
uv sync --extra dev
# Option 1: Cloud mode (add GEMINI_API_KEY)
uv run fifi run

# Option 2: Offline mode (no API key needed)
uv run fifi run --local
```

**Gets:**
- Dual mode: cloud OR offline
- Local models: Whisper, Ollama, Kokoro
- More setup (download models, optional GPU)
- Full offline capability

---

## Branch Comparison

| Feature | `main` | `local-and-cloud` |
|---------|--------|-------------------|
| Gemini Live | ✅ | ✅ |
| Gemini Computer Use | ✅ | ✅ |
| Local Whisper STT | ❌ | ✅ |
| Local Ollama LLM | ❌ | ✅ |
| Local Kokoro TTS | ❌ | ✅ |
| Offline mode | ❌ | ✅ (`--local` flag) |
| Setup complexity | Low | Medium |
| GPU required | No | Optional |
| Internet required | Yes | Optional |
| File size | Smaller | Larger (models) |

---

## Testing

### Test Main Branch is Clean
```powershell
# Should find NO matches
git checkout main
Select-String -Path .env.example -Pattern "FIFI_LLM|ollama|whisper"
# Expected: No results

# Should find matches (pointing to other branch)
Select-String -Path README.md -Pattern "local-and-cloud"
# Expected: 2 matches (correct pointers)
```

### Test Local-and-Cloud Branch Has Local Support
```powershell
git checkout local-and-cloud
Select-String -Path .env.example -Pattern "FIFI_LLM|ollama"
# Expected: Multiple matches (local config exists)
```

---

## Migration Guide

### Users on Old Main (Had Local Code)

**Before (old main):**
```bash
# .env had both Gemini and local options
GEMINI_API_KEY=...
FIFI_LLM__BASE_URL=http://127.0.0.1:11434/v1
```

**After (new main):**
```bash
# .env only has Gemini
GEMINI_API_KEY=...
```

**If you need local models:**
```powershell
git stash
git checkout local-and-cloud
git stash pop
uv sync --extra dev
```

---

## Rationale

### Why Separate Branches?

**Pros:**
1. **Cleaner main branch** - Simpler for 95% of users who want cloud-only
2. **Easier maintenance** - Don't need to test local mode on every main change
3. **Smaller codebase** - Main branch has fewer dependencies
4. **Clearer documentation** - Each branch's docs focus on its mode
5. **Better UX** - Users pick branch based on needs (cloud vs offline)

**Cons:**
1. Need to maintain two branches
2. Features added to main need manual porting to local-and-cloud
3. Users might not know which branch to use

**Decision**: Pros outweigh cons. Clear branch naming makes choice obvious.

---

## Documentation Updates

All documentation now consistently:
- ✅ Describes main as "Gemini Live only"
- ✅ Points to `local-and-cloud` branch for offline mode
- ✅ Removed `--local` flag mentions from main docs
- ✅ Removed Ollama/Whisper/Kokoro from main config examples
- ✅ Kept README.md section explaining branch choice

---

## Future Considerations

### If We Merge Branches Later

Could add runtime detection:
```python
# In app.py
if config.gemini_api_key:
    self._voice = GeminiLiveProvider(...)
elif config.whisper_enabled:
    self._voice = WhisperProvider(...)
else:
    raise RuntimeError("No voice provider configured")
```

**Tradeoff**: More complex code, harder to maintain.  
**Current approach**: Separate branches, cleaner code.

---

## Summary

✅ **Main branch is now 100% Gemini Live only**  
✅ **All local model code removed from main**  
✅ **Documentation updated to reflect branch strategy**  
✅ **Users can easily switch to `local-and-cloud` for offline mode**  
✅ **No breaking changes for existing cloud-only users**

---

**Status**: Complete  
**Branch**: `main`  
**Next**: User testing of 3-tier architecture
