"""Tests for the encrypted PII vault."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from fifi.core.vault import DpapiCipher, PiiVault


class FakeCipher:
    """Reversible test cipher (never use outside tests)."""

    def encrypt(self, data: bytes) -> bytes:
        return bytes(byte ^ 0x5A for byte in data)

    def decrypt(self, data: bytes) -> bytes:
        return bytes(byte ^ 0x5A for byte in data)


def _vault(tmp_path: Path, **kwargs: object) -> PiiVault:
    vault = PiiVault(tmp_path / "vault.json", FakeCipher(), **kwargs)  # type: ignore[arg-type]
    vault.unlock()
    return vault


def test_roundtrip_and_prompt_context_hides_values(tmp_path: Path) -> None:
    vault = _vault(tmp_path)
    vault.put("support_email", "me@example.com", label="Support email")
    vault.put("phone", "+1 555 0100", label="Phone")

    assert vault.keys() == ["phone", "support_email"]
    assert vault.resolve("vault:support_email", confirmed=True) == "me@example.com"
    assert vault.resolve("phone", confirmed=True) == "+1 555 0100"

    context = vault.render_prompt_context()
    assert "support_email (Support email)" in context
    assert "me@example.com" not in context
    assert "+1 555 0100" not in context


def test_sensitive_values_require_confirmation(tmp_path: Path) -> None:
    vault = _vault(tmp_path)
    vault.put("address", "1 Main St")
    assert vault.resolve("address") is None
    assert vault.resolve("address", confirmed=True) == "1 Main St"


def test_consent_callback_can_authorize(tmp_path: Path) -> None:
    asked: list[tuple[str, str]] = []

    def consent(key: str, label: str) -> bool:
        asked.append((key, label))
        return True

    vault = _vault(tmp_path, consent=consent)
    vault.put("address", "1 Main St", label="Home address")
    assert vault.resolve("address") == "1 Main St"
    assert asked == [("address", "Home address")]


def test_consent_denial_is_audited_without_value(tmp_path: Path) -> None:
    vault = _vault(tmp_path)
    vault.put("address", "1 Main St")
    assert vault.resolve("address") is None
    audit = (tmp_path / "vault.audit.jsonl").read_text(encoding="utf-8")
    assert '"action": "denied"' in audit
    assert "1 Main St" not in audit


def test_use_is_audited_without_value(tmp_path: Path) -> None:
    vault = _vault(tmp_path)
    vault.put("email", "me@example.com")
    assert vault.resolve("email", confirmed=True) == "me@example.com"
    lines = [
        json.loads(line)
        for line in (tmp_path / "vault.audit.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert lines[-1] == {"ts": lines[-1]["ts"], "action": "use", "key": "email"}
    assert "me@example.com" not in json.dumps(lines)


def test_credentials_are_refused(tmp_path: Path) -> None:
    vault = _vault(tmp_path)
    with pytest.raises(ValueError):
        vault.put("account_password", "hunter2")
    with pytest.raises(ValueError):
        vault.put("email", "me@example.com", label="API key")
    with pytest.raises(ValueError):
        vault.put("email", "   ")
    with pytest.raises(ValueError):
        vault.put("Bad Key!", "value")


def test_redact_replaces_known_values(tmp_path: Path) -> None:
    vault = _vault(tmp_path)
    vault.put("email", "me@example.com")
    vault.put("phone", "+1 555 0100")
    text = vault.redact("send to me@example.com or call +1 555 0100")
    assert "me@example.com" not in text
    assert "+1 555 0100" not in text
    assert "[vault:email]" in text
    assert "[vault:phone]" in text


def test_remove_and_persistence(tmp_path: Path) -> None:
    path = tmp_path / "vault.json"
    first = PiiVault(path, FakeCipher())
    first.unlock()
    first.put("email", "me@example.com")
    first.put("phone", "+1 555 0100")
    assert first.remove("phone")
    assert not first.remove("phone")
    first.lock()
    assert not first.is_unlocked

    second = PiiVault(path, FakeCipher())
    second.unlock()
    assert second.keys() == ["email"]
    assert second.resolve("email", confirmed=True) == "me@example.com"

    raw = path.read_text(encoding="utf-8")
    assert "me@example.com" not in raw


def test_locked_vault_refuses_access(tmp_path: Path) -> None:
    vault = PiiVault(tmp_path / "vault.json", FakeCipher())
    with pytest.raises(RuntimeError):
        vault.keys()


@pytest.mark.skipif(sys.platform != "win32", reason="DPAPI is Windows-only")
def test_dpapi_roundtrip() -> None:
    cipher = DpapiCipher()
    try:
        blob = cipher.encrypt(b"hello dpapi")
    except OSError:
        pytest.skip("DPAPI unavailable in this session")
    assert blob != b"hello dpapi"
    assert cipher.decrypt(blob) == b"hello dpapi"
