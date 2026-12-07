"""Persistent self-correction & supervised RSI feedback store under LocalAppData on C:\\."""

from __future__ import annotations

import contextlib
import json
import os
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field


def default_improvement_path() -> Path:
    """Store self-improvement queue on C:\\ under %LOCALAPPDATA%\\fifi."""
    local_app_data = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    return local_app_data / "fifi" / "improvement_queue.jsonl"


class ImprovementEntry(BaseModel):
    """Structured diagnostic note logged by Fifi for self-correction or Antigravity RSI."""

    id: str = Field(
        default_factory=lambda: f"rsi_{datetime.now():%Y%m%d_%H%M%S}_{uuid.uuid4().hex[:4]}"
    )
    ts: str = Field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    kind: Literal["failure", "user_correction", "capability_gap", "learned_rule"] = "failure"
    status: Literal["open", "resolved"] = "open"
    prompt: str
    reply: str = ""
    outcomes: list[str] = Field(default_factory=list)
    screen_context: str = ""
    diagnosis: str = ""
    suggested_fix: str = ""
    target_layer: Literal["rule", "skill", "code"] = "code"
    resolution_note: str = ""


class ImprovementStore:
    """Thread-safe JSONL store bridging live Fifi failures to rules/skills and code fixes."""

    def __init__(self, path: Path | None = None, *, max_entries: int = 200) -> None:
        self._path = path or default_improvement_path()
        self._max_entries = max(20, max_entries)
        self._lock = threading.RLock()

    @property
    def path(self) -> Path:
        return self._path

    def _read_all_unlocked(self) -> list[ImprovementEntry]:
        if not self._path.exists():
            return []
        entries: list[ImprovementEntry] = []
        for raw in self._path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line:
                continue
            with contextlib.suppress(Exception):
                entries.append(ImprovementEntry.model_validate_json(line))
        return entries

    def _write_all_unlocked(self, entries: list[ImprovementEntry]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        trimmed = entries[-self._max_entries :]
        payload = "\n".join(item.model_dump_json() for item in trimmed)
        self._path.write_text((payload + "\n") if payload else "", encoding="utf-8")

    def record(self, entry: ImprovementEntry) -> ImprovementEntry:
        """Append a diagnostic entry, deduplicating identical recent open items."""
        with self._lock:
            entries = self._read_all_unlocked()
            norm_prompt = " ".join(entry.prompt.lower().split())
            for existing in entries[-5:]:
                if (
                    existing.status == "open"
                    and existing.kind == entry.kind
                    and " ".join(existing.prompt.lower().split()) == norm_prompt
                ):
                    if entry.diagnosis and entry.diagnosis not in existing.diagnosis:
                        existing.diagnosis = (existing.diagnosis + " | " + entry.diagnosis).strip(
                            " |"
                        )
                    if entry.suggested_fix:
                        existing.suggested_fix = entry.suggested_fix
                    self._write_all_unlocked(entries)
                    return existing
            entries.append(entry)
            self._write_all_unlocked(entries)
            return entry

    def list_entries(
        self,
        *,
        status: Literal["open", "resolved", "all"] = "open",
        limit: int = 30,
    ) -> list[ImprovementEntry]:
        """List queued self-improvement entries newest-first."""
        with self._lock:
            items = self._read_all_unlocked()
        if status != "all":
            items = [item for item in items if item.status == status]
        return list(reversed(items))[: max(1, limit)]

    def resolve(self, entry_id: str, note: str = "") -> bool:
        """Mark an open improvement item resolved after rule, skill, or code fix."""
        target = entry_id.strip()
        if not target:
            return False
        with self._lock:
            entries = self._read_all_unlocked()
            changed = False
            for item in entries:
                if item.id == target or item.id.endswith(target):
                    item.status = "resolved"
                    if note.strip():
                        item.resolution_note = note.strip()
                    changed = True
            if changed:
                self._write_all_unlocked(entries)
            return changed

    def summarize_open_for_speech(self, limit: int = 3) -> str:
        """Return a concise spoken overview of open items queued for improvement."""
        open_items = self.list_entries(status="open", limit=limit)
        if not open_items:
            return "My self-improvement queue is clear right now with no unresolved issues."
        parts = [f"I have {len(open_items)} open improvement note(s)."]
        for idx, item in enumerate(open_items, start=1):
            desc = item.diagnosis or item.suggested_fix or item.prompt
            parts.append(f"Item {idx}: {desc[:90]}.")
        return " ".join(parts)

    def dump_pretty(self, *, status: Literal["open", "resolved", "all"] = "open") -> str:
        """Render JSONL items cleanly for CLI / Antigravity inspection."""
        return json.dumps(
            [item.model_dump() for item in self.list_entries(status=status, limit=50)],
            indent=2,
        )
