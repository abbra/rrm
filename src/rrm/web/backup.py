"""Consistent backup and restore of a whole data directory (web.db, secret.key, per-project memory)."""

from __future__ import annotations

import os
import shlex
import sqlite3
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path


def backup(data_dir: str | Path, out: str | Path) -> int:
    """Write a .tar.gz of `data_dir`; SQLite files go through the online backup API so a running server is fine.

    The archive contains secret.key and every token, so it is created 0600. Returns the number of files.
    """
    root, out = Path(data_dir).resolve(), Path(out)
    n = 0
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # never overwrite an existing backup
    with os.fdopen(fd, "wb") as fh, tarfile.open(fileobj=fh, mode="w:gz") as tar, tempfile.TemporaryDirectory() as tmp:
        for path in sorted(root.rglob("*")):
            if not path.is_file() or path.is_symlink() or path.suffix in (".db-wal", ".db-shm", ".db-journal") \
                    or path.resolve() == out.resolve():
                continue
            src = path
            if path.suffix == ".db":
                src = Path(tmp) / f"{n}.db"
                with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as a, sqlite3.connect(src) as b:
                    a.backup(b)
            tar.add(src, arcname=str(path.relative_to(root)))
            n += 1
    return n


def scheduled(data_dir: str | Path, dest: str | Path, *, every_hours: float, keep: int) -> Path | None:
    """Write a timestamped backup into `dest` unless the newest one is younger than `every_hours`; then prune to the
    newest `keep`. Returns the new archive, or None when nothing was due."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True, mode=0o700)
    if dest.resolve().is_relative_to(Path(data_dir).resolve()):
        raise ValueError("backup directory must be outside the data directory")
    found = sorted(dest.glob("rrm-backup-*.tar.gz"))  # timestamped names sort chronologically
    if found and time.time() - found[-1].stat().st_mtime < every_hours * 3600:
        return None
    out = dest / time.strftime("rrm-backup-%Y%m%dT%H%M%SZ.tar.gz", time.gmtime())
    backup(data_dir, out)
    for old in sorted(dest.glob("rrm-backup-*.tar.gz"))[:-keep]:
        old.unlink()
    return out


def verify(archive: str | Path) -> int:
    """Check that an archive is a usable backup: safe members, web.db present, every SQLite file passes
    `PRAGMA integrity_check`. Returns the number of files; raises ValueError otherwise."""
    n, names = 0, set()
    with tarfile.open(archive, "r:gz") as tar, tempfile.TemporaryDirectory() as tmp:
        for m in tar.getmembers():
            if not m.isfile() or m.name.startswith(("/", "..")) or ".." in Path(m.name).parts:
                raise ValueError(f"unsafe entry in archive: {m.name!r}")
            names.add(m.name)
            n += 1
            if m.name.endswith(".db"):
                path = Path(tmp) / f"{n}.db"
                data = tar.extractfile(m)
                assert data is not None
                path.write_bytes(data.read())
                try:
                    with sqlite3.connect(path) as db:
                        result = db.execute("PRAGMA integrity_check").fetchone()[0]
                except sqlite3.DatabaseError as exc:
                    raise ValueError(f"{m.name} is not a readable database: {exc}") from None
                if result != "ok":
                    raise ValueError(f"{m.name} failed the integrity check: {result}")
    if "web.db" not in names:  # secret.key may legitimately be absent when the key comes from $RRM_SECRET_KEY
        raise ValueError("archive has no web.db")
    return n


def upload(archive: str | Path, command: str, timeout: float = 600) -> None:
    """Run the operator's off-site copy command (`{file}` is replaced by the archive path), e.g.
    `rclone copy {file} remote:rrm` or `aws s3 cp {file} s3://bucket/`. No shell is involved."""
    argv = [a.replace("{file}", str(archive)) for a in shlex.split(command)]
    done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)  # noqa: S603
    if done.returncode:
        raise RuntimeError(f"upload command exited {done.returncode}: {(done.stderr or done.stdout).strip()[-300:]}")


def restore(archive: str | Path, data_dir: str | Path, *, force: bool = False) -> int:
    """Unpack a backup into `data_dir`. Refuses a directory that already holds a web.db unless `force`."""
    verify(archive)  # never start overwriting from a damaged archive
    root = Path(data_dir)
    if (root / "web.db").exists() and not force:
        raise ValueError(f"{root}/web.db already exists; stop the server and pass --force to overwrite")
    root.mkdir(parents=True, exist_ok=True)
    n = 0
    with tarfile.open(archive, "r:gz") as tar:
        for m in tar.getmembers():
            dest = (root / m.name).resolve()
            if not m.isfile() or not dest.is_relative_to(root.resolve()):
                raise ValueError(f"unsafe entry in archive: {m.name!r}")
        for m in tar.getmembers():
            dest = root / m.name
            dest.parent.mkdir(parents=True, exist_ok=True)
            for ext in ("-wal", "-shm"):  # stale journals would corrupt the restored file
                Path(f"{dest}{ext}").unlink(missing_ok=True)
            data = tar.extractfile(m)
            assert data is not None
            fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(data.read())
            n += 1
    return n
