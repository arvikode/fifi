"""Redact secrets from logs and text artifacts before they are persisted.

Session logs and JSONL telemetry are the two places where tool arguments,
provider errors, and pasted content can leak an API key or a vault value to
disk.  The helpers here are shared by the logger, the recorder, and the
``fifi redact`` CLI command so one rule set covers every text artifact.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from fifi.core.guardrails import redact_secrets


def redact_text(text: str, secrets: Iterable[str] = ()) -> str:
    """Replace API-key-shaped strings and known secret values in text."""
    return redact_secrets(text, secrets)


def redact_payload(value: Any, secrets: Iterable[str] = ()) -> Any:
    """Recursively redact strings inside JSON-like data (dicts, lists, tuples)."""
    if isinstance(value, str):
        return redact_text(value, secrets)
    if isinstance(value, Mapping):
        return {str(key): redact_payload(item, secrets) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_payload(item, secrets) for item in value]
    return value


def redact_artifact(path: Path | str, secrets: Iterable[str] = ()) -> int:
    """Redact a text artifact in place; returns the number of changed lines."""
    target = Path(path)
    if not target.is_file():
        return 0
    original = target.read_text(encoding="utf-8", errors="replace")
    cleaned = redact_text(original, secrets)
    if cleaned == original:
        return 0
    target.write_text(cleaned, encoding="utf-8")
    changed = 0
    for before, after in zip(
        original.splitlines(), cleaned.splitlines(), strict=False
    ):
        if before != after:
            changed += 1
    return changed
