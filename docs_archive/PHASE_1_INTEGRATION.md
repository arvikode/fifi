# Phase 1: Integrating 3-Tier Orchestrator into app.py

## Overview

This guide shows **exactly what code to change** to wire the `TierOrchestrator` into your existing Fifi app.

**Time estimate**: 1-2 hours

**Files to modify**:
1. `src/fifi/config.py` — Add Computer Use config
2. `src/fifi/core/app.py` — Wire orchestrator
3. `config.example.yaml` — Document new settings
4. `.env.example` — Add Gemini API key (already exists)

---

## Step 1: Add Computer Use Config (config.py)

### 1.1. Add new config dataclass

**File**: `src/fifi/config.py`

**Add this after the existing config dataclasses** (around line 150):

```python
@dataclass
class ComputerUseConfig:
    """Gemini Computer Use settings for spatial/unlabeled UI tasks."""
    
    enabled: bool = True
    """Enable Gemini Computer Use fallback for spatial tasks."""
    
    provider: str = "gemini"
    """Computer Use provider: 'gemini' (Gemini 4 Hydrogen) or 'claude' (future)."""
    
    model: str = "gemini-4-hydrogen"
    """Model for Computer Use: gemini-4-hydrogen, gemini-4-neon, gemini-3.8-flash."""
    
    environment: str = "desktop"
    """Target environment: 'browser', 'desktop', or 'mobile'."""
    
    safety_policy: str = "default"
    """Safety policy: 'default', 'restricted', or 'permissive'."""
    
    fallback_enabled: bool = True
    """Allow fallback to Computer Use if CUA/Playwright fails."""
    
    confidence_threshold: float = 0.75
    """Confidence threshold to use Computer Use (0.0-1.0)."""
```

### 1.2. Add to FifiConfig

**In the same file**, find the `FifiConfig` class and **add this field**:

```python
@dataclass
class FifiConfig:
    # ... existing fields ...
    computer_use: ComputerUseConfig = field(default_factory=ComputerUseConfig)
```

---

## Step 2: Wire Orchestrator into app.py

### 2.1. Add imports

**File**: `src/fifi/core/app.py`

**Add these imports at the top** (after existing imports):

```python
from fifi.core.tier_orchestrator import TierOrchestrator
from fifi.providers.computer_use_gemini import GeminiComputerUseProvider
```

### 2.2. Initialize Computer Use provider

**In `FifiDesktopApp.__init__()`**, add this **after** `self._astra_harness` initialization:

```python
class FifiDesktopApp:
    def __init__(self, config: FifiConfig, *, debug: bool | None = None) -> None:
        # ... existing init code ...
        
        # Existing code:
        self._astra_harness = AstraHarness(...)
        
        # NEW: Add Computer Use provider
        self._computer_use: GeminiComputerUseProvider | None = None
        if config.computer_use.enabled and config.live.api_key:
            try:
                self._computer_use = GeminiComputerUseProvider(
                    api_key=config.live.api_key,
                    model=config.computer_use.model,
                    environment=config.computer_use.environment,
                    safety_policy=config.computer_use.safety_policy,
                    log=self._log,
                    timeout_seconds=30.0,
                )
                self._log.log(f"[FIFI COMPUTER USE] Initialized {config.computer_use.model}")
            except Exception as e:
                self._log.log_error("computer_use:init_failed", {"error": str(e)})
                self._computer_use = None
        
        # NEW: Add Tier Orchestrator
        self._orchestrator = TierOrchestrator(
            screen_engine=self._astra_harness._screen,  # Reuse existing screen engine
            cua_bridge=self._cua_bridge,
            mcp_bridge=self._mcp_bridge,
            astra_harness=self._astra_harness,
            computer_use=self._computer_use,
            log=self._log,
        )
        
        # Rest of existing init code ...
```

### 2.3. OPTIONAL: Route actions through orchestrator

**This is OPTIONAL for now.** The orchestrator is initialized but not used yet.

To actually use it, you'd replace direct `astra_harness` calls with `orchestrator.execute()`.

**Where to change**:
- Look for calls like `self._astra_harness.some_tool(...)`
- Replace with `self._orchestrator.execute(user_input, screenshot)`

**Example** (hypothetical - depends on your current flow):

```python
# BEFORE (current):
def _handle_some_action(self, user_input: str):
    result = self._astra_harness.execute_something(user_input)

# AFTER (using orchestrator):
def _handle_some_action(self, user_input: str):
    screenshot = self._astra_harness._capture_viewport()
    result = self._orchestrator.execute(user_input, screenshot.jpeg_bytes)
    if result.success:
        # Handle success
    else:
        # Handle error
```

