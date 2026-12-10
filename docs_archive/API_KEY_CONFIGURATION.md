# API Key Configuration

Fifi supports using the same API key for both Gemini Live and Gemini Computer Use, or separate keys if you need to track/limit usage independently.

## Option 1: Shared Key (Default)

Use the same key for both features:

**`.env` file:**
```bash
GEMINI_API_KEY=AIzaSy...your_key_here
```

Both Gemini Live (voice) and Gemini Computer Use (spatial actions) will use this key.

## Option 2: Separate Keys

Use different keys for quota management, billing separation, or rate limiting:

**`.env` file:**
```bash
# Gemini Live voice (high volume, continuous)
GEMINI_API_KEY=AIzaSy...your_live_key

# Gemini Computer Use (low volume, expensive)
GEMINI_COMPUTER_USE_API_KEY=AIzaSy...your_computer_use_key
```

**OR in `config.yaml`:**
```yaml
live:
  api_key: "AIzaSy...your_live_key"

computer_use:
  api_key: "AIzaSy...your_computer_use_key"
```

## Fallback Priority

The config loader uses this priority:

### For Gemini Live:
1. `config.yaml` → `live.api_key`
2. Environment variable `GEMINI_API_KEY`
3. `.env` file → `GEMINI_API_KEY=...`

### For Gemini Computer Use:
1. `config.yaml` → `computer_use.api_key`
2. Environment variable `GEMINI_COMPUTER_USE_API_KEY`
3. Falls back to `GEMINI_API_KEY` (shared key)
4. `.env` file → `GEMINI_COMPUTER_USE_API_KEY=...` or `GEMINI_API_KEY=...`

## Why Use Separate Keys?

**Quota Management:**
- Gemini Live: Continuous streaming (high request volume)
- Computer Use: Occasional spatial tasks (low volume, high cost per action)

**Billing Tracking:**
- Separate keys = separate billing line items
- Easier to track cost of Computer Use vs Live voice

**Rate Limiting:**
- If Live voice hits rate limits, Computer Use still works
- Useful during development/testing

**Team Access:**
- Give developers Computer Use key only
- Production service uses Live key

## Cost Example (8-hour workday)

**Shared key:**
```
Gemini Live:        $0.00/hr (free tier)
Computer Use:       $0.06/hr (~30 actions/hr × $0.002)
Total:              $0.06/hr = $0.48/day
```

**Separate keys:**
```
GEMINI_API_KEY:                      $0.00/hr
GEMINI_COMPUTER_USE_API_KEY:        $0.06/hr
Total:                               $0.06/hr = $0.48/day
```

(Same cost, just tracked separately)

## Security Note

Never commit API keys to git. Always use:
- `.env` file (add `.env` to `.gitignore`)
- Environment variables
- Secret management service (AWS Secrets Manager, Azure Key Vault, etc.)

The `config.yaml` `api_key` fields are for local development only.

## Troubleshooting

**"No API key configured":**
```bash
# Check .env exists and contains key
cat .env | grep GEMINI_API_KEY

# Or set environment variable
export GEMINI_API_KEY=AIzaSy...
```

**"Computer Use API unauthorized":**
- Verify key has access to `generativelanguage.googleapis.com/v1beta/interactions`
- Check key quota hasn't been exceeded
- Confirm API is enabled in Google Cloud Console

**"Rate limit exceeded":**
- If using shared key: Switch to separate keys
- If using separate keys: Increase Computer Use quota
- Reduce `confidence_threshold` in config to use Computer Use less often

## Testing Key Configuration

```powershell
# Test config loads correctly
uv run python -c "from fifi.config import FifiConfig; cfg = FifiConfig.load(); print(f'Live key: {cfg.live.api_key[:20]}...'); print(f'CU key: {cfg.computer_use.api_key[:20]}...')"
```

Expected output:
```
Live key: AIzaSyDqD0example...
CU key: AIzaSyDqD0example...
```

If both keys show the same prefix, you're using a shared key (default behavior).
If they differ, you've successfully configured separate keys.
