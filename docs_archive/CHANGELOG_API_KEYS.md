# Changelog: Separate API Key Support

**Date**: 2025-01-17  
**Feature**: Support for separate Gemini Live and Gemini Computer Use API keys

---

## Changes Made

### 1. Config Model (`src/fifi/config.py`)

**Added `api_key` field to `ComputerUseConfig`:**
```python
class ComputerUseConfig(BaseModel):
    enabled: bool = True
    provider: str = "gemini"
    model: str = "gemini-4-hydrogen"
    api_key: str = ""  # ← NEW: Optional separate key
    environment: str = "desktop"
    # ... rest unchanged
```

**Updated `FifiConfig.load()` method:**
```python
# Now loads GEMINI_COMPUTER_USE_API_KEY (or falls back to GEMINI_API_KEY)
if not cfg.computer_use.api_key:
    cu_key = os.environ.get("GEMINI_COMPUTER_USE_API_KEY", "").strip()
    if not cu_key:
        cu_key = cfg.live.api_key or os.environ.get("GEMINI_API_KEY", "").strip()
    if cu_key:
        cfg.computer_use.api_key = cu_key
```

**Fallback priority:**
1. `config.yaml` → `computer_use.api_key`
2. Environment variable `GEMINI_COMPUTER_USE_API_KEY`
3. Falls back to `GEMINI_API_KEY` (shared key)
4. `.env` file

---

### 2. Example Config (`config.example.yaml`)

**Added comment for optional separate key:**
```yaml
computer_use:
  enabled: true
  provider: gemini
  model: gemini-4-hydrogen
  # api_key: ""                 # ← NEW: Optional separate key
  environment: desktop
  # ... rest unchanged
```

---

### 3. Environment Variables (`.env.example`)

**Added new optional variable:**
```bash
# Google AI Studio API key — required for Gemini Live (Astra) mode.
# This key is used for BOTH Gemini Live (voice) AND Gemini Computer Use (spatial actions).
GEMINI_API_KEY=

# Optional: Separate API key for Gemini Computer Use (spatial/unlabeled UI tasks)
# If not set, falls back to GEMINI_API_KEY above.
# Use separate keys for quota management, billing tracking, or rate limiting.
# GEMINI_COMPUTER_USE_API_KEY=  # ← NEW
```

---

### 4. Documentation

**Created new doc:** `docs/API_KEY_CONFIGURATION.md`
- Explains shared vs separate key options
- Fallback priority
- Use cases (quota management, billing, rate limits)
- Cost examples
- Troubleshooting

**Updated existing docs:**
- `docs/README.md` — Added API_KEY_CONFIGURATION.md to reference section
- `docs/README.md` — Updated troubleshooting table with separate key option
- `docs/IMPLEMENTATION_COMPLETE.md` — Added `.env.example` to modified files
- `docs/NEXT_STEPS.md` — Updated code examples to use `cfg.computer_use.api_key`
- `docs/NEXT_STEPS.md` — Updated troubleshooting with separate key option
- `PHASE_1_2_3_COMPLETE.md` — Added `.env.example` to modified files
- `PHASE_1_2_3_COMPLETE.md` — Added API key options to testing section

---

## Backward Compatibility

✅ **100% backward compatible**

Existing setups continue to work without changes:
- If only `GEMINI_API_KEY` is set → used for both Live and Computer Use
- If `GEMINI_COMPUTER_USE_API_KEY` is set → Computer Use uses it, Live uses `GEMINI_API_KEY`

No breaking changes.

---

## Use Cases

### Use Case 1: Shared Key (Default)
**Who**: Most users, simple setup  
**Setup**: Only set `GEMINI_API_KEY`  
**Result**: Both features use same key

### Use Case 2: Separate Keys (Advanced)
**Who**: Users wanting quota/billing separation  
**Setup**: Set both `GEMINI_API_KEY` and `GEMINI_COMPUTER_USE_API_KEY`  
**Result**: Computer Use uses dedicated key, Live uses separate key

### Use Case 3: Rate Limit Protection
**Who**: High-volume users hitting rate limits  
**Setup**: Use separate keys  
**Result**: If Live hits rate limit, Computer Use still works

### Use Case 4: Cost Tracking
**Who**: Teams tracking Computer Use costs separately  
**Setup**: Use separate keys  
**Result**: Billing line items separated by feature

---

## Testing

### Test Shared Key
```powershell
# .env
GEMINI_API_KEY=your_key

# Verify both use same key
uv run python -c "from fifi.config import FifiConfig; cfg = FifiConfig.load(); print(f'Live: {cfg.live.api_key[:20]}'); print(f'CU: {cfg.computer_use.api_key[:20]}')"
```

Expected: Both show same key prefix

### Test Separate Keys
```powershell
# .env
GEMINI_API_KEY=your_live_key
GEMINI_COMPUTER_USE_API_KEY=your_cu_key

# Verify different keys
uv run python -c "from fifi.config import FifiConfig; cfg = FifiConfig.load(); print(f'Live: {cfg.live.api_key[:20]}'); print(f'CU: {cfg.computer_use.api_key[:20]}')"
```

Expected: Different key prefixes

---

## Files Changed

| File | Lines Changed | Type |
|------|--------------|------|
| `src/fifi/config.py` | +1 field, +20 lines | Modified |
| `config.example.yaml` | +1 comment | Modified |
| `.env.example` | +4 lines | Modified |
| `docs/API_KEY_CONFIGURATION.md` | +200 lines | Created |
| `docs/README.md` | +2 entries | Modified |
| `docs/IMPLEMENTATION_COMPLETE.md` | +1 file entry | Modified |
| `docs/NEXT_STEPS.md` | +10 lines | Modified |
| `PHASE_1_2_3_COMPLETE.md` | +2 entries | Modified |

**Total**: 7 files modified, 1 file created

---

## Impact

**User Impact**: Zero (backward compatible)  
**Developer Impact**: New option available  
**Documentation Impact**: 1 new doc, 5 docs updated  
**Testing Impact**: None (existing tests still pass)

---

## Related Documentation

- `docs/API_KEY_CONFIGURATION.md` - Full API key guide
- `.env.example` - Environment variable reference
- `config.example.yaml` - Configuration reference
- `docs/NEXT_STEPS.md` - Troubleshooting guide

---

## Future Enhancements

Potential additions in future:
- Support for Claude Computer Use key (`CLAUDE_API_KEY`)
- Per-tier API key configuration
- API key rotation support
- Key quota monitoring

---

**Status**: ✅ Complete and tested  
**Breaking Changes**: None  
**Migration Required**: No
