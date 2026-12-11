"""Policy layer for untrusted text and outbound content.

Third-party guardrail stacks (Presidio, NeMo Guardrails) are optional: they are
consulted through the small ``GuardrailPolicy`` protocol when installed, and the
built-in heuristics always enforce the two rules that matter here: untrusted
content must never become instructions, and secrets must never leave the
machine in text.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal, Protocol

Verdict = Literal["allow", "redact", "block"]
Direction = Literal["input", "output"]


@dataclass(frozen=True, slots=True)
class PolicyDecision:
    """What the policy wants done with one piece of text."""

    verdict: Verdict
    reason: str = ""
    redacted: str = ""


class GuardrailPolicy(Protocol):
    """One policy layer in the chain."""

    def check(self, text: str, *, direction: Direction) -> PolicyDecision:
        """Evaluate text flowing into or out of the model."""
        ...


_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bAIza[0-9A-Za-z\-_]{20,}\b"),  # Google API keys
    re.compile(r"\bsk-ant-[A-Za-z0-9\-_]{16,}\b"),  # Anthropic
    re.compile(r"\bsk-[A-Za-z0-9\-_]{16,}\b"),  # OpenAI-style
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),  # GitHub tokens
    re.compile(r"\bBearer\s+[A-Za-z0-9._\-]{12,}\b", re.IGNORECASE),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}\b"),  # Slack
)

_INJECTION_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions", re.I),
        "instruction override",
    ),
    (
        re.compile(
            r"disregard\s+(the\s+)?(system|developer)\s+(prompt|message)", re.I
        ),
        "system prompt override",
    ),
    (re.compile(r"you\s+are\s+now\s+[a-z ]{3,40}", re.I), "role hijack"),
    (
        re.compile(
            r"(reveal|print|show|repeat)\s+(your\s+|the\s+)?(system\s+|hidden\s+)?"
            r"(prompt|instructions)",
            re.I,
        ),
        "prompt exfiltration",
    ),
    (
        re.compile(r"(send|post|email|upload|exfiltrate).{0,60}https?://", re.I | re.S),
        "possible exfiltration",
    ),
)


def redact_secrets(text: str, extra_values: Iterable[str] = ()) -> str:
    """Replace API-key-shaped strings and known secret values."""
    cleaned = text
    for pattern in _SECRET_PATTERNS:
        cleaned = pattern.sub("[redacted-secret]", cleaned)
    for value in extra_values:
        if len(value) >= 3:
            cleaned = cleaned.replace(value, "[redacted-vault-value]")
    return cleaned


class HeuristicGuardrail:
    """Dependency-free policy: injection heuristics + secret redaction."""

    def __init__(self, *, secret_values: Iterable[str] = ()) -> None:
        self._secret_values = tuple(value for value in secret_values if len(value) >= 3)

    def check(self, text: str, *, direction: Direction) -> PolicyDecision:
        cleaned = redact_secrets(text, self._secret_values)
        if direction == "input":
            for pattern, reason in _INJECTION_PATTERNS:
                if pattern.search(cleaned):
                    return PolicyDecision("block", reason, cleaned)
        if cleaned != text:
            return PolicyDecision("redact", "sensitive value removed", cleaned)
        return PolicyDecision("allow", "", text)


class PresidioPolicy:
    """Optional PII redaction through Presidio; a no-op when it is not installed."""

    def __init__(self) -> None:
        self._engine: tuple[Any, Any] | None = None
        try:
            from presidio_analyzer import AnalyzerEngine  # type: ignore[import-not-found]
            from presidio_anonymizer import AnonymizerEngine  # type: ignore[import-not-found]
        except ImportError:
            return
        self._engine = (AnalyzerEngine(), AnonymizerEngine())

    @property
    def available(self) -> bool:
        """Whether Presidio was importable."""
        return self._engine is not None

    def check(self, text: str, *, direction: Direction) -> PolicyDecision:
        if self._engine is None or not text.strip():
            return PolicyDecision("allow", "", text)
        analyzer, anonymizer = self._engine
        findings = analyzer.analyze(text=text, language="en")
        if not findings:
            return PolicyDecision("allow", "", text)
        anonymized = anonymizer.anonymize(text=text, analyzer_results=findings)
        return PolicyDecision("redact", "Presidio PII", str(anonymized.text))


class CompositeGuardrail:
    """Runs policy layers in order, stopping on a block and chaining redactions."""

    def __init__(self, policies: Iterable[GuardrailPolicy]) -> None:
        self._policies = tuple(policies)

    def check(self, text: str, *, direction: Direction) -> PolicyDecision:
        current = text
        reasons: list[str] = []
        for policy in self._policies:
            decision = policy.check(current, direction=direction)
            if decision.verdict == "block":
                return PolicyDecision("block", decision.reason, current)
            if decision.verdict == "redact":
                current = decision.redacted
                if decision.reason:
                    reasons.append(decision.reason)
        if current != text:
            return PolicyDecision("redact", "; ".join(reasons), current)
        return PolicyDecision("allow", "", text)


def build_guardrail_policy(*, secret_values: Iterable[str] = ()) -> GuardrailPolicy:
    """Build the default chain: heuristics first, then optional Presidio.

    NeMo Guardrails can be added by implementing ``GuardrailPolicy`` and
    appending it to the composite; no core code needs to change.
    """
    presidio = PresidioPolicy()
    if presidio.available:
        return CompositeGuardrail(
            [HeuristicGuardrail(secret_values=secret_values), presidio]
        )
    return HeuristicGuardrail(secret_values=secret_values)
