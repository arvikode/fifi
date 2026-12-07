"""Two-tier persistent model-independent user memory with critical-change approval."""

from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

CriticalAction = Literal[
    "set_name",
    "set_preference",
    "set_alias",
    "add_rule",
    "add_fact",
    "forget",
]

_CRITICAL_DOMAINS: tuple[str, ...] = (
    "safety",
    "delete",
    "permission",
    "password",
    "credential",
    "token",
    "api_key",
    "folder",
    "directory",
    "workspace",
    "path",
    "browser",
    "editor",
    "email",
    "payment",
    "bank",
    "system",
    "wipe",
    "reset",
)

_NAME_FACT_RE = re.compile(r"^(?:that\s+)?my name is\s+([A-Za-z][A-Za-z\s'-]{0,30})$", re.I)


def default_memory_path() -> Path:
    """Store user personalization profile under LocalAppData on C:\\ by default."""
    local_app_data = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    return local_app_data / "fifi" / "memory.json"


class UserMemory(BaseModel):
    """Structured long-term user profile, hard behavioral rules, and learned context."""

    user_name: str | None = None
    preferred_style: str = "warm, natural, concise, conversational"
    rules: list[str] = Field(default_factory=list)
    setup: dict[str, str] = Field(
        default_factory=lambda: {
            "os": "Windows",
            "storage_policy": "C: drive only (never D: portable HDD)",
            "workspace": str(Path.cwd()),
        }
    )
    preferences: dict[str, str] = Field(default_factory=dict)
    app_aliases: dict[str, str] = Field(default_factory=dict)
    facts: list[str] = Field(default_factory=list)
    recent_topics: list[str] = Field(default_factory=list)


@dataclass(frozen=True, slots=True)
class PendingMemoryProposal:
    """A critical memory update awaiting user approval before persistence."""

    action: CriticalAction
    key: str
    value: str
    old_value: str | None
    prompt_question: str
    created_at: float


@dataclass(frozen=True, slots=True)
class MemoryOutcome:
    """Result of proposing or applying a memory update."""

    applied: bool
    needs_approval: bool
    message: str
    proposal: PendingMemoryProposal | None = None


def _is_critical_domain(text: str) -> bool:
    lowered = text.lower()
    return any(re.search(rf"\b{re.escape(dom)}\b", lowered) for dom in _CRITICAL_DOMAINS)


