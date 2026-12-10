"""Simple test to verify Phase 1-3 wiring."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))


def test_imports():
    """Test all critical imports."""
    print("Testing imports...")

    from fifi.config import ComputerUseConfig
    from fifi.core.tier_orchestrator import TierOrchestrator
    from fifi.core.tier_router import ExecutionTier, route_intent
    from fifi.providers.computer_use_gemini import ComputerUseResult, GeminiComputerUseProvider

    imported = (
        ComputerUseConfig,
        route_intent,
        ExecutionTier,
        TierOrchestrator,
        GeminiComputerUseProvider,
        ComputerUseResult,
    )
    assert all(item is not None for item in imported)
    print("✅ All imports successful")


def test_routing():
    """Test basic routing."""
    print("\nTesting routing...")
    
    from fifi.core.tier_router import route_intent
    
    decision = route_intent("Draw a circle", None, 0, 0)
    assert decision.tier.value == "computer_use"
    print(f"✅ Routing works: 'Draw a circle' → {decision.tier.value}")


def test_config():
    """Test ComputerUseConfig exists."""
    print("\nTesting config...")
    
    from fifi.config import ComputerUseConfig
    
    config = ComputerUseConfig()
    assert config.enabled
    assert config.model == "gemini-4-hydrogen"
    assert config.max_turns == 50
    print(f"✅ Config works: model={config.model}, max_turns={config.max_turns}")


def test_orchestrator():
    """Test orchestrator with multi_turn flag."""
    print("\nTesting orchestrator...")
    
    from fifi.core.tier_orchestrator import TierOrchestrator
    
    orch = TierOrchestrator(
        screen_engine=None,
        cua_bridge=None,
        mcp_bridge=None,
        astra_harness=None,
        computer_use=None,
    )
    
    # Verify execute method signature accepts multi_turn
    import inspect
    sig = inspect.signature(orch.execute)
    assert "multi_turn" in sig.parameters
    print("✅ Orchestrator accepts multi_turn parameter")


def test_provider():
    """Test provider has multi-turn method."""
    print("\nTesting provider...")
    
    from fifi.providers.computer_use_gemini import GeminiComputerUseProvider
    
    assert hasattr(GeminiComputerUseProvider, "execute_task_multi_turn")
    assert hasattr(GeminiComputerUseProvider, "plan_action")
    print("✅ Provider has single-turn and multi-turn methods")


if __name__ == "__main__":
    print("=" * 60)
    print("SIMPLE INTEGRATION TEST")
    print("=" * 60)
    
    test_imports()
    test_routing()
    test_config()
    test_orchestrator()
    test_provider()
    
    print("\n" + "=" * 60)
    print("✅ ALL TESTS PASSED - READY FOR USER TESTING")
    print("=" * 60)
