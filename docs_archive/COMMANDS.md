# Quick Command Reference

## Testing Commands

### Verify Config Loads
```powershell
uv run python -c "from fifi.config import FifiConfig; c = FifiConfig.load(); print(f'Computer Use: {c.computer_use.enabled}')"
```

### Test Routing
```powershell
uv run python -c "from fifi.core.tier_router import route_intent; d = route_intent('Draw a circle', None, 0, 0); print(f'Routes to: {d.tier.value}')"
```

### Test Computer Use API
```powershell
uv run python tests/test_computer_use_api.py
```

### Test Full Orchestrator
```powershell
uv run python tests/test_orchestrator.py
```

---

## Development Commands

### Run Fifi (normal)
```powershell
uv run fifi run
```

### Run Fifi (debug mode with screenshots)
```powershell
uv run fifi run --debug
```

### List audio devices
```powershell
uv run fifi devices
```

### Check health
```powershell
uv run fifi doctor
```

### View logs
```powershell
uv run fifi monitor
```

### View improvement queue
```powershell
uv run fifi feedback
```

---

## Code Generation Commands

### Create new test
```powershell
# Copy template
cp tests/test_orchestrator.py tests/test_my_feature.py
```

### Format code
```powershell
uv run ruff check --fix src/fifi
```

### Type check
```powershell
uv run mypy src/fifi
```

### Run all tests
```powershell
uv run pytest
```

---

## Git Commands (If Branching)

### Create feature branch
```powershell
git checkout -b feat/3-tier-hybrid
```

### Commit changes
```powershell
git add src/fifi/core/tier_router.py
git add src/fifi/core/tier_orchestrator.py
git add src/fifi/providers/computer_use_gemini.py
git add src/fifi/config.py
git add src/fifi/core/app.py
git add config.example.yaml
git add docs/

git commit -m "feat: Add 3-tier hybrid architecture with Gemini Computer Use

- Add tier router for CLI/Desktop/Browser/Computer Use routing
- Add Gemini 4 Hydrogen Computer Use provider
- Add tier orchestrator with fallback chain
- Update config to support Computer Use settings
- Add comprehensive documentation"
```

### Merge to main
```powershell
git checkout main
git merge feat/3-tier-hybrid
```

---

## Debugging Commands

### Check Gemini API key
```powershell
# Should print key (or error if missing)
uv run python -c "from fifi.config import FifiConfig; c = FifiConfig.load(); print(c.live.api_key[:20] + '...')"
```

### Check CUA bridge
```powershell
uv run python -c "from fifi.tools.cua_bridge import CuaDriverBridge; c = CuaDriverBridge(); print(f'CUA available: {c.available}')"
```

### Check Computer Use provider
```powershell
uv run python -c "from fifi.providers.computer_use_gemini import GeminiComputerUseProvider; from fifi.config import FifiConfig; c = FifiConfig.load(); p = GeminiComputerUseProvider(api_key=c.live.api_key, model='gemini-4-hydrogen', environment='desktop'); print('Provider initialized')"
```

### View tier stats (after running)
```powershell
# Add this to app.py shutdown:
# print(f"Tier stats: {self._orchestrator._stats}")
```

---

## Monitoring Commands

### Watch logs in real-time
```powershell
Get-Content logs/fifi_session.log -Wait -Tail 20
```

### Count tier usage
```powershell
# After a session, check logs:
Select-String -Path logs/fifi_session.log -Pattern "tier_orchestrator:route" | Measure-Object
```

### Check Computer Use API calls
```powershell
Select-String -Path logs/fifi_session.log -Pattern "computer_use:planned_action" | Measure-Object
```

