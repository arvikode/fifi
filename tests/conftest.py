"""Shared pytest configuration.

`main` ships only the Gemini Live pipeline. Tests that target the optional
local pipeline (Whisper STT, Kokoro TTS, the Ollama responder, the legacy
Playwright browser controller) are skipped when those modules are absent,
but still run on branches that provide them.
"""

from __future__ import annotations

import importlib
import importlib.util

# Test module -> dependencies it needs. A dependency is a module path, or
# "module:attribute" when only a single name from that module is required.
_LEGACY_TESTS: dict[str, tuple[str, ...]] = {
    "test_gemini_live.py": ("fifi.core.responder", "fifi.providers.wake_phrase"),
    "test_gestures.py": ("fifi.config:TTSConfig",),
    "test_improvement.py": ("fifi.core.responder",),
    "test_mcp_bridge.py": ("fifi.core.responder",),
    "test_notes_skills_switching.py": ("fifi.core.responder",),
    "test_tools.py": (
        "fifi.audio.pipeline",
        "fifi.core.responder",
        "fifi.providers.wake_phrase",
        "fifi.tools.browser",
    ),
    "test_web_research.py": ("fifi.core.responder",),
}


def _dependency_available(dependency: str) -> bool:
    module_name, _, attribute = dependency.partition(":")
    try:
        if importlib.util.find_spec(module_name) is None:
            return False
    except ModuleNotFoundError:
        return False
    if not attribute:
        return True
    return hasattr(importlib.import_module(module_name), attribute)


collect_ignore = [
    test_file
    for test_file, dependencies in _LEGACY_TESTS.items()
    if not all(_dependency_available(dep) for dep in dependencies)
]