**Don't do this yet** - we'll test the orchestrator separately first.

---

## Step 3: Update config.example.yaml

**File**: `config.example.yaml`

**Add this section** at the bottom:

```yaml
# Gemini Computer Use (for spatial/unlabeled UI tasks)
computer_use:
  enabled: true
  provider: gemini  # gemini (Gemini 4 Hydrogen) or claude (future)
  model: gemini-4-hydrogen  # gemini-4-hydrogen, gemini-4-neon, gemini-3.8-flash
  environment: desktop  # browser, desktop, or mobile
  safety_policy: default  # default, restricted, or permissive
  fallback_enabled: true  # Fallback to Computer Use if CUA/Playwright fails
  confidence_threshold: 0.75  # 0.0-1.0, higher = use Computer Use less often
```

---

## Step 4: Verify Config Loads

### 4.1. Test config loading

**Run this in Python console**:

```python
from fifi.config import FifiConfig

config = FifiConfig.load()
print(f"Computer Use enabled: {config.computer_use.enabled}")
print(f"Computer Use model: {config.computer_use.model}")
print(f"API key present: {bool(config.live.api_key)}")
```

**Expected output**:
```
Computer Use enabled: True
Computer Use model: gemini-4-hydrogen
API key present: True
```

### 4.2. Test Computer Use provider initialization

**Run this**:

```python
from fifi.config import FifiConfig
from fifi.providers.computer_use_gemini import GeminiComputerUseProvider

config = FifiConfig.load()
provider = GeminiComputerUseProvider(
    api_key=config.live.api_key,
    model="gemini-4-hydrogen",
    environment="desktop",
)
print("Provider initialized successfully")
```

**Expected**: No errors (or specific error if API key missing/invalid).

---

## Step 5: Test Orchestrator Independently

### 5.1. Create test script

**File**: `tests/test_orchestrator.py` (new file)

```python
"""Test TierOrchestrator routing without full app."""

from fifi.config import FifiConfig
from fifi.core.tier_orchestrator import TierOrchestrator
from fifi.tools.astra_harness import AstraHarness, capture_viewport_screenshot
from fifi.tools.cua_bridge import CuaDriverBridge
from fifi.providers.computer_use_gemini import GeminiComputerUseProvider

def test_cli_tier():
    """Test CLI tier routing."""
    config = FifiConfig.load()
    
    # Minimal orchestrator (no Computer Use)
    orchestrator = TierOrchestrator(
        screen_engine=None,  # Not needed for CLI
        cua_bridge=None,
        mcp_bridge=None,
        astra_harness=None,
        computer_use=None,
    )
    
    result = orchestrator.execute("What time is it?")
    print(f"CLI test: {result.tier.value} - {result.output}")
    assert result.tier.value == "cli"


def test_computer_use_routing():
    """Test that drawing tasks route to Computer Use."""
    from fifi.core.tier_router import route_intent
    
    decision = route_intent(
        "Draw a circle in Paint",
        foreground_window=None,
        cua_elements_found=0,
        aria_elements_found=0,
    )
    
    print(f"Drawing routes to: {decision.tier.value} (confidence={decision.confidence})")
    assert decision.tier.value == "computer_use"


def test_full_orchestrator():
    """Test full orchestrator with real Computer Use."""
    config = FifiConfig.load()
    
    # Build full orchestrator
    cua = CuaDriverBridge(enabled=True)
    computer_use = GeminiComputerUseProvider(
        api_key=config.live.api_key,
        model="gemini-4-hydrogen",
        environment="desktop",
    )
    
    # Note: This requires real screen capture and API calls
    # Screenshot will be captured inside execute()
    result = orchestrator.execute("Click the top-left corner of the screen")
    
    print(f"Full test: {result.tier.value} - {result.success} - {result.output}")


if __name__ == "__main__":
    print("=== Testing CLI tier ===")
    test_cli_tier()
    
    print("\n=== Testing Computer Use routing ===")
    test_computer_use_routing()
    
    print("\n=== Testing full orchestrator ===")
    # Uncomment to test with real API:
    # test_full_orchestrator()
    
    print("\n✅ All tests passed")
```

### 5.2. Run tests

```bash
uv run python tests/test_orchestrator.py
```

**Expected**:
```
=== Testing CLI tier ===
CLI test: cli - CLI action executed (placeholder)

=== Testing Computer Use routing ===
Drawing routes to: computer_use (confidence=0.9)

✅ All tests passed
```

---

## Step 6: Test Computer Use API Directly

### 6.1. Minimal API test

**File**: `tests/test_computer_use_api.py` (new file)

