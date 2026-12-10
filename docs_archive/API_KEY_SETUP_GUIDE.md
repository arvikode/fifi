# API Key Setup Guide - 3 Methods

Quick reference for setting up Gemini API keys in Fifi.

---

## Method 1: Shared Key (Easiest)

**Use Case**: Most users, simplest setup

### Via .env file (Recommended)
```bash
# .env
GEMINI_API_KEY=AIzaSy...your_key_here
```

### Via config.yaml
```yaml
# config.yaml
live:
  api_key: "AIzaSy...your_key_here"
```

### Via environment variable
```powershell
# PowerShell
$env:GEMINI_API_KEY = "AIzaSy...your_key_here"
uv run fifi run

# Or set permanently
[System.Environment]::SetEnvironmentVariable('GEMINI_API_KEY', 'AIzaSy...your_key_here', 'User')
```

**Result**: Both Gemini Live (voice) and Computer Use (spatial) use the same key.

---

## Method 2: Separate Keys via Environment Variables

**Use Case**: Quota management, billing separation

### Via .env file (Recommended)
```bash
# .env
GEMINI_API_KEY=AIzaSy...your_live_key
GEMINI_COMPUTER_USE_API_KEY=AIzaSy...your_computer_use_key
```

### Via environment variables
```powershell
# PowerShell
$env:GEMINI_API_KEY = "AIzaSy...your_live_key"
$env:GEMINI_COMPUTER_USE_API_KEY = "AIzaSy...your_computer_use_key"
uv run fifi run
```

**Result**: Gemini Live uses first key, Computer Use uses second key.

---

## Method 3: Separate Keys via Config File

**Use Case**: Committing config to git (but keep .env secret)

### config.yaml
```yaml
# config.yaml
live:
  api_key: "AIzaSy...your_live_key"

computer_use:
  enabled: true
  model: gemini-4-hydrogen
  api_key: "AIzaSy...your_computer_use_key"  # ← Separate key here
  environment: desktop
  # ... rest of config
```

**Warning**: Don't commit API keys to git! Use `.env` instead for secrets.

**Result**: Gemini Live uses `live.api_key`, Computer Use uses `computer_use.api_key`.

---

## Priority Order

Fifi loads API keys in this priority (first found wins):

### For Gemini Live:
1. `config.yaml` → `live.api_key`
2. Environment variable `GEMINI_API_KEY`
3. `.env` file → `GEMINI_API_KEY=...`

### For Computer Use:
1. `config.yaml` → `computer_use.api_key`
2. Environment variable `GEMINI_COMPUTER_USE_API_KEY`
3. `.env` file → `GEMINI_COMPUTER_USE_API_KEY=...`
4. **Fallback** to Gemini Live key (shared key mode)

---

## Examples

### Example 1: Only .env, shared key
```bash
# .env
GEMINI_API_KEY=AIzaSyABC123
```
**Result**:
- Live uses `AIzaSyABC123`
- Computer Use uses `AIzaSyABC123` (fallback)

---

### Example 2: .env with separate keys
```bash
# .env
GEMINI_API_KEY=AIzaSyABC123
GEMINI_COMPUTER_USE_API_KEY=AIzaSyDEF456
```
**Result**:
- Live uses `AIzaSyABC123`
- Computer Use uses `AIzaSyDEF456`

---

### Example 3: config.yaml overrides .env
```yaml
# config.yaml
computer_use:
  api_key: "AIzaSyXYZ789"
```
```bash
# .env
GEMINI_API_KEY=AIzaSyABC123
GEMINI_COMPUTER_USE_API_KEY=AIzaSyDEF456  # ← Ignored!
```
**Result**:
- Live uses `AIzaSyABC123` (from .env)
- Computer Use uses `AIzaSyXYZ789` (from config.yaml, overrides .env)

---

### Example 4: Environment variable overrides everything
```powershell
# PowerShell
$env:GEMINI_COMPUTER_USE_API_KEY = "AIzaSyENV999"
uv run fifi run
```
Even if config.yaml or .env have different keys, environment variable wins for Computer Use.

