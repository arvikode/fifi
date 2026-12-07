"""Persistent structured note-taking & ideation manager synced to Windows Notepad."""

from __future__ import annotations

import contextlib
import json
import os
import re
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, Field

from fifi.providers.base import ChatMessage, LLMProvider

_REVISIT_INDEX_RE = re.compile(
    r"\b(?:point|pointer|item|bullet|section|number|#)\s*"
    r"(1st|2nd|3rd|4th|5th|6th|7th|8th|first|second|third|fourth|fifth|sixth|seventh|eighth|\d+)\b|"
    r"\b(first|second|third|fourth|fifth)\s+(?:point|pointer|item|bullet|one)\b",
    re.IGNORECASE,
)

_ORDINAL_MAP: dict[str, int] = {
    "1st": 1,
    "first": 1,
    "2nd": 2,
    "second": 2,
    "3rd": 3,
    "third": 3,
    "4th": 4,
    "fourth": 4,
    "5th": 5,
    "fifth": 5,
    "6th": 6,
    "sixth": 6,
    "7th": 7,
    "seventh": 7,
    "8th": 8,
    "eighth": 8,
}

_FILLER_LEAD_RE = re.compile(
    r"^(?:(?:okay|ok|alright|so|well|now|also|then|basically|actually|like|uh+|um+|"
    r"hey fifi|fifi|please|can you|could you|i want to|let's|we should|we need to|"
    r"add (?:a )?(?:note|point|item)(?: that)?|take (?:a )?note(?: that)?|"
    r"note(?: that)?|write down(?: that)?|put down(?: that)?|"
    r"go back to (?:the )?(?:old |previous )?(?:point|pointer|item)?|"
    r"revisit (?:the )?)[\s,:-]+)+",
    re.IGNORECASE,
)


def default_notes_dir() -> Path:
    """Keep active ideation notes and backups on C:\\ LocalAppData."""
    local_app_data = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    return local_app_data / "fifi" / "notes"


class NotePoint(BaseModel):
    """Single top-level pointer with optional supporting sub-bullets."""

    heading: str
    details: list[str] = Field(default_factory=list)


class NoteDocument(BaseModel):
    """Persistent structured note document synchronized with Windows Notepad."""

    title: str = "Ideation Notes"
    points: list[NotePoint] = Field(default_factory=list)
    active_mode: bool = False
    update_count: int = 0
    last_reorganized_at_count: int = 0
    last_synced_text: str = ""
    updated_at: str = ""


@dataclass(frozen=True, slots=True)
class NoteSyncResult:
    """Result of updating, resuming, or reorganizing the structured note."""

    rendered_text: str
    reply: str
    new_tab: bool = False
    changed: bool = True


def _extract_json_object(raw: str) -> dict[str, object] | None:
    text = raw.strip()
    if not text:
        return None
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL | re.IGNORECASE)
    if fenced:
        text = fenced.group(1).strip()
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            text = text[start : end + 1]
    try:
        parsed = json.loads(text)
    except Exception:
        return None
    return parsed if isinstance(parsed, dict) else None


def _clean_line(raw: str, *, max_len: int = 160) -> str:
    cleaned = " ".join(raw.replace("\r", " ").replace("\n", " ").split()).strip(" -*•.")
    return cleaned[:max_len].strip()


def _make_concise_heading(summary: str) -> str:
    words = [w for w in re.findall(r"[A-Za-z0-9':/+_-]+", summary) if w]
    stop = {"the", "a", "an", "to", "that", "we", "should", "need", "about", "with", "for"}
    meaningful = [w for w in words if w.lower() not in stop]
    chosen = (meaningful or words)[:5]
    if not chosen:
        return "Key Point"
    return " ".join(chosen).title()


