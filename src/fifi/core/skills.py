"""Model-independent workflow skills and user context loader (no fine-tuning required)."""

from __future__ import annotations

import os
import re
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import yaml


def builtin_skills_dir() -> Path:
    """Return the built-in workflow playbooks directory shipped inside the `fifi` package."""
    return Path(__file__).resolve().parent.parent / "skills"


def default_user_skills_dir() -> Path:
    """Return the user-editable custom skill directory under C:\\ LocalAppData."""
    local_app_data = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    return local_app_data / "fifi" / "skills"


@dataclass(frozen=True, slots=True)
class SkillEntry:
    """Parsed domain/workflow skill playbook loaded from a markdown file."""

    name: str
    triggers: tuple[str, ...]
    apps: tuple[str, ...]
    urls: tuple[str, ...]
    always_include: bool
    priority: int
    body: str
    source_path: Path


def _split_csv_or_list(raw: object) -> tuple[str, ...]:
    if isinstance(raw, str):
        items = [part.strip().lower() for part in raw.split(",")]
        return tuple(item for item in items if item)
    if isinstance(raw, list):
        items = [str(part).strip().lower() for part in raw]
        return tuple(item for item in items if item)
    return ()


def parse_skill_markdown(text: str, path: Path) -> SkillEntry | None:
    """Parse a markdown skill file with optional YAML frontmatter."""
    cleaned = text.strip()
    if not cleaned:
        return None

    meta: dict[str, object] = {}
    body = cleaned
    if cleaned.startswith("---"):
        parts = cleaned.split("---", 2)
        if len(parts) == 3:
            try:
                loaded = yaml.safe_load(parts[1])
                if isinstance(loaded, dict):
                    meta = {str(k): v for k, v in loaded.items()}
                body = parts[2].strip()
            except Exception:
                body = parts[2].strip() if len(parts) >= 3 else cleaned

    if not body:
        return None
    name = str(meta.get("name") or path.stem).strip() or path.stem
    triggers = _split_csv_or_list(meta.get("triggers"))
    apps = _split_csv_or_list(meta.get("apps"))
    urls = _split_csv_or_list(meta.get("urls"))
    always_include = bool(meta.get("always_include", False))
    raw_prio = meta.get("priority", 10)
    priority = int(raw_prio) if isinstance(raw_prio, (int, float)) else 10
    return SkillEntry(
        name=name,
        triggers=triggers,
        apps=apps,
        urls=urls,
        always_include=always_include,
        priority=priority,
        body=body,
        source_path=path,
    )


