"""CPU-only Silero VAD gate and wake-phrase matcher for custom agent names like 'Hey Fifi'."""

from __future__ import annotations

import re
import threading
from collections.abc import Sequence

import numpy as np
from numpy.typing import NDArray

# Phonetic variants small English Whisper models sometimes produce for "Fifi".
_FIFI_ALIASES = (
    r"fifi",
    r"fi[\s-]+fi",
    r"feefee",
    r"fee[\s-]+fee",
    r"phifi",
    r"fife",
)
_GREETED_ONLY_ALIASES = (
    r"phoebe",
    r"veevee",
    r"vee[\s-]+vee",
    r"fee",
    r"fi",
)
_GREETING_REQUIRED = r"(?:hey|hi|ok|okay|yo|hello)[\s,.:;!?-]+"
_GREETING_OPTIONAL = rf"(?:{_GREETING_REQUIRED})?"
_FIFI_WAKE_RE = re.compile(
    rf"^[\s,.:;!?\"']*(?:"
    rf"{_GREETING_OPTIONAL}(?:{'|'.join(_FIFI_ALIASES)})"
    rf"|{_GREETING_REQUIRED}(?:{'|'.join(_GREETED_ONLY_ALIASES)})"
    rf")\b[\s,.:;!?\"'-]*(.*)$",
    re.IGNORECASE | re.DOTALL,
)


_FIFI_TAIL_RE = re.compile(
    rf"([\s,.:;!?-]+)(?:(?:hey|ok|okay|thanks|please)[\s,]+)?(?:{'|'.join(_FIFI_ALIASES)})"
    rf"[\s,.:;!?\"']*$",
    re.IGNORECASE,
)

_NON_VOCATIVE_PREV_WORDS: frozenset[str] = frozenset(
    {
        "are",
        "am",
        "is",
        "was",
        "were",
        "be",
        "being",
        "been",
        "you",
        "we",
        "they",
        "he",
        "she",
        "it",
        "i",
        "called",
        "named",
        "about",
        "with",
        "for",
        "to",
        "of",
        "from",
        "like",
        "at",
        "by",
        "as",
        "your",
        "my",
        "our",
        "the",
        "a",
        "an",
        "not",
        "meet",
        "ask",
        "tell",
        "know",
    }
)


def strip_wake_wrappers(
    text: str,
    wake_phrases: Sequence[str] = ("hey fifi", "fifi"),
) -> str:
    """Strip both leading ('Fifi, ...') and trailing ('..., Fifi.') address wrappers."""
    cleaned = text.strip()
    if not cleaned:
        return ""
    matched, remainder = match_wake_phrase(cleaned, wake_phrases)
    if matched:
        cleaned = remainder
    if not cleaned:
        return ""
    lowered_phrases = [p.strip().lower() for p in wake_phrases if p.strip()]
    if any("fifi" in p for p in lowered_phrases):
        while True:
            tail_m = _FIFI_TAIL_RE.search(cleaned)
            if not tail_m:
                break
            sep = tail_m.group(1)
            prefix = cleaned[: tail_m.start()].strip()
            has_pause_punct = any(ch in sep for ch in (",", ".", ":", ";", "!", "?"))
            last_word = (re.findall(r"[a-z]+", prefix.lower()) or [""])[-1]
            if not has_pause_punct and last_word in _NON_VOCATIVE_PREV_WORDS:
                break
            updated = prefix.strip(" \t\r\n,.:;!?-")
            if not updated or updated == cleaned:
                break
            cleaned = updated
    return cleaned


def match_wake_phrase(
    text: str,
    wake_phrases: Sequence[str] = ("hey fifi", "fifi"),
) -> tuple[bool, str]:
    """Check whether `text` opens with a wake phrase and return `(matched, remaining_command)`.

    Repeated wake prefixes (e.g. 'Hey Fifi, Fifi, check the time') are stripped iteratively so
    standalone wake utterances never leak back as command text.
    """
    cleaned = text.strip()
    if not cleaned:
        return False, ""

    lowered_phrases = [p.strip().lower() for p in wake_phrases if p.strip()]
    use_fifi_regex = any("fifi" in p for p in lowered_phrases)
    custom_patterns = [
        re.compile(
            rf"^[\s,.:;!?\"']*{re.escape(phrase)}\b[\s,.:;!?\"'-]*(.*)$",
            re.IGNORECASE | re.DOTALL,
        )
        for phrase in sorted(lowered_phrases, key=len, reverse=True)
    ]

    matched_any = False
    remaining = cleaned
    while remaining:
        matched_step = False
        if use_fifi_regex:
            m = _FIFI_WAKE_RE.match(remaining)
            if m:
                remaining = m.group(1).strip(" \t\r\n,.:;!?-")
                matched_any = True
                matched_step = True
        if not matched_step:
            for pattern in custom_patterns:
                m = pattern.match(remaining)
                if m:
                    remaining = m.group(1).strip(" \t\r\n,.:;!?-")
                    matched_any = True
                    matched_step = True
                    break
        if not matched_step:
            break

    return matched_any, remaining if matched_any else ""


class SileroVADGate:
    """Thread-safe CPU ONNX Silero VAD gate bundled with faster-whisper."""

    def __init__(self, threshold: float = 0.42) -> None:
        self._threshold = threshold
        self._lock = threading.Lock()
        self._model: object | None = None

    def ensure_loaded(self) -> None:
        """Load the bundled ONNX Silero VAD model once on CPU."""
        if self._model is not None:
            return
        with self._lock:
            if self._model is not None:
                return
            from faster_whisper.vad import get_vad_model

            self._model = get_vad_model()

    def is_speech(self, audio: NDArray[np.float32], sample_rate: int = 16000) -> bool:
        """Return True when Silero VAD detects human speech above threshold."""
        if audio.size == 0:
            return False
        if sample_rate != 16000:
            raise ValueError(f"SileroVADGate requires 16000 Hz audio, got {sample_rate}")

        self.ensure_loaded()
        remainder = audio.shape[0] % 512
        if remainder != 0:
            pad_len = 512 - remainder
            padded = np.pad(audio, (0, pad_len), mode="constant")
        else:
            padded = audio

        with self._lock:
            assert self._model is not None
            probs = self._model(padded)  # type: ignore[operator]
        max_prob = float(np.max(probs)) if probs.size > 0 else 0.0
        return max_prob >= self._threshold