class UserMemoryStore:
    """Thread-safe two-tier memory: safe auto-updates + approval-gated critical updates."""

    def __init__(
        self,
        path: Path | None = None,
        max_facts: int = 30,
        max_rules: int = 20,
        proposal_ttl_sec: float = 90.0,
    ) -> None:
        self._path = path or default_memory_path()
        self._max_facts = max_facts
        self._max_rules = max_rules
        self._proposal_ttl_sec = proposal_ttl_sec
        self._lock = threading.RLock()
        self._memory = self._load()
        self._pending: PendingMemoryProposal | None = None

    @property
    def path(self) -> Path:
        return self._path

    def _load(self) -> UserMemory:
        if not self._path.exists():
            return UserMemory()
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            return UserMemory.model_validate(raw)
        except Exception:
            return UserMemory()

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".json.tmp")
        tmp.write_text(self._memory.model_dump_json(indent=2), encoding="utf-8")
        tmp.replace(self._path)

    def snapshot(self) -> UserMemory:
        with self._lock:
            return self._memory.model_copy(deep=True)

    def pending_proposal(self, now: float | None = None) -> PendingMemoryProposal | None:
        """Return active pending critical update if not expired."""
        ts = time.monotonic() if now is None else now
        with self._lock:
            if self._pending is None:
                return None
            if (ts - self._pending.created_at) > self._proposal_ttl_sec:
                self._pending = None
                return None
            return self._pending

    def clear_pending(self) -> None:
        with self._lock:
            self._pending = None

    def approve_pending(self) -> str | None:
        """Commit the staged critical memory update after explicit user approval."""
        with self._lock:
            prop = self.pending_proposal()
            if prop is None:
                return None
            self._pending = None
            return self._apply_unconditionally(prop.action, prop.key, prop.value)

    def reject_pending(self) -> str | None:
        """Discard the staged critical memory update when the user declines."""
        with self._lock:
            prop = self.pending_proposal()
            if prop is None:
                return None
            self._pending = None
            return f"Okay, I won't save that change to your {prop.key or 'memory'}."

    def propose_update(
        self,
        action: CriticalAction,
        key: str,
        value: str,
        explicit: bool = False,
    ) -> MemoryOutcome:
        """Apply safe updates automatically; stage critical or conflicting ones for approval."""
        k = key.strip().lower()
        v = value.strip().rstrip(".")
        if action != "forget" and not v:
            return MemoryOutcome(applied=False, needs_approval=False, message="")

        with self._lock:
            old_val = self._find_existing(action, k, v)
            critical_reason = self._check_critical(action, k, v, old_val, explicit=explicit)
            if critical_reason is not None:
                prop = PendingMemoryProposal(
                    action=action,
                    key=k,
                    value=v,
                    old_value=old_val,
                    prompt_question=critical_reason,
                    created_at=time.monotonic(),
                )
                self._pending = prop
                return MemoryOutcome(
                    applied=False,
                    needs_approval=True,
                    message=critical_reason,
                    proposal=prop,
                )

            msg = self._apply_unconditionally(action, k, v)
            return MemoryOutcome(applied=True, needs_approval=False, message=msg)

    def _find_existing(self, action: CriticalAction, key: str, value: str) -> str | None:
        if action == "set_name":
            return self._memory.user_name
        if action == "set_preference":
            if key in {"name", "user_name"}:
                return self._memory.user_name
            if key in {"style", "tone", "preferred_style"}:
                return self._memory.preferred_style
            return self._memory.preferences.get(key)
        if action == "set_alias":
            return self._memory.app_aliases.get(key)
        if action == "forget":
            return value
        return None

    def _check_critical(
        self,
        action: CriticalAction,
        key: str,
        value: str,
        old_val: str | None,
        explicit: bool,
    ) -> str | None:
        if action == "forget":
            if not explicit or _is_critical_domain(value) or value.lower() in {"all", "everything"}:
                return f"Should I remove '{value}' from your saved memory?"
            return None

        if action == "set_name":
            if old_val and old_val.lower() != value.lower():
                return f"I currently have your name as {old_val}. Should I update it to {value}?"
            if not explicit:
                return f"Should I save your name as {value} in memory?"
            return None

        if action in {"set_preference", "set_alias"}:
            if old_val is not None and old_val.lower() != value.lower():
                label = f"alias '{key}'" if action == "set_alias" else f"{key} preference"
                return (
                    f"You currently have {label} set to {old_val}. "
                    f"Should I update it to {value}?"
                )
            if _is_critical_domain(key) or _is_critical_domain(value):
                label = f"alias '{key}'" if action == "set_alias" else f"{key} preference"
                return f"Should I save {value} as your {label}?"
            return None

        if action == "add_rule" and _is_critical_domain(value):
            return f"This sounds like a critical rule: '{value}'. Should I save it permanently?"

        if action == "add_fact" and _is_critical_domain(value) and not explicit:
            return f"Should I save '{value}' to your memory?"

        return None

    def _apply_unconditionally(self, action: CriticalAction, key: str, value: str) -> str:
        if action == "set_name":
            self._memory.user_name = value
            self._save()
            return f"Got it, I'll remember your name is {value}."

        if action == "set_preference":
            if key in {"name", "user_name"}:
                self._memory.user_name = value
                self._save()
                return f"Got it, I'll remember your name is {value}."
            if key in {"style", "tone", "preferred_style"}:
                self._memory.preferred_style = value
                self._save()
                return f"Got it, I'll keep my responses {value}."
            self._memory.preferences[key] = value
            self._save()
            return f"Saved your {key} preference as {value}."

        if action == "set_alias":
            self._memory.app_aliases[key] = value
            self._save()
            return f"Got it, '{key}' maps to {value}."

        if action == "add_rule":
            normalized = re.sub(r"^that\s+", "", value, flags=re.IGNORECASE).strip()
            existing = {r.lower() for r in self._memory.rules}
            if normalized.lower() not in existing:
                self._memory.rules.append(normalized)
                if len(self._memory.rules) > self._max_rules:
                    self._memory.rules = self._memory.rules[-self._max_rules :]
                self._save()
            return f"Understood, I'll follow that rule from now on: {normalized}."

        if action == "add_fact":
            normalized = re.sub(r"^that\s+", "", value, flags=re.IGNORECASE).strip()
            existing = {f.lower() for f in self._memory.facts}
            if normalized.lower() not in existing:
                self._memory.facts.append(normalized)
                if len(self._memory.facts) > self._max_facts:
                    self._memory.facts = self._memory.facts[-self._max_facts :]
                self._save()
            return f"Got it, I'll remember: {normalized}."

        if action == "forget":
            return self.forget(value)

        return "Updated memory."

    def remember_fact(self, fact: str, explicit: bool = True) -> MemoryOutcome:
        """Route a natural-language memory statement into safe auto-save or approval."""
        cleaned = fact.strip().rstrip(".")
        if not cleaned:
            return MemoryOutcome(
                applied=False,
                needs_approval=False,
                message="Tell me what you'd like me to remember.",
            )

        name_match = _NAME_FACT_RE.match(cleaned)
        if name_match:
            return self.propose_update(
                "set_name",
                "name",
                name_match.group(1).strip(),
                explicit=explicit,
            )

        return self.propose_update("add_fact", "fact", cleaned, explicit=explicit)

    def set_preference(self, key: str, value: str, explicit: bool = True) -> MemoryOutcome:
        """Persist or propose a named key-value preference."""
        return self.propose_update("set_preference", key, value, explicit=explicit)

    def set_alias(self, alias: str, target: str, explicit: bool = True) -> MemoryOutcome:
        """Persist or propose a voice alias (e.g. 'my editor' -> 'VS Code')."""
        return self.propose_update("set_alias", alias, target, explicit=explicit)

    def add_rule(self, rule: str, explicit: bool = True) -> MemoryOutcome:
        """Persist or propose a hard behavioral rule learned from user instructions/corrections."""
        return self.propose_update("add_rule", "rule", rule, explicit=explicit)

    def forget(self, query: str) -> str:
        """Remove rules, preferences, aliases, or facts matching `query`."""
        q = query.strip().lower()
        if not q:
            return "Tell me what you'd like me to forget."
        removed = 0
        with self._lock:
            if q in {"all", "everything"}:
                removed += (
                    len(self._memory.rules)
                    + len(self._memory.facts)
                    + len(self._memory.preferences)
                    + len(self._memory.app_aliases)
                    + (1 if self._memory.user_name else 0)
                )
                self._memory.rules.clear()
                self._memory.facts.clear()
                self._memory.preferences.clear()
                self._memory.app_aliases.clear()
                self._memory.user_name = None
                self._save()
                return "Cleared your saved personal memory."

            before_rules = len(self._memory.rules)
            self._memory.rules = [r for r in self._memory.rules if q not in r.lower()]
            removed += before_rules - len(self._memory.rules)

            before_facts = len(self._memory.facts)
            self._memory.facts = [f for f in self._memory.facts if q not in f.lower()]
            removed += before_facts - len(self._memory.facts)

            for k in [k for k, v in self._memory.preferences.items() if q in k or q in v.lower()]:
                del self._memory.preferences[k]
                removed += 1
            for k in [k for k, v in self._memory.app_aliases.items() if q in k or q in v.lower()]:
                del self._memory.app_aliases[k]
                removed += 1
            if self._memory.user_name and q in self._memory.user_name.lower():
                self._memory.user_name = None
                removed += 1
            if removed > 0:
                self._save()
        if removed == 0:
            return f"I didn't have anything saved matching {query}."
        return f"Done, I forgot that ({removed} item{'s' if removed != 1 else ''} removed)."

    def record_topic(self, user_prompt: str) -> None:
        """Keep a compact rolling list of recent user topics across sessions."""
        cleaned = " ".join(user_prompt.strip().split())
        if len(cleaned) < 4:
            return
        snippet = cleaned[:100]
        with self._lock:
            self._memory.recent_topics = [
                t for t in self._memory.recent_topics if t.lower() != snippet.lower()
            ]
            self._memory.recent_topics.append(snippet)
            self._memory.recent_topics = self._memory.recent_topics[-5:]
            self._save()

    def describe_for_user(self) -> str:
        """Produce a short spoken summary of everything remembered about the user."""
        with self._lock:
            mem = self._memory
            parts: list[str] = []
            if mem.user_name:
                parts.append(f"Your name is {mem.user_name}.")
            if mem.rules:
                parts.append(f"Rules I follow for you: {'; '.join(mem.rules[-4:])}.")
            if mem.preferences:
                prefs = ", ".join(f"{k} is {v}" for k, v in list(mem.preferences.items())[:5])
                parts.append(f"Your saved preferences: {prefs}.")
            if mem.app_aliases:
                aliases = ", ".join(
                    f"{k} means {v}" for k, v in list(mem.app_aliases.items())[:4]
                )
                parts.append(f"Shortcuts: {aliases}.")
            if mem.facts:
                parts.append(f"Notes I've learned: {'; '.join(mem.facts[-4:])}.")
            if not parts:
                return (
                    "I don't have personal preferences saved yet, though I know your Windows "
                    "workspace setup. Tell me your name or preferences anytime."
                )
            return " ".join(parts)

    @staticmethod
    def _to_third_person(fact: str) -> str:
        text = re.sub(r"^I\s+", "User ", fact, flags=re.IGNORECASE)
        text = re.sub(r"^my\s+", "User's ", text, flags=re.IGNORECASE)
        return text

    def render_prompt_context(self) -> str:
        """Render a high-priority compact (<250 token) personalization block for any model."""
        with self._lock:
            mem = self._memory
            lines: list[str] = [
                "Address the user directly as 'you'. Follow all hard user rules on the first try.",
                f"Preferred tone: {mem.preferred_style}.",
            ]
            if mem.user_name:
                lines.append(f"User's name: {mem.user_name}.")
            if mem.rules:
                rules_txt = " | ".join(self._to_third_person(r) for r in mem.rules[-8:])
                lines.append(f"HARD USER RULES: {rules_txt}.")
            if mem.preferences:
                prefs = "; ".join(f"{k}={v}" for k, v in mem.preferences.items())
                lines.append(f"Preferences: {prefs}.")
            if mem.app_aliases:
                aliases = "; ".join(f"'{k}'->{v}" for k, v in mem.app_aliases.items())
                lines.append(f"App aliases: {aliases}.")
            if mem.setup:
                setup = "; ".join(f"{k}={v}" for k, v in mem.setup.items())
                lines.append(f"Setup: {setup}.")
            if mem.facts:
                third_person = [self._to_third_person(f) for f in mem.facts[-6:]]
                lines.append("About user: " + " | ".join(third_person) + ".")
            if mem.recent_topics:
                lines.append("Recent context: " + " | ".join(mem.recent_topics[-3:]) + ".")
            return " ".join(lines)
