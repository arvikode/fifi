"""Test 3-tier orchestrator integration (all phases)."""

import sys
from pathlib import Path

# Add src to path
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))


def test_config_loads():
    """Test that config loads with Computer Use settings."""
    from fifi.config import FifiConfig

    config = FifiConfig.load()
    assert hasattr(config, "computer_use")
    assert config.computer_use.enabled is not None
    assert config.computer_use.model in [
        "gemini-4-live",
        "gemini-4-hydrogen",
        "gemini-4-neon",
        "gemini-3.8-flash",
    ]
    print("✅ Config loads correctly")


def test_routing_patterns():
    """Test tier routing for various inputs."""
    from fifi.core.tier_router import route_intent

    test_cases = [
        ("What time is it?", "cli"),
        ("Open Calculator", "desktop"),
        ("Open Paint", "desktop"),
        ("Go to YouTube", "browser"),
        ("Draw a circle", "computer_use"),
        ("Click the red icon", "computer_use"),
        ("Drag file to folder", "computer_use"),
    ]

    for user_input, expected_tier in test_cases:
        decision = route_intent(user_input, None, 0, 0)
        assert decision.tier.value == expected_tier, (
            f"Failed: {user_input} → {decision.tier.value} (expected {expected_tier})"
        )
        print(
            f"✅ {user_input:30} → {decision.tier.value:15} "
            f"(confidence={decision.confidence:.2f})"
        )


def test_orchestrator_initialization():
    """Test that orchestrator initializes without errors."""
    from fifi.core.tier_orchestrator import TierOrchestrator

    # Minimal orchestrator (no providers)
    orchestrator = TierOrchestrator(
        screen_engine=None,
        cua_bridge=None,
        mcp_bridge=None,
        fifi_harness=None,
        computer_use=None,
    )
    assert orchestrator is not None
    print("✅ Orchestrator initializes")


def test_computer_use_provider_imports():
    """Test that Computer Use provider can be imported."""
    from fifi.providers.computer_use_gemini import ComputerUseResult, GeminiComputerUseProvider

    assert GeminiComputerUseProvider is not None
    assert ComputerUseResult is not None
    print("✅ Computer Use provider imports successfully")


def test_multi_turn_method_exists():
    """Test that multi-turn method exists."""
    from fifi.providers.computer_use_gemini import GeminiComputerUseProvider

    assert hasattr(GeminiComputerUseProvider, "execute_task_multi_turn")
    print("✅ Multi-turn method exists")


def test_orchestrator_multi_turn_flag():
    """Test that orchestrator accepts multi_turn flag."""
    from fifi.core.tier_orchestrator import TierOrchestrator

    orchestrator = TierOrchestrator(
        screen_engine=None,
        cua_bridge=None,
        mcp_bridge=None,
        fifi_harness=None,
        computer_use=None,
    )

    # Verify execute accepts multi_turn without invoking providers
    import inspect

    sig = inspect.signature(orchestrator.execute)
    assert "multi_turn" in sig.parameters

    print("✅ Orchestrator accepts multi_turn flag")


if __name__ == "__main__":
    print("=" * 60)
    print("PHASE 1 + 2 + 3: Integration Tests")
    print("=" * 60)
    
    print("\n[1/6] Testing config...")
    test_config_loads()
    
    print("\n[2/6] Testing routing patterns...")
    test_routing_patterns()
    
    print("\n[3/6] Testing orchestrator initialization...")
    test_orchestrator_initialization()
    
    print("\n[4/6] Testing Computer Use provider imports...")
    test_computer_use_provider_imports()
    
    print("\n[5/6] Testing multi-turn method...")
    test_multi_turn_method_exists()
    
    print("\n[6/6] Testing orchestrator multi-turn flag...")
    test_orchestrator_multi_turn_flag()
    
    print("\n" + "=" * 60)
    print("✅ ALL INTEGRATION TESTS PASSED")
    print("=" * 60)
    print("\nNext steps:")
    print("1. Set GEMINI_API_KEY in .env")
    print("2. Run: uv run fifi run")
    print("3. Test drawing: 'Hey Fifi, draw a circle in Paint'")
    print(
        "4. Check logs: Get-Content "
        '"$env:LOCALAPPDATA\\fifi\\logs\\fifi_session.log" '
        "| Select-String 'computer_use'"
    )
