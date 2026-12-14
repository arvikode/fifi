"""Thread-safe console + workspace session logger for zero-friction debugging."""

from __future__ import annotations

import os
import sys
import threading
from datetime import datetime
from pathlib import Path

from fifi.core.redaction import redact_text


def default_session_log_path() -> Path:
    """Place rolling session logs under the user's Fifi data directory."""
    local_app_data = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    return local_app_data / "fifi" / "logs" / "fifi_session.log"


class SessionLogger:
    """Tees timestamped runtime diagnostics to stdout and a rolling local log file."""

    def __init__(
        self,
        path: Path | None = None,
        max_bytes: int = 512_000,
        *,
        default_stdout: bool = True,
    ) -> None:
        self._path = path or default_session_log_path()
        self._max_bytes = max_bytes
        self._default_stdout = default_stdout
        self._lock = threading.Lock()
        self._initialized = False

    @property
    def path(self) -> Path:
        return self._path

    def start_session(self) -> None:
        """Rotate oversized logs if needed and record a fresh session header."""
        with self._lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            if self._path.exists() and self._path.stat().st_size > self._max_bytes:
                tail = self._path.read_text(encoding="utf-8", errors="replace")[-128_000:]
                self._path.write_text(tail, encoding="utf-8")
            stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            header = f"\n=== Fifi Session Started {stamp} ===\n"
            with self._path.open("a", encoding="utf-8") as fh:
                fh.write(header)
            self._initialized = True

    def log(self, message: str, *, also_stdout: bool | None = None) -> None:
        """Write a timestamped line to the session log and optionally stdout."""
        safe_message = redact_text(message)
        stamp = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        line = f"[{stamp}] {safe_message}"
        with self._lock:
            if not self._initialized:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                self._initialized = True
            with self._path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        emit_stdout = self._default_stdout if also_stdout is None else also_stdout
        if emit_stdout:
            encoding = getattr(sys.stdout, "encoding", None)
            if encoding:
                safe_message = safe_message.encode(
                    encoding, errors="backslashreplace"
                ).decode(encoding)
            print(safe_message, flush=True)
