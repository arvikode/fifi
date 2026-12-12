"""Structured voice & I/O flight recorder capturing raw .wav clips and JSONL events."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import threading
import wave
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

import numpy as np
from numpy.typing import NDArray

from fifi.core.redaction import redact_payload


def default_recordings_root() -> Path:
    """Store captured voice clips and telemetry under the user's Fifi data directory."""
    local_app_data = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    return local_app_data / "fifi" / "logs" / "recordings"


class SessionRecorder:
    """Records raw user/rejected .wav clips alongside structured JSONL I/O telemetry."""

    def __init__(
        self,
        root_dir: Path | None = None,
        *,
        max_sessions: int = 8,
        enabled: bool = True,
    ) -> None:
        self._root_dir = root_dir or default_recordings_root()
        self._max_sessions = max(1, max_sessions)
        self._enabled = enabled
        self._lock = threading.Lock()
        self._session_dir: Path | None = None
        self._events_path: Path | None = None
        self._clip_seq = 0
        self._rej_seq = 0
        self._shot_seq = 0
        self._gest_seq = 0

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def session_dir(self) -> Path | None:
        return self._session_dir

    @property
    def events_path(self) -> Path | None:
        return self._events_path

    def start_session(self) -> Path | None:
        """Create a timestamped recording folder and prune older sessions beyond cap."""
        if not self._enabled:
            return None
        with self._lock:
            self._root_dir.mkdir(parents=True, exist_ok=True)
            self._prune_old_sessions_unlocked()
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
            session_dir = self._root_dir / stamp
            session_dir.mkdir(parents=True, exist_ok=True)
            self._session_dir = session_dir
            self._events_path = session_dir / "events.jsonl"
            self._clip_seq = 0
            self._rej_seq = 0
            self._shot_seq = 0
            self._gest_seq = 0
            self._append_unlocked("session_start", {"session_dir": str(session_dir)})
            return session_dir

    def _prune_old_sessions_unlocked(self) -> None:
        dirs = sorted(
            [p for p in self._root_dir.iterdir() if p.is_dir()],
            key=lambda p: p.name,
        )
        excess = len(dirs) - (self._max_sessions - 1)
        for old_dir in dirs[: max(0, excess)]:
            with contextlib.suppress(OSError):
                shutil.rmtree(old_dir)

    def _ensure_started_unlocked(self) -> Path:
        if self._session_dir is None or self._events_path is None:
            self._root_dir.mkdir(parents=True, exist_ok=True)
            self._prune_old_sessions_unlocked()
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
            self._session_dir = self._root_dir / stamp
            self._session_dir.mkdir(parents=True, exist_ok=True)
            self._events_path = self._session_dir / "events.jsonl"
        return self._session_dir

    def _append_unlocked(self, kind: str, data: dict[str, Any]) -> None:
        if not self._enabled:
            return
        self._ensure_started_unlocked()
        assert self._events_path is not None
        record = {
            "ts": datetime.now().isoformat(timespec="milliseconds"),
            "kind": kind,
            **data,
        }
        safe_record = redact_payload(record)
        if not isinstance(safe_record, dict):
            safe_record = record
        with contextlib.suppress(OSError), self._events_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(safe_record, ensure_ascii=False) + "\n")

    def record_event(self, kind: str, **payload: Any) -> None:
        """Append any structured event payload to the active session JSONL stream."""
        if not self._enabled:
            return
        with self._lock:
            self._append_unlocked(kind, payload)

    def record_audio_clip(
        self,
        category: Literal["accepted", "rejected", "barge_in"],
        pcm_f32: NDArray[np.float32],
        *,
        sample_rate: int = 16000,
        meta: dict[str, Any] | None = None,
    ) -> Path | None:
        """Persist raw 16 kHz mono WAV audio + telemetry metadata for later inspection."""
        if not self._enabled or pcm_f32.size == 0:
            return None
        arr = np.asarray(pcm_f32, dtype=np.float32).reshape(-1)
        rms = float(np.sqrt(np.mean(arr * arr)))
        peak = float(np.max(np.abs(arr)))
        dur_sec = round(arr.size / float(max(1, sample_rate)), 3)
        i16 = np.clip(arr * 32767.0, -32768.0, 32767.0).astype(np.int16)

        with self._lock:
            session_dir = self._ensure_started_unlocked()
            if category == "rejected":
                self._rej_seq += 1
                fname = f"rej_{self._rej_seq:04d}.wav"
            elif category == "barge_in":
                self._clip_seq += 1
                fname = f"barge_{self._clip_seq:04d}.wav"
            else:
                self._clip_seq += 1
                fname = f"user_{self._clip_seq:04d}.wav"
            wav_path = session_dir / fname
            with contextlib.suppress(OSError), wave.open(str(wav_path), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(sample_rate)
                wf.writeframes(i16.tobytes())
            payload: dict[str, Any] = {
                "category": category,
                "wav": str(wav_path),
                "duration_sec": dur_sec,
                "rms": round(rms, 5),
                "peak": round(peak, 4),
            }
            if meta:
                payload.update(meta)
            self._append_unlocked("audio_clip", payload)
            return wav_path

    def reserve_screenshot_path(self, phase: str) -> Path | None:
        """Reserve the next debug screenshot file path if debug recording is enabled."""
        if not self._enabled:
            return None
        chars = [ch for ch in phase.lower() if ch.isalnum() or ch in ("_", "-")]
        safe_phase = "".join(chars) or "shot"
        with self._lock:
            session_dir = self._ensure_started_unlocked()
            self._shot_seq += 1
            return session_dir / f"shot_{self._shot_seq:04d}_{safe_phase}.jpg"

    def record_screenshot(
        self,
        phase: str,
        path: Path,
        *,
        width: int = 0,
        height: int = 0,
        meta: dict[str, Any] | None = None,
    ) -> None:
        """Log a captured debug screenshot event alongside optional screen metadata."""
        if not self._enabled:
            return
        payload: dict[str, Any] = {
            "phase": phase,
            "path": str(path),
            "width": width,
            "height": height,
        }
        if meta:
            payload.update(meta)
        self.record_event("screenshot", **payload)

    def reserve_gesture_path(self, kind: str) -> Path | None:
        """Reserve the next annotated gesture snapshot JPEG path if debug recording is enabled."""
        if not self._enabled:
            return None
        chars = [ch for ch in kind.lower() if ch.isalnum() or ch in ("_", "-")]
        safe_kind = "".join(chars) or "obs"
        with self._lock:
            session_dir = self._ensure_started_unlocked()
            self._gest_seq += 1
            return session_dir / f"gesture_{self._gest_seq:04d}_{safe_kind}.jpg"

    def record_gesture_snapshot(
        self,
        snapshot_kind: str,
        path: Path,
        *,
        width: int = 0,
        height: int = 0,
        meta: dict[str, Any] | None = None,
    ) -> None:
        """Log an annotated skeletal gesture frame event alongside runtime metrics."""
        if not self._enabled:
            return
        payload: dict[str, Any] = {
            "snapshot_kind": snapshot_kind,
            "path": str(path),
            "width": width,
            "height": height,
        }
        if meta:
            payload.update(meta)
        self.record_event("gesture_snapshot", **payload)


def load_latest_session_events(
    root_dir: Path | None = None, *, limit: int = 50
) -> tuple[Path | None, list[dict[str, Any]]]:
    """Return `(session_dir, recent_events)` for the newest captured Fifi recording."""
    root = root_dir or default_recordings_root()
    if not root.exists():
        return None, []
    dirs = sorted([p for p in root.iterdir() if p.is_dir()], key=lambda p: p.name)
    if not dirs:
        return None, []
    latest_dir = dirs[-1]
    events_file = latest_dir / "events.jsonl"
    if not events_file.exists():
        return latest_dir, []
    parsed: list[dict[str, Any]] = []
    for raw_line in events_file.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]:
        if not raw_line.strip():
            continue
        with contextlib.suppress(json.JSONDecodeError):
            obj = json.loads(raw_line)
            if isinstance(obj, dict):
                parsed.append(obj)
    return latest_dir, parsed
