from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from rrm.web.db import WebDB
from rrm.web.secretbox import SecretBox, SecretBoxError, load_box

KEY = b"0123456789abcdef0123456789abcdef"
PROJECT = {"slug": "p", "forge": "github", "repo": "a/b", "token": "ghp_secret_token",
           "webhook_secret": "hook-secret-1", "llm": {"provider": "openai", "api_key": "sk-secret"}}


def raw_row(path: Path) -> tuple[str, str, str]:
    c = sqlite3.connect(path)
    try:
        return c.execute("SELECT token, webhook_secret, llm_json FROM projects").fetchone()
    finally:
        c.close()


def test_roundtrip_unique_nonce_and_tamper_detection() -> None:
    box = SecretBox(KEY)
    a, b = box.seal("héllo " * 40), box.seal("héllo " * 40)
    assert a != b and a.startswith("enc1:") and box.open(a) == box.open(b) == "héllo " * 40
    assert box.seal("") == "" and box.open("plain") == "plain"  # empty and legacy values pass through
    assert box.seal(a) == a  # never double-encrypted
    tampered = a[:-4] + ("AAAA" if not a.endswith("AAAA") else "BBBB")
    with pytest.raises(SecretBoxError):
        box.open(tampered)
    with pytest.raises(SecretBoxError):
        SecretBox(b"another-key-another-key-another!").open(a)
    with pytest.raises(SecretBoxError):
        SecretBox(b"short")


def test_projects_are_encrypted_on_disk_but_plain_in_the_api(tmp_path: Path) -> None:
    db = WebDB(tmp_path / "web.db", SecretBox(KEY))
    pid = db.save_project(PROJECT)
    token, secret, llm = raw_row(tmp_path / "web.db")
    assert token.startswith("enc1:") and secret.startswith("enc1:")
    assert "ghp_secret_token" not in token and "sk-secret" not in llm and "hook-secret-1" not in secret
    p = db.get_project(pid)
    assert (p["token"], p["webhook_secret"], p["llm"]["api_key"]) == ("ghp_secret_token", "hook-secret-1", "sk-secret")
    db.save_project({"name": "renamed"}, pid)  # empty secrets keep the stored (decrypted then resealed) values
    assert db.get_project(pid)["token"] == "ghp_secret_token"
    assert not raw_row(tmp_path / "web.db")[0].endswith("ghp_secret_token")
    db.close()


def test_legacy_plaintext_database_is_encrypted_on_open(tmp_path: Path) -> None:
    plain = WebDB(tmp_path / "web.db")
    pid = plain.save_project(PROJECT)
    assert raw_row(tmp_path / "web.db")[0] == "ghp_secret_token"
    plain.close()
    db = WebDB(tmp_path / "web.db", SecretBox(KEY))
    assert raw_row(tmp_path / "web.db")[0].startswith("enc1:") and "sk-secret" not in raw_row(tmp_path / "web.db")[2]
    assert db.get_project(pid)["llm"]["api_key"] == "sk-secret"
    db.close()


def test_load_box_uses_env_then_creates_a_private_key_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RRM_SECRET_KEY", raising=False)
    sealed = load_box(tmp_path).seal("x")
    key_file = tmp_path / "secret.key"
    assert key_file.stat().st_mode & 0o777 == 0o600
    assert load_box(tmp_path).open(sealed) == "x"  # stable across restarts
    monkeypatch.setenv("RRM_SECRET_KEY", "an-environment-provided-key")
    with pytest.raises(SecretBoxError):
        load_box(tmp_path).open(sealed)
