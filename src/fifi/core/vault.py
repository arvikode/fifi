"""Encrypted local PII vault with capability-token resolution.

The model never sees stored values.  It receives opaque tokens such as
``vault:support_email`` and the local executor resolves them just before typing
into a field.  Values are encrypted at rest (Windows DPAPI by default), every use
is audited without logging the value, and password/credential-like entries are
rejected.  Guardrail libraries can enforce policy around this vault, but the
security boundary is here: encryption + local resolution + explicit consent.
"""

from __future__ import annotations

import base64
import contextlib
import ctypes
import json
import os
import re
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, cast

_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
_FORBIDDEN_RE = re.compile(
    r"password|passwd|passcode|secret|api[ _-]?key|token|credential|private[ _-]?key",
    re.IGNORECASE,
)
_TOKEN_PREFIX = "vault:"


class VaultCipher(Protocol):
    """Symmetric byte cipher used by the vault."""

    def encrypt(self, data: bytes) -> bytes:
        """Encrypt plaintext bytes."""
        ...

    def decrypt(self, data: bytes) -> bytes:
        """Decrypt ciphertext bytes."""
        ...


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.c_uint32),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _dpapi(data: bytes, *, protect: bool) -> bytes:
    if sys.platform != "win32":
        raise OSError("Windows DPAPI is only available on Windows")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    buffer = ctypes.create_string_buffer(data, len(data))
    in_blob = _DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
    out_blob = _DataBlob()
    if protect:
        ok = crypt32.CryptProtectData(
            ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)
        )
    else:
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)
        )
    if not ok:
        raise OSError(ctypes.get_last_error(), "DPAPI call failed")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


class DpapiCipher:
    """Per-Windows-account encryption via DPAPI (no key management needed)."""

    def encrypt(self, data: bytes) -> bytes:
        return _dpapi(data, protect=True)

    def decrypt(self, data: bytes) -> bytes:
        return _dpapi(data, protect=False)


@dataclass(frozen=True, slots=True)
class VaultEntry:
    """One stored piece of personal information."""

    key: str
    label: str
    value: str
    sensitive: bool = True


ConsentFn = Callable[[str, str], bool]


class SessionConsent:
    """Caches per-key approvals for one session so the user is asked once.

    A denial is remembered too, so the same sensitive value is not re-prompted
    on every turn.  The wrapped prompt is only called off the audio thread.
    """

    def __init__(self, prompt: Callable[[str, str], bool]) -> None:
        self._prompt = prompt
        self._approved: set[str] = set()
        self._denied: set[str] = set()
        self._lock = threading.Lock()

    def __call__(self, key: str, label: str) -> bool:
        with self._lock:
            if key in self._approved:
                return True
            if key in self._denied:
                return False
        allowed = bool(self._prompt(key, label))
        with self._lock:
            (self._approved if allowed else self._denied).add(key)
        return allowed

    def clear(self) -> None:
        """Forget all approvals (a new session starts clean)."""
        with self._lock:
            self._approved.clear()
            self._denied.clear()


def message_box_consent(key: str, label: str) -> bool:
    """Ask the user with a native Yes/No dialog (Windows); deny elsewhere."""
    if sys.platform != "win32":
        return False
    described = f"'{key}'" + (f" ({label})" if label else "")
    text = f"Allow Fifi to use {described} from your local vault for this session?"
    # MB_YESNO | MB_ICONQUESTION | MB_SETFOREGROUND
    flags = 0x00000004 | 0x00000020 | 0x00010000
    try:
        answer = ctypes.windll.user32.MessageBoxW(None, text, "Fifi vault consent", flags)
    except Exception:
        return False
    return int(answer) == 6  # IDYES


def default_vault_paths() -> tuple[Path, Path]:
    """Return ``(vault.json, vault.audit.jsonl)`` under ``%LOCALAPPDATA%\\fifi``."""
    local = Path(
        os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))
    )
    base = local / "fifi"
    return base / "vault.json", base / "vault.audit.jsonl"


