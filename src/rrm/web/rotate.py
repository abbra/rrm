"""Offline secret-key rotation: re-encrypt web.db under a fresh key (stop the server first)."""

from __future__ import annotations

import os
import secrets
from pathlib import Path

from .db import WebDB
from .secretbox import KEY_FILE, SecretBox, load_box


def rotate(root: str | Path) -> tuple[int, str]:
    """Returns (values re-encrypted, new key). With $RRM_SECRET_KEY set the caller must switch to the printed
    key; otherwise secret.key is replaced and the old key is kept as secret.key.prev (delete it once verified)."""
    root = Path(root)
    new_key = secrets.token_urlsafe(48)
    db = WebDB(root / "web.db", load_box(root))
    try:
        n = db.rotate_key(SecretBox(new_key.encode()))
    finally:
        db.close()
    if not os.environ.get("RRM_SECRET_KEY"):
        path = root / KEY_FILE
        os.replace(path, root / (KEY_FILE + ".prev"))  # same dir, so atomic and keeps 0600
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(new_key)
    return n, new_key
