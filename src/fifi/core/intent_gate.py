"""Shared fail-closed intent-confidence checks for model-planned actions."""

from __future__ import annotations


def clarification_for_intent(
    *,
    confidence: object,
    understood_intent: str,
    goal: str,
    threshold: float,
    question: str = "",
) -> str | None:
    """Return a clarification question unless confidence and intent restatement pass."""
    if (
        isinstance(confidence, int)
        and not isinstance(confidence, bool)
        and 0 <= confidence <= 100
        and confidence / 100 >= threshold
        and understood_intent.strip()
    ):
        return None
    if question.strip():
        return question.strip()
    cleaned_goal = " ".join(goal.split())
    return (
        f"I'm not confident I understood {cleaned_goal!r}. "
        "What would you like me to do?"
    )