class PiiVault:
    """Thread-safe, encrypted key/value store for user PII."""

    def __init__(
        self,
        path: Path | str,
        cipher: VaultCipher,
        *,
        audit_path: Path | str | None = None,
        consent: ConsentFn | None = None,
    ) -> None:
        self._path = Path(path)
        self._cipher = cipher
        self._audit_path = (
            Path(audit_path) if audit_path is not None else self._path.with_suffix(".audit.jsonl")
        )
        self._consent = consent
        self._lock = threading.Lock()
        self._entries: dict[str, VaultEntry] | None = None

    # -- lifecycle -------------------------------------------------------
    @property
    def is_unlocked(self) -> bool:
        """Whether decrypted entries are currently in memory."""
        return self._entries is not None

    def unlock(self) -> bool:
        """Decrypt the vault into memory.  An absent file yields an empty vault."""
        with self._lock:
            if self._entries is not None:
                return True
            if not self._path.exists():
                self._entries = {}
                return True
            raw = cast(dict[str, Any], json.loads(self._path.read_text(encoding="utf-8")))
            blob = base64.b64decode(str(raw["blob"]))
            decoded = self._cipher.decrypt(blob)
            payload = cast(dict[str, Any], json.loads(decoded.decode("utf-8")))
            entries: dict[str, VaultEntry] = {}
            for key, item in payload.items():
                if not isinstance(item, dict):
                    continue
                entries[str(key)] = VaultEntry(
                    key=str(key),
                    label=str(item.get("label") or ""),
                    value=str(item.get("value") or ""),
                    sensitive=bool(item.get("sensitive", True)),
                )
            self._entries = entries
            return True

    def lock(self) -> None:
        """Drop decrypted entries from memory."""
        with self._lock:
            self._entries = None

    # -- writes ----------------------------------------------------------
    def put(
        self, key: str, value: str, *, label: str = "", sensitive: bool = True
    ) -> None:
        """Store a value.  Credential-like keys or labels are refused."""
        cleaned_key = key.strip().lower()
        if not _KEY_RE.match(cleaned_key):
            raise ValueError("vault keys must match [a-z0-9][a-z0-9_.-]{0,63}")
        if _FORBIDDEN_RE.search(cleaned_key) or _FORBIDDEN_RE.search(label):
            raise ValueError("the vault refuses passwords, tokens, and credentials")
        if not value.strip():
            raise ValueError("vault values cannot be empty")
        with self._lock:
            entries = self._require_unlocked()
            entries[cleaned_key] = VaultEntry(
                key=cleaned_key,
                label=label.strip(),
                value=value,
                sensitive=sensitive,
            )
            self._save_locked(entries)

    def remove(self, key: str) -> bool:
        """Delete an entry; return whether it existed."""
        with self._lock:
            entries = self._require_unlocked()
            existed = entries.pop(key.strip().lower(), None) is not None
            if existed:
                self._save_locked(entries)
            return existed

    # -- reads -----------------------------------------------------------
    def keys(self) -> list[str]:
        """Return stored keys (never values)."""
        with self._lock:
            return sorted(self._require_unlocked())

    def labels(self) -> dict[str, str]:
        """Return key -> human label (never values)."""
        with self._lock:
            entries = self._require_unlocked()
            return {key: entry.label for key, entry in entries.items()}

    def resolve(self, token: str, *, confirmed: bool = False) -> str | None:
        """Resolve ``vault:key`` to its value, honoring consent and auditing use."""
        key = token.strip()
        if key.lower().startswith(_TOKEN_PREFIX):
            key = key[len(_TOKEN_PREFIX) :]
        key = key.strip().lower()
        with self._lock:
            entries = self._require_unlocked()
            entry = entries.get(key)
        if entry is None:
            self._audit("miss", key)
            return None
        allowed = not entry.sensitive or confirmed
        if not allowed and self._consent is not None:
            allowed = bool(self._consent(entry.key, entry.label))
        if not allowed:
            self._audit("denied", key)
            return None
        self._audit("use", key)
        return entry.value

    def redact(self, text: str) -> str:
        """Replace any stored value occurring in ``text`` with its token."""
        with self._lock:
            entries = list(self._require_unlocked().values())
        redacted = text
        for entry in sorted(entries, key=lambda e: len(e.value), reverse=True):
            if len(entry.value) >= 3:
                redacted = redacted.replace(entry.value, f"[{_TOKEN_PREFIX}{entry.key}]")
        return redacted

    def render_prompt_context(self, max_chars: int = 400) -> str:
        """List available fields for the model without revealing values."""
        with self._lock:
            entries = self._require_unlocked()
        if not entries:
            return ""
        fields = ", ".join(
            f"{key}{f' ({entry.label})' if entry.label else ''}"
            for key, entry in sorted(entries.items())
        )
        text = f"AVAILABLE VAULT FIELDS (values hidden): {fields}"
        return text[:max_chars]

    # -- internals -------------------------------------------------------
    def _require_unlocked(self) -> dict[str, VaultEntry]:
        if self._entries is None:
            raise RuntimeError("vault is locked; call unlock() first")
        return self._entries

    def _save_locked(self, entries: dict[str, VaultEntry]) -> None:
        payload = {
            key: {"label": entry.label, "value": entry.value, "sensitive": entry.sensitive}
            for key, entry in entries.items()
        }
        blob = self._cipher.encrypt(json.dumps(payload).encode("utf-8"))
        document = {"version": 1, "blob": base64.b64encode(blob).decode("ascii")}
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        tmp.write_text(json.dumps(document), encoding="utf-8")
        with _best_effort_private(tmp):
            os.replace(tmp, self._path)

    def _audit(self, action: str, key: str) -> None:
        try:
            self._audit_path.parent.mkdir(parents=True, exist_ok=True)
            with self._audit_path.open("a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps({"ts": time.time(), "action": action, "key": key}) + "\n"
                )
        except OSError:
            pass


class _best_effort_private:
    """Context manager that tightens file permissions where supported."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def __enter__(self) -> None:
        with contextlib.suppress(OSError):
            os.chmod(self._path, 0o600)

    def __exit__(self, *_exc: object) -> None:
        return None
