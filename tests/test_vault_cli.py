"""Tests for the vault CLI and per-session consent caching."""

from __future__ import annotations

from pathlib import Path

import pytest

from fifi import cli
from fifi.core.vault import SessionConsent


class _XorCipher:
    """Test cipher: reversible and independent of the OS key store."""

    def encrypt(self, data: bytes) -> bytes:
        return bytes(byte ^ 0x5A for byte in data)

    def decrypt(self, data: bytes) -> bytes:
        return bytes(byte ^ 0x5A for byte in data)


@pytest.fixture
def vault_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(
        cli,
        "_cli_vault_paths",
        lambda: (tmp_path / "vault.json", tmp_path / "vault.audit.jsonl"),
    )
    monkeypatch.setattr(cli, "_cli_cipher", _XorCipher)
    return tmp_path


def test_vault_cli_round_trip(
    vault_cli: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret = "aravi@example.com"
    monkeypatch.setattr(cli, "_read_secret", lambda _prompt: secret)

    assert cli.main(["vault", "add", "email", "--label", "Work email"]) == 0
    added = capsys.readouterr().out
    assert secret not in added

    assert cli.main(["vault", "list"]) == 0
    listed = capsys.readouterr().out
    assert "email" in listed
    assert "Work email" in listed
    assert secret not in listed

    assert cli.main(["vault", "remove", "email"]) == 0
    assert "Removed" in capsys.readouterr().out
    assert cli.main(["vault", "list"]) == 0
    assert "Vault is empty" in capsys.readouterr().out


def test_vault_cli_refuses_credentials(
    vault_cli: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "_read_secret", lambda _prompt: "sk-not-a-real-key")
    assert cli.main(["vault", "add", "api_key"]) == 1
    assert "Refused" in capsys.readouterr().out


def test_vault_cli_audit_never_prints_values(
    vault_cli: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret = "555-0100"
    monkeypatch.setattr(cli, "_read_secret", lambda _prompt: secret)
    assert cli.main(["vault", "add", "phone", "--public"]) == 0
    capsys.readouterr()

    from fifi.core.vault import PiiVault

    vault = PiiVault(
        vault_cli / "vault.json",
        _XorCipher(),
        audit_path=vault_cli / "vault.audit.jsonl",
    )
    vault.unlock()
    assert vault.resolve("phone") == secret

    assert cli.main(["vault", "audit"]) == 0
    audit = capsys.readouterr().out
    assert "phone" in audit
    assert secret not in audit


def test_session_consent_asks_once_and_caches() -> None:
    asked: list[str] = []

    def prompt(key: str, _label: str) -> bool:
        asked.append(key)
        return True

    consent = SessionConsent(prompt)
    assert consent("email", "Work email") is True
    assert consent("email", "Work email") is True
    assert asked == ["email"]


def test_session_consent_caches_denials() -> None:
    asked: list[str] = []

    def prompt(key: str, _label: str) -> bool:
        asked.append(key)
        return False

    consent = SessionConsent(prompt)
    assert consent("phone", "") is False
    assert consent("phone", "") is False
    assert asked == ["phone"]
    consent.clear()
    assert consent("phone", "") is False
    assert asked == ["phone", "phone"]
