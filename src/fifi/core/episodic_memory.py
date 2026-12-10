"""Tier-2 episodic memory: compact, searchable records of past tasks.

Preferences and hard rules live in ``UserMemoryStore`` (tier 1).  This store is
the second tier: what happened, in which app, with what outcome, so the agent can
answer "last time I opened Paint ..." without replaying a whole transcript.  It
uses only the standard library (SQLite + in-process scoring), keeps no
credentials, and prunes itself to a bounded size.
"""

from __future__ import annotations

import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_TOKEN_RE = re.compile(r"[a-z0-9]{2,}")
_SECRET_RE = re.compile(
    r"\b(password|passwd|passcode|secret|api[ _-]?key|token|credential)\b\s*[:=]?\s*\S*",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class EpisodicEntry:
    """One remembered episode."""

    id: int
    ts: float
    intent: str
    app: str
    url: str
    actions: str
    outcome: str
    success: bool
    note: str

    def compact_line(self, max_chars: int = 180) -> str:
        """Render a single prompt-friendly line."""
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(self.ts))
        status = "ok" if self.success else "failed"
        text = (
            f"- {when} [{status}] {self.intent[:80]}"
            f"{f' | app={self.app}' if self.app else ''}"
            f"{f' | actions={self.actions[:60]}' if self.actions else ''}"
            f"{f' | outcome={self.outcome[:60]}' if self.outcome else ''}"
        )
        return text[:max_chars]


class EpisodicMemoryStore:
    """SQLite-backed bounded episode log with keyword search."""

    def __init__(self, path: Path | str, *, max_entries: int = 500) -> None:
        self._path = Path(path)
        self._max_entries = max_entries
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None

    # -- lifecycle -------------------------------------------------------
    def _connection(self) -> sqlite3.Connection:
        if self._conn is None:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self._path), check_same_thread=False)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS episodes ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                "ts REAL NOT NULL,"
                "intent TEXT NOT NULL,"
                "app TEXT NOT NULL DEFAULT '',"
                "url TEXT NOT NULL DEFAULT '',"
                "actions TEXT NOT NULL DEFAULT '',"
                "outcome TEXT NOT NULL DEFAULT '',"
                "success INTEGER NOT NULL DEFAULT 1,"
                "note TEXT NOT NULL DEFAULT ''"
                ")"
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_episodes_ts ON episodes(ts)")
            conn.commit()
            self._conn = conn
        return self._conn

    def close(self) -> None:
        """Close the underlying connection."""
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    # -- writes ----------------------------------------------------------
    def remember(
        self,
        intent: str,
        *,
        app: str = "",
        url: str = "",
        actions: str = "",
        outcome: str = "",
        success: bool = True,
        note: str = "",
    ) -> int:
        """Persist one episode and return its row id."""
        intent = self._sanitize(intent)
        actions = self._sanitize(actions)
        outcome = self._sanitize(outcome)
        note = self._sanitize(note)
        with self._lock:
            conn = self._connection()
            cur = conn.execute(
                "INSERT INTO episodes(ts,intent,app,url,actions,outcome,success,note)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (
                    time.time(),
                    intent,
                    app,
                    url,
                    actions,
                    outcome,
                    1 if success else 0,
                    note,
                ),
            )
            conn.commit()
            row_id = int(cur.lastrowid or 0)
        self.prune()
        return row_id

    def forget(self, entry_id: int) -> bool:
        """Delete one episode by id."""
        with self._lock:
            conn = self._connection()
            cur = conn.execute("DELETE FROM episodes WHERE id=?", (entry_id,))
            conn.commit()
            return cur.rowcount > 0

    def prune(self, max_entries: int | None = None) -> int:
        """Keep only the newest ``max_entries`` rows; return deleted count."""
        limit = self._max_entries if max_entries is None else max_entries
        with self._lock:
            conn = self._connection()
            cur = conn.execute(
                "DELETE FROM episodes WHERE id NOT IN "
                "(SELECT id FROM episodes ORDER BY id DESC LIMIT ?)",
                (limit,),
            )
            conn.commit()
            return max(0, cur.rowcount)

    # -- reads -----------------------------------------------------------
    def recent(self, limit: int = 5) -> list[EpisodicEntry]:
        """Return the newest episodes."""
        with self._lock:
            conn = self._connection()
            rows = conn.execute(
                "SELECT id,ts,intent,app,url,actions,outcome,success,note"
                " FROM episodes ORDER BY id DESC LIMIT ?",
                (max(1, limit),),
            ).fetchall()
        return [self._row(r) for r in rows]

    def search(self, query: str, limit: int = 5) -> list[EpisodicEntry]:
        """Rank recent episodes by keyword overlap with ``query``."""
        words = set(_TOKEN_RE.findall(query.lower()))
        if not words:
            return self.recent(limit)
        pool = self.recent(limit=200)
        scored: list[tuple[int, EpisodicEntry]] = []
        for entry in pool:
            haystack = " ".join(
                (entry.intent, entry.app, entry.url, entry.actions, entry.outcome, entry.note)
            ).lower()
            score = sum(1 for word in words if word in haystack)
            if score:
                scored.append((score, entry))
        scored.sort(key=lambda item: (item[0], item[1].ts), reverse=True)
        return [entry for _score, entry in scored[: max(1, limit)]]

    def render_prompt_context(
        self, query: str = "", *, limit: int = 4, max_chars: int = 700
    ) -> str:
        """Render relevant episodes for prompt injection (empty when none match)."""
        entries = self.search(query, limit=limit) if query.strip() else self.recent(limit)
        if not entries:
            return ""
        lines = ["RELEVANT PAST EPISODES:"]
        for entry in entries:
            line = entry.compact_line()
            if sum(len(x) + 1 for x in lines) + len(line) > max_chars:
                break
            lines.append(line)
        return "\n".join(lines) if len(lines) > 1 else ""

    # -- internals -------------------------------------------------------
    @staticmethod
    def _row(row: tuple[Any, ...]) -> EpisodicEntry:
        return EpisodicEntry(
            id=int(row[0]),
            ts=float(row[1]),
            intent=str(row[2]),
            app=str(row[3]),
            url=str(row[4]),
            actions=str(row[5]),
            outcome=str(row[6]),
            success=bool(row[7]),
            note=str(row[8]),
        )

    @staticmethod
    def _sanitize(text: str) -> str:
        """Strip anything that looks like a credential before persisting."""
        return _SECRET_RE.sub(r"\1=[redacted]", text or "").strip()