### Calculate costs (rough)
```powershell
# Count Computer Use actions
$cu_actions = (Select-String -Path logs/fifi_session.log -Pattern "computer_use:planned_action").Count
$cost = $cu_actions * 0.002
Write-Host "Computer Use cost: `$$cost"
```

---

## Configuration Commands

### Create config from example
```powershell
Copy-Item config.example.yaml config.yaml
```

### Edit config
```powershell
notepad config.yaml
```

### Validate config
```powershell
uv run python -c "from fifi.config import FifiConfig; FifiConfig.load(); print('Config valid')"
```

### Reset to defaults
```powershell
Remove-Item config.yaml
# Will use defaults from config.py
```

---

## Performance Testing Commands

### Measure routing speed
```powershell
uv run python -c "import time; from fifi.core.tier_router import route_intent; start = time.perf_counter(); route_intent('Draw a circle', None, 0, 0); print(f'Routing took: {(time.perf_counter() - start) * 1000:.2f}ms')"
```

### Measure Computer Use API latency
```powershell
# Run test_computer_use_api.py with timing:
uv run python -c "import time; from tests.test_computer_use_api import test_simple_click; start = time.time(); test_simple_click(); print(f'Total: {time.time() - start:.2f}s')"
```

---

## Cleanup Commands

### Clear logs
```powershell
Remove-Item -Recurse -Force logs/
```

### Clear recordings
```powershell
Remove-Item -Recurse -Force logs/recordings/
```

### Clear cache
```powershell
Remove-Item -Recurse -Force __pycache__/
Remove-Item -Recurse -Force src/fifi/**/__pycache__/
```

---

## Documentation Commands

### View docs in terminal
```powershell
Get-Content docs/PHASE_1_INTEGRATION.md | more
```

### Open docs in browser (if converted to HTML)
```powershell
Start-Process docs/ARCHITECTURE_3_TIER.html
```

### Generate TOC (if using markdown tool)
```powershell
# Install markdown-toc: npm install -g markdown-toc
markdown-toc -i docs/ARCHITECTURE_3_TIER.md
```

---

## Quick Snippets

### Test routing decision
```python
from fifi.core.tier_router import route_intent

# Test various inputs
inputs = [
    "What time is it?",
    "Open Calculator",
    "Go to YouTube",
    "Draw a dog",
    "Click the red icon",
]

for inp in inputs:
    decision = route_intent(inp, None, 0, 0)
    print(f"{inp:30} -> {decision.tier.value:15} (confidence={decision.confidence:.2f})")
```

### Test Computer Use roundtrip
```python
from PIL import Image, ImageDraw
from fifi.config import FifiConfig
from fifi.providers.computer_use_gemini import GeminiComputerUseProvider

config = FifiConfig.load()

# Create test image
img = Image.new("RGB", (1440, 900), "white")
draw = ImageDraw.Draw(img)
draw.rectangle([10, 10, 100, 100], fill="red")

# Test API
provider = GeminiComputerUseProvider(
    api_key=config.live.api_key,
    model="gemini-4-hydrogen",
    environment="desktop",
)

result = provider.plan_action(img, "Click the red square", 1440, 900)
print(f"Action: {result.action}")
print(f"Intent: {result.intent}")
print(f"Coords: ({result.x_norm}, {result.y_norm})")
```

---

## Common Workflows

### Full Integration Test
```powershell
# 1. Verify config
uv run python -c "from fifi.config import FifiConfig; FifiConfig.load(); print('✓ Config OK')"

# 2. Test routing
uv run python tests/test_orchestrator.py

# 3. Test Computer Use API
uv run python tests/test_computer_use_api.py

# 4. Run Fifi in debug mode
uv run fifi run --debug

# 5. Try drawing in Paint
#    Say: "Hey Fifi, draw a circle in Paint"

# 6. Check logs
Get-Content logs/fifi_session.log | Select-String "computer_use"
```

### Measure Accuracy Improvement
```powershell
# Before (baseline):
# Try "Draw a dog" 10 times, count successes
# Expected: 0-1 successes (5-10%)

# After (with Computer Use):
# Try "Draw a dog" 10 times, count successes
# Expected: 6-7 successes (60-70%)
```

### Track Costs Over Time
```powershell
# Daily:
$cu_count = (Select-String -Path logs/fifi_session.log -Pattern "computer_use:planned_action").Count
$cost = $cu_count * 0.002
Add-Content costs.csv "$((Get-Date).ToString('yyyy-MM-dd')),$cu_count,$cost"

# Weekly report:
Import-Csv costs.csv | Measure-Object -Property cost -Sum
```

---

## Emergency Commands

### Disable Computer Use immediately
```powershell
# Edit config.yaml:
# computer_use:
#   enabled: false
```

### Force fallback to CUA/Playwright
```powershell
# Edit config.yaml:
# computer_use:
#   enabled: false
#   fallback_enabled: false
```

### Rollback integration
```powershell
git checkout main~1 -- src/fifi/core/app.py
git checkout main~1 -- src/fifi/config.py
# Remove new files:
Remove-Item src/fifi/core/tier_router.py
Remove-Item src/fifi/core/tier_orchestrator.py
Remove-Item src/fifi/providers/computer_use_gemini.py
```

---

## Documentation Index

| Command | File |
|---------|------|
| **Start here** | `docs/SUMMARY.md` |
| **Phase 1 steps** | `docs/PHASE_1_INTEGRATION.md` |
| **Architecture** | `docs/ARCHITECTURE_3_TIER.md` |
| **Visual diagram** | `docs/ARCHITECTURE_DIAGRAM.md` |
| **Multi-turn FAQ** | `docs/MULTI_TURN_EXPLAINED.md` |
| **This reference** | `docs/COMMANDS.md` |
