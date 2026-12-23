from __future__ import annotations

import secrets
import sqlite3
from pathlib import Path

import pytest

from rrm.web.db import WebDB
from rrm.web.secretbox import SecretBox, SecretBoxError, load_box

@pytest.fixture
def project() -> dict:
    return {"slug": "p", "forge": "github", "repo": "a/b", "token": secrets.token_hex(16),
            "webhook_secret": secrets.token_hex(16), "llm": {"provider": "openai", "api_key": secrets.token_hex(16)}}


def raw_row(path: Path) -> tuple[str, str, str]:
    c = sqlite3.connect(path)
    try:
        return c.execute("SELECT token, webhook_secret, llm_json FROM projects").fetchone()
    finally:
        c.close()


def test_roundtrip_unique_nonce_and_tamper_detection() -> None:
    box = SecretBox(secrets.token_bytes(32))
    a, b = box.seal("héllo " * 40), box.seal("héllo " * 40)
    assert a != b and a.startswith("enc1:") and box.open(a) == box.open(b) == "héllo " * 40
    assert box.seal("") == "" and box.open("plain") == "plain"  # empty and legacy values pass through
    assert box.seal(a) == a  # never double-encrypted
    tampered = a[:-4] + ("AAAA" if not a.endswith("AAAA") else "BBBB")
    with pytest.raises(SecretBoxError):
        box.open(tampered)
    with pytest.raises(SecretBoxError):
        SecretBox(secrets.token_bytes(32)).open(a)
    with pytest.raises(SecretBoxError):
        SecretBox(b"short")


def test_projects_are_encrypted_on_disk_but_plain_in_the_api(tmp_path: Path, project: dict) -> None:
    db = WebDB(tmp_path / "web.db", SecretBox(secrets.token_bytes(32)))
    pid = db.save_project(project)
    token, secret, llm = raw_row(tmp_path / "web.db")
    assert token.startswith("enc1:") and secret.startswith("enc1:")
    assert project["token"] not in token and project["llm"]["api_key"] not in llm and project["webhook_secret"] not in secret
    p = db.get_project(pid)
    assert (p["token"], p["webhook_secret"], p["llm"]["api_key"]) == (project["token"], project["webhook_secret"], project["llm"]["api_key"])
    db.save_project({"name": "renamed"}, pid)  # empty secrets keep the stored (decrypted then resealed) values
    assert db.get_project(pid)["token"] == project["token"]
    assert not raw_row(tmp_path / "web.db")[0].endswith(project["token"])
    db.close()


def test_legacy_plaintext_database_is_encrypted_on_open(tmp_path: Path, project: dict) -> None:
    plain = WebDB(tmp_path / "web.db")
    pid = plain.save_project(project)
    assert raw_row(tmp_path / "web.db")[0] == project["token"]
    plain.close()
    db = WebDB(tmp_path / "web.db", SecretBox(secrets.token_bytes(32)))
    assert raw_row(tmp_path / "web.db")[0].startswith("enc1:") and project["llm"]["api_key"] not in raw_row(tmp_path / "web.db")[2]
    assert db.get_project(pid)["llm"]["api_key"] == project["llm"]["api_key"]
    db.close()


def test_load_box_uses_env_then_creates_a_private_key_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RRM_SECRET_KEY", raising=False)
    sealed = load_box(tmp_path).seal("x")
    key_file = tmp_path / "secret.key"
    assert key_file.stat().st_mode & 0o777 == 0o600
    assert load_box(tmp_path).open(sealed) == "x"  # stable across restarts
    monkeypatch.setenv("RRM_SECRET_KEY", secrets.token_hex(32))
    with pytest.raises(SecretBoxError):
        load_box(tmp_path).open(sealed)


def test_rotate_key_reencrypts_everything_and_swaps_key_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, project: dict) -> None:
    from rrm.web.rotate import rotate

    channel_secret = secrets.token_hex(16)
    monkeypatch.delenv("RRM_SECRET_KEY", raising=False)
    db = WebDB(tmp_path / "web.db", load_box(tmp_path))
    pid = db.save_project(project)
    cid = db.save_channel({"name": "n", "kind": "webhook", "target": "https://h/x", "events": ["job_failed"],
                           "project_id": None, "enabled": True, "secret": channel_secret})
    old_key = (tmp_path / "secret.key").read_text()
    before = raw_row(tmp_path / "web.db")
    db.close()

    count, new_key = rotate(tmp_path)
    assert count >= 5 and new_key != old_key
    assert (tmp_path / "secret.key").read_text() == new_key and (tmp_path / "secret.key.prev").read_text() == old_key
    assert raw_row(tmp_path / "web.db") != before
    db = WebDB(tmp_path / "web.db", load_box(tmp_path))  # reopened with the new key file
    p = db.get_project(pid)
    assert (p["token"], p["webhook_secret"], p["llm"]["api_key"]) == (project["token"], project["webhook_secret"], project["llm"]["api_key"])
    assert [(c["target"], c["secret"]) for c in db.list_channels()] == [("https://h/x", channel_secret)]
    # a wrong key aborts without touching anything
    with pytest.raises(SecretBoxError):
        db.box = SecretBox(secrets.token_bytes(32))
        db.rotate_key(SecretBox(secrets.token_bytes(32)))
    db.box = load_box(tmp_path)
    assert db.get_project(pid)["token"] == project["token"]
    db.close()