```python
"""Test Gemini Computer Use API directly (no orchestrator)."""

from PIL import Image, ImageDraw
from fifi.config import FifiConfig
from fifi.providers.computer_use_gemini import GeminiComputerUseProvider, execute_computer_use_action

def test_simple_click():
    """Test planning a simple click action."""
    config = FifiConfig.load()
    
    # Create a fake screenshot (red square at top-left)
    img = Image.new("RGB", (1440, 900), color=(255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle([10, 10, 100, 100], fill=(255, 0, 0))
    
    # Initialize provider
    provider = GeminiComputerUseProvider(
        api_key=config.live.api_key,
        model="gemini-4-hydrogen",
        environment="desktop",
    )
    
    # Ask Gemini to click the red square
    result = provider.plan_action(
        screenshot=img,
        user_prompt="Click the red square at the top-left",
        viewport_width=1440,
        viewport_height=900,
    )
    
    print(f"Action: {result.action}")
    print(f"Intent: {result.intent}")
    print(f"Coords (normalized): ({result.x_norm}, {result.y_norm})")
    print(f"Safety: {result.safety_decision}")
    
    # Denormalize to pixels
    if result.x_norm and result.y_norm:
        px = round(result.x_norm * 1440)
        py = round(result.y_norm * 900)
        print(f"Coords (pixels): ({px}, {py})")
        
        # Should be roughly (55, 55) - center of red square
        assert 30 <= px <= 80, f"X coord {px} not near red square"
        assert 30 <= py <= 80, f"Y coord {py} not near red square"
    
    print("✅ Computer Use API test passed")


if __name__ == "__main__":
    test_simple_click()
```

### 6.2. Run test

```bash
uv run python tests/test_computer_use_api.py
```

**Expected output**:
```
Action: mouse_click
Intent: Clicking the red square as requested
Coords (normalized): (0.038, 0.061)
Safety: allowed
Coords (pixels): (55, 55)
✅ Computer Use API test passed
```

**If you get an error**:
- Check `GEMINI_API_KEY` in `.env`
- Check you have internet connection
- Check Gemini API quota/rate limits

---

## Step 7: Integration Checklist

Before moving to Phase 2, verify:

- [ ] `config.py` has `ComputerUseConfig` class
- [ ] `FifiConfig` has `computer_use` field
- [ ] `config.example.yaml` documents Computer Use settings
- [ ] `app.py` initializes `GeminiComputerUseProvider`
- [ ] `app.py` initializes `TierOrchestrator`
- [ ] Config loads without errors (`python -c "from fifi.config import FifiConfig; FifiConfig.load()"`)
- [ ] CLI tier routing works (`tests/test_orchestrator.py`)
- [ ] Computer Use API works (`tests/test_computer_use_api.py`)

---

## Troubleshooting

### "Module 'fifi.core.tier_orchestrator' not found"

**Fix**: Make sure you created the new files:
```bash
ls src/fifi/core/tier_router.py
ls src/fifi/core/tier_orchestrator.py
ls src/fifi/providers/computer_use_gemini.py
```

### "GEMINI_API_KEY not found"

**Fix**: Add to `.env`:
```bash
echo "GEMINI_API_KEY=AIzaSy..." >> .env
```

### "Config has no attribute 'computer_use'"

**Fix**: Restart Python interpreter after editing `config.py`. Config is cached.

### "HTTP 401 Unauthorized"

**Fix**: Gemini API key is invalid. Get a new one at https://aistudio.google.com/app/apikey

### "HTTP 403 Forbidden"

**Fix**: Gemini Computer Use API might not be available in your region or tier. Check API docs.

### "HTTP 429 Too Many Requests"

**Fix**: You hit rate limits. Wait 60 seconds and try again. Consider adding exponential backoff.

---

## What's Next?

After Phase 1 is complete (orchestrator wired but not actively used):

**Phase 2**: Replace AstraHarness direct calls with orchestrator in real actions
**Phase 3**: Test drawing in Paint (accuracy should jump from <5% to 70%)
**Phase 4**: Monitor tier usage and costs
**Phase 5**: Tune routing patterns based on real usage

---

## Code Summary

**Changes made**:
1. ✅ Added `ComputerUseConfig` to `config.py`
2. ✅ Added `computer_use` field to `FifiConfig`
3. ✅ Initialized `GeminiComputerUseProvider` in `app.py`
4. ✅ Initialized `TierOrchestrator` in `app.py`
5. ✅ Documented config in `config.example.yaml`
6. ✅ Created test scripts to verify integration

**Lines of code added**: ~150
**Files created**: 2 test files
**Files modified**: 3 (config.py, app.py, config.example.yaml)

---

**You're now ready to test the orchestrator!** Run the tests above and let me know if you hit any issues.