class SkillKnowledgeStore:
    """Loads built-in and custom skill files on C:\\ and injects relevant context per turn."""

    def __init__(
        self,
        *,
        builtin_dir: Path | None = None,
        user_dir: Path | None = None,
    ) -> None:
        self._builtin_dir = builtin_dir or builtin_skills_dir()
        self._user_dir = user_dir or default_user_skills_dir()
        self._lock = threading.RLock()
        self._skills: list[SkillEntry] = []
        self.reload()

    @property
    def user_dir(self) -> Path:
        return self._user_dir

    def reload(self) -> None:
        """Load built-in and user skill files, letting user overrides replace matching names."""
        by_name: dict[str, SkillEntry] = {}
        for folder in (self._builtin_dir, self._user_dir):
            if not folder.exists():
                continue
            for md_path in sorted(folder.glob("*.md")):
                try:
                    entry = parse_skill_markdown(md_path.read_text(encoding="utf-8"), md_path)
                except OSError:
                    entry = None
                if entry is not None:
                    by_name[entry.name.lower()] = entry
        with self._lock:
            self._skills = sorted(
                by_name.values(),
                key=lambda s: (-int(s.always_include), -s.priority, s.name),
            )

    def list_skills(self) -> list[SkillEntry]:
        with self._lock:
            return list(self._skills)

    def save_user_skill(
        self,
        name: str,
        guidance: str,
        *,
        triggers: Sequence[str] = (),
        apps: Sequence[str] = (),
        urls: Sequence[str] = (),
        always_include: bool = False,
    ) -> Path:
        """Persist a reusable user-taught workflow skill under LocalAppData on C:\\."""
        slug = re.sub(r"[^a-z0-9_-]+", "-", name.strip().lower()).strip("-_") or "custom-skill"
        self._user_dir.mkdir(parents=True, exist_ok=True)
        path = self._user_dir / f"{slug}.md"

        meta: dict[str, object] = {
            "name": slug,
            "triggers": ", ".join(t.strip().lower() for t in triggers if t.strip()),
            "apps": ", ".join(a.strip().lower() for a in apps if a.strip()),
            "urls": ", ".join(u.strip().lower() for u in urls if u.strip()),
            "always_include": always_include,
            "priority": 35,
        }
        header = yaml.safe_dump(meta, sort_keys=False).strip()
        clean_body = "\n".join(ln.rstrip() for ln in guidance.strip().splitlines() if ln.strip())
        if not clean_body.startswith("-"):
            clean_body = f"- {clean_body}"
        path.write_text(f"---\n{header}\n---\n{clean_body}\n", encoding="utf-8")
        self.reload()
        return path

    def select_prompt_context(
        self,
        user_text: str,
        *,
        active_app: str = "",
        active_url: str = "",
        open_windows: Sequence[str] = (),
        max_chars: int = 1600,
    ) -> str:
        """Select baseline + situation-relevant skill guidance within a tight token budget."""
        low_text = user_text.lower()
        low_app = active_app.lower()
        low_url = active_url.lower()
        low_wins = " ".join(w.lower() for w in open_windows)

        with self._lock:
            entries = list(self._skills)

        selected: list[tuple[int, SkillEntry]] = []
        for entry in entries:
            score = entry.priority if entry.always_include else 0
            if any(u in low_url or u in low_wins for u in entry.urls):
                score += 40
            if any(a in low_app or a in low_wins for a in entry.apps):
                score += 30
            hits = sum(
                1
                for trig in entry.triggers
                if re.search(rf"\b{re.escape(trig)}\b", low_text)
                or (len(trig) >= 4 and trig in low_text)
            )
            if hits > 0:
                score += 25 + hits * 10
            if entry.always_include or score > 0:
                selected.append((score, entry))

        # Prioritize highest relevance match first so situational playbooks aren't crowded out.
        selected.sort(key=lambda item: (-item[0], -int(item[1].always_include), item[1].name))
        chunks: list[str] = []
        total_len = 0
        for _score, entry in selected:
            block = f"[{entry.name}]\n{entry.body}"
            if chunks and total_len + len(block) + 2 > max_chars:
                continue
            chunks.append(block)
            total_len += len(block) + 2
            if len(chunks) >= 3 and total_len >= int(max_chars * 0.85):
                break
        if not chunks:
            return ""
        return "Workflow skills & context:\n" + "\n".join(chunks)


def adapt_skills_context_for_astra(ctx: str) -> str:
    """Translate local/MCP playbook tool hints cleanly to Astra Live tool calls."""
    if not ctx:
        return ""
    replacements: tuple[tuple[str, str], ...] = (
        (
            "browser_snapshot + browser_click on the Skip ref in Playwright MCP, "
            "or browser_skip_ad in legacy browser mode",
            "click_screen on the Skip / Skip Ad button",
        ),
        ("browser_snapshot + browser_click", "click_screen"),
        ("browser_skip_ad", "click_screen(label='Skip Ad')"),
        ("win_snapshot or browser_snapshot", "inspect_screen (or visual screenshot)"),
        ("browser_snapshot", "visual screenshot / click_screen"),
        (
            "browser_tabs / win_app",
            "browser_action(action='switch_tab') / window_control(action='switch')",
        ),
        (
            'switch_app("youtube") / browser_switch_tab("youtube")',
            "browser_action(action='switch_tab', value='YouTube')",
        ),
        ("switch_app", "window_control(action='switch')"),
        ("browser_switch_tab", "browser_action(action='switch_tab')"),
        ("browser_open", "browser_action(action='open_url')"),
        ("browser_click", "click_screen"),
        ("notes_action", "memory_or_notes(action='note_start'|'note_add'|'note_stop')"),
        ("desktop_type", "type_text"),
        ("screen_inspect", "inspect_screen"),
    )
    adapted = ctx
    for src, dst in replacements:
        adapted = adapted.replace(src, dst)
    return adapted