**Actually, correction**: Environment variables do NOT override config.yaml. The priority is:
1. config.yaml (highest)
2. Environment variable
3. .env file
4. Fallback (lowest)

---

## Verification

### Check which keys are loaded:
```powershell
uv run python -c "from fifi.config import FifiConfig; cfg = FifiConfig.load(); print(f'Live key: {cfg.live.api_key[:20]}...'); print(f'CU key: {cfg.computer_use.api_key[:20]}...')"
```

**Expected output (shared key)**:
```
Live key: AIzaSyABC123...
CU key: AIzaSyABC123...
```

**Expected output (separate keys)**:
```
Live key: AIzaSyABC123...
CU key: AIzaSyDEF456...
```

---

## Recommendations

### For Most Users:
✅ Use **Method 1** (shared key via .env)
```bash
# .env
GEMINI_API_KEY=your_key_here
```

### For Teams/Production:
✅ Use **Method 2** (separate keys via .env)
```bash
# .env
GEMINI_API_KEY=your_live_key
GEMINI_COMPUTER_USE_API_KEY=your_computer_use_key
```

### Never Do This:
❌ Commit API keys to git in `config.yaml`
❌ Share your `.env` file (it's gitignored for a reason)
❌ Use hardcoded keys in code

---

## Security Best Practices

1. **Keep .env local**
   - `.env` is in `.gitignore` (never committed)
   - Each developer/server has their own `.env`

2. **Use environment variables in production**
   ```powershell
   # On production server
   [System.Environment]::SetEnvironmentVariable('GEMINI_API_KEY', 'prod_key', 'Machine')
   ```

3. **Rotate keys regularly**
   - Generate new keys quarterly
   - Revoke old keys after rotation

4. **Use separate keys for dev/prod**
   ```bash
   # .env.dev
   GEMINI_API_KEY=dev_key

   # .env.prod (not in git!)
   GEMINI_API_KEY=prod_key
   ```

---

## Troubleshooting

### "No API key configured"
**Check 1**: Does `.env` file exist?
```powershell
Test-Path .env
Get-Content .env | Select-String "GEMINI_API_KEY"
```

**Check 2**: Is key valid format?
```
✅ GEMINI_API_KEY=AIzaSyABC123...
❌ GEMINI_API_KEY = AIzaSyABC123  (extra spaces)
❌ GEMINI_API_KEY="AIzaSy..."     (quotes not needed)
```

**Check 3**: Did you restart Fifi after changing .env?
```powershell
# Restart required after .env changes
uv run fifi run
```

---

### "API 401 Unauthorized"
**Cause**: Invalid or expired API key

**Fix**:
1. Verify key at https://aistudio.google.com/app/apikey
2. Generate new key if needed
3. Update `.env` with new key
4. Restart Fifi

---

### "Rate limit exceeded"
**Cause**: Too many requests on shared key

**Fix**: Switch to separate keys (Method 2)
```bash
# .env
GEMINI_API_KEY=your_live_key               # For voice (high volume)
GEMINI_COMPUTER_USE_API_KEY=your_cu_key    # For spatial (low volume)
```

---

## Summary

| Method | Setup File | Use Case | Priority |
|--------|-----------|----------|----------|
| Shared key | `.env` | Most users | ⭐⭐⭐ Recommended |
| Separate keys (.env) | `.env` | Quota mgmt | ⭐⭐ Advanced |
| Separate keys (config) | `config.yaml` | Config versioning | ⭐ Expert |
| Environment vars | PowerShell | CI/CD, production | ⭐⭐ Automation |

**Start with Method 1** (shared key in `.env`). Upgrade to Method 2 (separate keys) only if you hit rate limits or need billing separation.

---

**Quick Start**:
```bash
# 1. Create .env file
"GEMINI_API_KEY=your_key_here" | Out-File -Encoding UTF8 .env

# 2. Test
uv run python quick_check.py

# 3. Run
uv run fifi run
```

Done! 🚀