class NoteManager:
    """Maintains structured ideation notes, pointer updates, and Notepad synchronization."""

    def __init__(self, notes_dir: Path | None = None) -> None:
        self._dir = notes_dir or default_notes_dir()
        self._json_path = self._dir / "active_note.json"
        self._txt_path = self._dir / "active_note.txt"
        self._lock = threading.RLock()
        self._doc = self._load()

    @property
    def active_mode(self) -> bool:
        with self._lock:
            return self._doc.active_mode

    def has_active_note(self) -> bool:
        with self._lock:
            return bool(self._doc.points) or self._doc.title != "Ideation Notes"

    def set_active_mode(self, active: bool) -> None:
        with self._lock:
            if self._doc.active_mode != active:
                self._doc.active_mode = active
                self._save()

    def snapshot(self) -> NoteDocument:
        with self._lock:
            return self._doc.model_copy(deep=True)

    def _load(self) -> NoteDocument:
        if not self._json_path.exists():
            return NoteDocument()
        try:
            raw = json.loads(self._json_path.read_text(encoding="utf-8"))
            return NoteDocument.model_validate(raw)
        except Exception:
            return NoteDocument()

    def _save(self) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        self._doc.updated_at = datetime.now().isoformat(timespec="seconds")
        rendered = self.render_text()
        self._doc.last_synced_text = rendered
        tmp = self._json_path.with_suffix(".json.tmp")
        tmp.write_text(self._doc.model_dump_json(indent=2), encoding="utf-8")
        tmp.replace(self._json_path)
        self._txt_path.write_text(rendered, encoding="utf-8")

    def render_text(self) -> str:
        """Format the structured note cleanly for human reading in Windows Notepad."""
        with self._lock:
            doc = self._doc
            title = doc.title.strip() or "Ideation Notes"
            underline = "=" * max(12, min(len(title), 48))
            lines: list[str] = [title, underline, ""]
            if not doc.points:
                lines.append("(Ready for your ideas — speak points anytime.)")
                return "\n".join(lines)
            for idx, pt in enumerate(doc.points, 1):
                lines.append(f"{idx}. {pt.heading}")
                for detail in pt.details:
                    lines.append(f"   - {detail}")
                lines.append("")
            return "\n".join(lines).rstrip() + "\n"

    def prompt_summary(self) -> str:
        """Compact one-line status for prompt/skill injection across app switches."""
        with self._lock:
            doc = self._doc
            if not doc.points and not doc.active_mode:
                return ""
            mode_lbl = "ACTIVE dictation" if doc.active_mode else "paused"
            heads = "; ".join(f"[{i}] {p.heading}" for i, p in enumerate(doc.points[:6], 1))
            return (
                f"Active Notepad note ({mode_lbl}): '{doc.title}' "
                f"with {len(doc.points)} pointers ({heads or 'empty'})."
            )

    def _archive_current_locked(self) -> None:
        if not self._doc.points:
            return
        hist_dir = self._dir / "history"
        hist_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        slug = re.sub(r"[^a-z0-9_-]+", "-", self._doc.title.lower()).strip("-") or "notes"
        with contextlib.suppress(OSError):
            (hist_dir / f"{stamp}_{slug}.txt").write_text(self.render_text(), encoding="utf-8")

    def start_or_resume(
        self,
        *,
        topic_or_content: str = "",
        new_note: bool = False,
        llm: LLMProvider | None = None,
        current_notepad_text: str = "",
    ) -> NoteSyncResult:
        """Open/resume active note session in Notepad, optionally creating a fresh note."""
        with self._lock:
            if new_note:
                self._archive_current_locked()
                self._doc = NoteDocument(active_mode=True)
            else:
                self._doc.active_mode = True

            cleaned = topic_or_content.strip()
            if cleaned:
                topic_m = re.match(
                    r"^(?:about|on|for|regarding)\s+(.+?)[.!?]*$",
                    cleaned,
                    re.IGNORECASE,
                )
                if topic_m and len(topic_m.group(1).split()) <= 6:
                    self._doc.title = f"{topic_m.group(1).strip().title()} Notes"
                    self._save()
                    return NoteSyncResult(
                        rendered_text=self.render_text(),
                        reply=f"Notepad is ready for {self._doc.title}. Go ahead.",
                        new_tab=new_note,
                    )
                if new_note and len(cleaned.split()) <= 4 and not re.search(
                    r"\b(?:should|need|must|will|is|are|was|were|add|put)\b",
                    cleaned,
                    re.IGNORECASE,
                ):
                    self._doc.title = f"{cleaned.strip().title()} Notes"
                    self._save()
                    return NoteSyncResult(
                        rendered_text=self.render_text(),
                        reply=f"Notepad is ready for {self._doc.title}. Go ahead.",
                        new_tab=True,
                    )
                self._save()
                return self.process_utterance(
                    cleaned,
                    llm=llm,
                    current_notepad_text=current_notepad_text,
                )

            resuming = bool(self._doc.points) and not new_note
            self._save()
            if resuming:
                return NoteSyncResult(
                    rendered_text=self.render_text(),
                    reply=(
                        f"Back in Notepad on {self._doc.title} "
                        f"({len(self._doc.points)} pointers). Keep going."
                    ),
                    new_tab=False,
                )
            return NoteSyncResult(
                rendered_text=self.render_text(),
                reply=(
                    "Notepad is open for your notes. "
                    "Tell me your thoughts and I'll structure them."
                ),
                new_tab=new_note,
            )

    def pause_or_stop(self) -> str:
        """Pause continuous note dictation while keeping the active note remembered."""
        with self._lock:
            self._doc.active_mode = False
            self._save()
            count = len(self._doc.points)
            if count:
                return (
                    f"Paused note taking. Your {count} pointers in {self._doc.title} are saved "
                    "if you want to come back to them."
                )
            return "Stopped note taking."

    def _sync_manual_notepad_edits_locked(self, current_notepad_text: str) -> str:
        live = current_notepad_text.replace("\r\n", "\n").strip()
        last = self._doc.last_synced_text.replace("\r\n", "\n").strip()
        if not live or live == last or "(Ready for your ideas" in live:
            return ""
        return live[:1400]

    def process_utterance(
        self,
        user_text: str,
        llm: LLMProvider | None = None,
        *,
        force_reorganize: bool = False,
        current_notepad_text: str = "",
    ) -> NoteSyncResult:
        """Understand spoken input, summarize into structured pointers, and refresh readability."""
        cleaned = user_text.strip()
        if not cleaned and not force_reorganize:
            return NoteSyncResult(
                rendered_text=self.render_text(),
                reply="Tell me what you'd like to add to your notes.",
                changed=False,
            )

        with self._lock:
            self._doc.active_mode = True
            manual_diff = self._sync_manual_notepad_edits_locked(current_notepad_text)
            reorg_due = force_reorganize or (
                len(self._doc.points) >= 2
                and (self._doc.update_count + 1 - self._doc.last_reorganized_at_count) >= 3
            )
            snapshot = self._doc.model_copy(deep=True)

        parsed = (
            self._synthesize_with_llm(
                snapshot,
                cleaned,
                llm=llm,
                reorg_due=reorg_due,
                manual_notepad_text=manual_diff,
            )
            if llm is not None
            else None
        )

        with self._lock:
            if parsed is not None:
                reply = self._apply_structured_patch_locked(parsed, reorg_due=reorg_due)
            else:
                reply = self._apply_deterministic_fallback_locked(cleaned, force_reorganize)
            self._save()
            return NoteSyncResult(rendered_text=self.render_text(), reply=reply)

    def _synthesize_with_llm(
        self,
        doc: NoteDocument,
        utterance: str,
        *,
        llm: LLMProvider,
        reorg_due: bool,
        manual_notepad_text: str,
    ) -> dict[str, object] | None:
        points_block = "\n".join(
            f"{i}. {p.heading}\n" + "\n".join(f"   - {d}" for d in p.details)
            for i, p in enumerate(doc.points, 1)
        ) or "(empty note)"
        manual_note_ctx = (
            f"\nLive Notepad edits by user:\n{manual_notepad_text}\n"
            if manual_notepad_text
            else ""
        )
        reorg_instruction = (
            "ALSO perform a readability & structure check: if pointers overlap, feel cluttered, "
            "or would read better reordered/merged, return action='replace_all' with the clean "
            "reorganized points list without losing any real information."
            if reorg_due
            else "Prefer 'add_point' for a new idea or 'update_point' when revisiting an existing "
            "pointer (using its 1-based point_index)."
        )
        sys_msg = (
            "You are Fifi's structured ideation note editor for Windows Notepad.\n"
            "Do NOT transcribe verbatim or copy filler words. Understand the user's meaning, "
            "summarize concisely into clean pointer headings and crisp sub-bullets, and keep the "
            "note readable.\n"
            f"{reorg_instruction}\n"
            "Output ONLY valid JSON matching one of:\n"
            '1) {"action":"add_point","title":"optional","heading":"...",'
            '"details":["..."],"reply":"..."}\n'
            '2) {"action":"update_point","point_index":1,"updated_heading":"optional",'
            '"new_details":["..."],"reply":"..."}\n'
            '3) {"action":"replace_all","title":"optional",'
            '"points":[{"heading":"...","details":["..."]}],"reply":"..."}\n'
            "Keep `reply` to 1 short natural spoken sentence."
        )
        user_msg = (
            f"Note title: {doc.title}\n"
            f"Current pointers:\n{points_block}\n"
            f"{manual_note_ctx}"
            f"New spoken input: {utterance or 'Review and organize my notes for readability.'}"
        )
        try:
            resp = llm.chat(
                messages=[
                    ChatMessage(role="system", content=sys_msg),
                    ChatMessage(role="user", content=user_msg),
                ],
                tools=None,
            )
            return _extract_json_object(resp.content or "")
        except Exception:
            return None

    def _apply_structured_patch_locked(
        self,
        data: dict[str, object],
        *,
        reorg_due: bool,
    ) -> str:
        action = str(data.get("action") or "").strip().lower()
        new_title = str(data.get("title") or "").strip()
        if new_title and len(new_title) <= 60:
            self._doc.title = new_title

        reply = str(data.get("reply") or "").strip()

        if action == "update_point" and self._doc.points:
            raw_idx = data.get("point_index")
            idx = int(raw_idx) if isinstance(raw_idx, (int, float)) else 0
            if 1 <= idx <= len(self._doc.points):
                pt = self._doc.points[idx - 1]
                upd_head = _clean_line(str(data.get("updated_heading") or ""), max_len=80)
                if upd_head:
                    pt.heading = upd_head
                raw_details = data.get("new_details") or data.get("details") or []
                if isinstance(raw_details, list):
                    for d in raw_details:
                        clean_d = _clean_line(str(d))
                        if clean_d and clean_d.lower() not in {x.lower() for x in pt.details}:
                            pt.details.append(clean_d)
                self._doc.update_count += 1
                return reply or f"Added that under pointer {idx}, {pt.heading}."

        if action == "replace_all":
            raw_pts = data.get("points")
            parsed_pts: list[NotePoint] = []
            if isinstance(raw_pts, list):
                for item in raw_pts:
                    if not isinstance(item, dict):
                        continue
                    head = _clean_line(str(item.get("heading") or ""), max_len=80)
                    dets_raw = item.get("details") or []
                    dets = [
                        _clean_line(str(d))
                        for d in (dets_raw if isinstance(dets_raw, list) else [])
                        if _clean_line(str(d))
                    ]
                    if head:
                        parsed_pts.append(NotePoint(heading=head, details=dets))
            min_keep = 1 if len(self._doc.points) < 3 else max(1, len(self._doc.points) // 2)
            if parsed_pts and len(parsed_pts) >= min_keep:
                self._doc.points = parsed_pts
                self._doc.update_count += 1
                self._doc.last_reorganized_at_count = self._doc.update_count
                return reply or (
                    f"Reorganized your notes into {len(parsed_pts)} clear pointers in Notepad."
                )

        heading = _clean_line(str(data.get("heading") or ""), max_len=80)
        raw_details = data.get("details") or data.get("new_details") or []
        details = [
            _clean_line(str(d))
            for d in (raw_details if isinstance(raw_details, list) else [])
            if _clean_line(str(d))
        ]
        if not heading and details:
            heading = _make_concise_heading(details[0])
        if heading:
            self._doc.points.append(NotePoint(heading=heading, details=details))
            self._doc.update_count += 1
            if reorg_due:
                self._doc.last_reorganized_at_count = self._doc.update_count
            return reply or f"Added pointer {len(self._doc.points)}: {heading}."

        return self._apply_deterministic_fallback_locked(reply or "Note item", False)

    def _apply_deterministic_fallback_locked(self, utterance: str, force_reorganize: bool) -> str:
        if force_reorganize and self._doc.points:
            # Merge duplicate headings cleanly when organizing offline.
            merged: list[NotePoint] = []
            by_key: dict[str, NotePoint] = {}
            for pt in self._doc.points:
                key = pt.heading.strip().lower()
                if key in by_key:
                    for det in pt.details:
                        if det not in by_key[key].details:
                            by_key[key].details.append(det)
                else:
                    copy_pt = NotePoint(heading=pt.heading, details=list(pt.details))
                    by_key[key] = copy_pt
                    merged.append(copy_pt)
            self._doc.points = merged
            self._doc.last_reorganized_at_count = self._doc.update_count
            return f"Reviewed and organized your {len(merged)} note pointers in Notepad."

        stripped = _FILLER_LEAD_RE.sub("", utterance.strip()).strip()
        summary = _clean_line(stripped or utterance)
        if not summary:
            return "Tell me what you want noted."

        # Check explicit ordinal revisit ("go back to first point and add...")
        rev_m = _REVISIT_INDEX_RE.search(utterance)
        target_idx: int | None = None
        if rev_m:
            tok = (rev_m.group(1) or rev_m.group(2) or "").lower()
            if tok in _ORDINAL_MAP:
                target_idx = _ORDINAL_MAP[tok]
            elif tok.isdigit():
                target_idx = int(tok)

        if target_idx is not None and 1 <= target_idx <= len(self._doc.points):
            pt = self._doc.points[target_idx - 1]
            detail_clean = re.sub(
                r"^(?:and\s+)?(?:add|include|mention)\s+(?:that\s+)?",
                "",
                summary,
                flags=re.IGNORECASE,
            ).strip()
            detail = _clean_line(detail_clean or summary)
            if detail and detail not in pt.details:
                pt.details.append(detail)
            self._doc.update_count += 1
            return f"Updated pointer {target_idx} ({pt.heading}) in Notepad."

        # Keyword match against existing pointer headings when user says "go back to ..."
        if any(cue in utterance.lower() for cue in ("go back", "revisit", "old point", "under ")):
            stop_ref = {"back", "point", "pointer", "notes", "revisit", "under"}
            u_words = {
                w
                for w in re.findall(r"[a-z0-9]+", utterance.lower())
                if len(w) >= 4 and w not in stop_ref
            }
            for idx, pt in enumerate(self._doc.points, 1):
                h_words = set(re.findall(r"[a-z0-9]+", pt.heading.lower()))
                if u_words & h_words:
                    pt.details.append(summary)
                    self._doc.update_count += 1
                    return f"Added that under pointer {idx} ({pt.heading})."

        heading = _make_concise_heading(summary)
        self._doc.points.append(NotePoint(heading=heading, details=[summary]))
        self._doc.update_count += 1
        return f"Added pointer {len(self._doc.points)}: {heading}."
