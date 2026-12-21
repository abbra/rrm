"""Authenticated encryption for secrets stored in web.db (stdlib only).

Construction: HMAC-SHA256 in counter mode as the keystream (a PRF, so a sound stream cipher) with an
encrypt-then-MAC HMAC-SHA256 tag; sub-keys are derived from the master key. Values look like `enc1:<base64>`.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
from pathlib import Path

PREFIX = "enc1:"
KEY_FILE = "secret.key"


class SecretBoxError(ValueError):
    pass


def _sub(key: bytes, label: bytes) -> bytes:
    return hmac.new(key, label, hashlib.sha256).digest()


def _stream(key: bytes, nonce: bytes, n: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < n:
        out += hmac.new(key, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest()
        counter += 1
    return bytes(out[:n])


class SecretBox:
    def __init__(self, master: bytes) -> None:
        if len(master) < 16:
            raise SecretBoxError("secret key must be at least 16 bytes")
        self._enc, self._mac = _sub(master, b"rrm-enc"), _sub(master, b"rrm-mac")

    def seal(self, plain: str) -> str:
        if not plain or plain.startswith(PREFIX):
            return plain  # empty stays empty; never double-encrypt
        nonce = secrets.token_bytes(16)
        data = plain.encode()
        ct = bytes(a ^ b for a, b in zip(data, _stream(self._enc, nonce, len(data))))
        tag = hmac.new(self._mac, nonce + ct, hashlib.sha256).digest()
        return PREFIX + base64.urlsafe_b64encode(nonce + ct + tag).decode()

    def open(self, value: str) -> str:
        if not value.startswith(PREFIX):
            return value  # legacy plaintext
        try:
            raw = base64.urlsafe_b64decode(value[len(PREFIX):])
        except ValueError:
            raise SecretBoxError("corrupt secret") from None
        if len(raw) < 48:
            raise SecretBoxError("corrupt secret")
        nonce, ct, tag = raw[:16], raw[16:-32], raw[-32:]
        if not hmac.compare_digest(tag, hmac.new(self._mac, nonce + ct, hashlib.sha256).digest()):
            raise SecretBoxError("secret does not authenticate (wrong RRM_SECRET_KEY or tampered data)")
        return bytes(a ^ b for a, b in zip(ct, _stream(self._enc, nonce, len(ct)))).decode()


def load_box(root: Path) -> SecretBox:
    """Key from $RRM_SECRET_KEY, else <root>/secret.key (created 0600 on first use)."""
    env = os.environ.get("RRM_SECRET_KEY", "")
    if env:
        return SecretBox(env.encode())
    path = Path(root) / KEY_FILE
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_urlsafe(48))
    return SecretBox(path.read_text().strip().encode())
