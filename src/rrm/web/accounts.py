"""People's access: accounts, their second factor, and the invitations that create them, one class per state.

    active <--activate/deactivate--> deactivated        two-factor: off --begin--> enrolling --finish--> on

At least one active admin always remains. An `Invite` object exists only for an invitation that still works; one that is
used up, expired, revoked or whose creator no longer administers the project is simply not found.
"""
from __future__ import annotations

import re
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Self, TypeVar

from . import totp
from .db import ACCOUNT_ROLES, ROLES, WebDB, _token_hash, hash_password, now_iso
from .typestate import NotFound, Row, Stored, WrongState

NO_PASSWORD = "scrypt$00$00"  # matches no password
RECOVERY_CODES = 10


class NameTaken(ValueError):
    def __init__(self, username: str) -> None:
        super().__init__(f"user {username!r} already exists")


def _check_role(role: str) -> None:
    if role not in ACCOUNT_ROLES:
        raise ValueError(f"role must be one of {', '.join(ACCOUNT_ROLES)}")


def _check_name(username: str) -> None:
    if not username or len(username) > 64:
        raise ValueError("username must be 1-64 characters")


def _check_password(password: str) -> None:
    if len(password) < 8:
        raise ValueError("password must be at least 8 characters")


# ---- accounts -----------------------------------------------------------------------
class Account(Stored):
    table, what = "users", "user"

    @staticmethod
    def _state(row: Row) -> str:
        return "active" if row["active"] else "deactivated"

    def _change(self, **columns: Any) -> Self:
        with self._current():
            return type(self)(self.db, self._write(**columns))

    def _keep_an_admin(self, row: Row, change: str) -> None:
        if row["role"] == "admin" and row["active"] and not self.db.one(
                "SELECT 1 FROM users WHERE role='admin' AND active=1 AND id!=?", (self.id,)):
            raise ValueError(f"cannot {change} the last admin")

    def set_role(self, role: str) -> Self:
        _check_role(role)
        with self._current() as row:
            if role != "admin":
                self._keep_an_admin(row, "demote")
            return self._change(role=role)

    def rename(self, username: str) -> Self:
        _check_name(username)
        try:
            return self._change(username=username)
        except sqlite3.IntegrityError:
            raise NameTaken(username) from None

    def set_external_id(self, external_id: str) -> Self:
        return self._change(external_id=external_id[:128])

    def delete(self) -> None:
        with self._current() as row:
            self._keep_an_admin(row, "delete")
            self.db.x("DELETE FROM users WHERE id=?", (self.id,))


class Active(Account):
    status = "active"

    def deactivate(self) -> Deactivated:
        """At once: sessions go, and API tokens only work for active accounts."""
        with self._current() as row:
            self._keep_an_admin(row, "deactivate")
            self.db.x("DELETE FROM sessions WHERE user_id=?", (self.id,))
            return Deactivated(self.db, self._write(active=0))

    def set_password(self, password: str) -> Self:
        """Signs the account out everywhere."""
        _check_password(password)
        pw_hash = hash_password(password)  # slow on purpose, so not inside the transaction
        with self._current():
            self.db.x("DELETE FROM sessions WHERE user_id=?", (self.id,))
            return self._change(pw_hash=pw_hash)


class Deactivated(Account):
    status = "deactivated"

    def activate(self) -> Active:
        with self._current():
            return Active(self.db, self._write(active=1))


A = TypeVar("A", bound=Account)


def _account(db: WebDB, row: Row) -> Account:
    return (Active if row["active"] else Deactivated)(db, row)


def load(db: WebDB, user_id: int, state: type[A] = Account) -> A:  # type: ignore[assignment]
    """The account, which must be in `state` when one is given."""
    row = db.one("SELECT * FROM users WHERE id=?", (user_id,))
    if not row:
        raise NotFound("user not found")
    account = _account(db, row)
    if not isinstance(account, state):
        raise WrongState(f"user is {account.status}")
    return account


def _insert(db: WebDB, username: str, pw_hash: str, role: str, **more: Any) -> int:
    row = {"username": username, "pw_hash": pw_hash, "created_at": now_iso(), "role": role, **more}
    try:
        return db.x(f"INSERT INTO users({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values())).lastrowid  # type: ignore[return-value]
    except sqlite3.IntegrityError:
        raise NameTaken(username) from None


def create(db: WebDB, username: str, password: str, role: str = "admin") -> int:
    username = username.strip()
    _check_role(role)
    _check_name(username)
    _check_password(password)
    return _insert(db, username, hash_password(password), role)


def provision(db: WebDB, username: str, role: str, *, active: bool, external_id: str) -> int:
    """An account from an identity provider (SCIM). It has no password; the first single sign-on adopts it."""
    _check_role(role)
    _check_name(username)
    return _insert(db, username, NO_PASSWORD, role, provisioned=1, active=int(active), external_id=external_id[:128])


def sso(db: WebDB, subject: str, username: str, role: str, sync_role: bool = False) -> Row:
    """The account linked to this issuer|subject, created on first sign-in. A local account is never taken over.
    With `sync_role` the issuer's group mapping decides the role at every sign-in, even of the last admin."""
    username = username.strip()
    with db.tx():
        u = db.one("SELECT * FROM users WHERE sso=?", (subject,)) or db.one(
            "SELECT * FROM users WHERE username=? AND provisioned=1 AND sso=''", (username,))
        if not u:
            _check_role(role)
            _check_name(username)
            try:
                return load(db, _insert(db, username, NO_PASSWORD, role, sso=subject)).row
            except NameTaken:
                raise ValueError(f"a local user named {username!r} already exists; ask an administrator") from None
        account = _account(db, u)
        if not isinstance(account, Active):
            raise ValueError("this account is deactivated")
        return account._change(sso=subject, role=role if sync_role else u["role"]).row


# ---- second factor ------------------------------------------------------------------
class TwoFactor(Stored):
    table, what = "users", "two-factor authentication"

    @staticmethod
    def _state(row: Row) -> str:
        return "on" if row["totp_secret"] else "enrolling" if row["totp_pending"] else "off"

    def recovery_left(self) -> int:
        return self.db.one("SELECT COUNT(*) n FROM recovery_codes WHERE user_id=?", (self.id,))["n"]  # type: ignore[index]

    def disable(self) -> Off:
        with self._current():
            self.db.x("DELETE FROM recovery_codes WHERE user_id=?", (self.id,))
            return Off(self.db, self._write(totp_secret="", totp_pending="", totp_last=0))

    def _new_codes(self) -> list[str]:
        """Replace the single-use recovery codes; the plain codes are returned once and never stored."""
        codes = [f"{secrets.token_hex(3)}-{secrets.token_hex(3)}" for _ in range(RECOVERY_CODES)]
        self.db.x("DELETE FROM recovery_codes WHERE user_id=?", (self.id,))
        for code in codes:
            self.db.x("INSERT INTO recovery_codes(code_hash, user_id) VALUES (?,?)", (_recovery_hash(code), self.id))
        return codes


class Off(TwoFactor):
    status = "off"

    def begin(self) -> tuple[Enrolling, str]:
        """A new secret for the authenticator app. It counts only once a code proves the app has it."""
        secret = totp.new_secret()
        with self._current("off", "enrolling"):
            return Enrolling(self.db, self._write(totp_pending=self.db._seal(secret))), secret


class Enrolling(Off):  # may begin again
    status = "enrolling"

    def finish(self, code: str) -> list[str] | None:
        """Switch it on and return the recovery codes, or None when the code is wrong."""
        with self._current() as row:
            secret = self.db._open(row["totp_pending"])
            step = totp.verify(secret, code)
            if step is None:
                return None
            self._write(totp_secret=self.db._seal(secret), totp_pending="", totp_last=step)
            return self._new_codes()


class On(TwoFactor):
    status = "on"

    def check(self, code: str) -> bool:
        """Verify a sign-in code and burn it, so it cannot be replayed."""
        with self._current() as row:
            if not re.fullmatch(r"\s*\d{3}\s?\d{3}\s*", code):  # not shaped like an authenticator code: try a recovery code
                return self.db.x("DELETE FROM recovery_codes WHERE user_id=? AND code_hash=?", (self.id, _recovery_hash(code))).rowcount > 0
            step = totp.verify(self.db._open(row["totp_secret"]), code, row["totp_last"])
            if step is None:
                return False
            self._write(totp_last=step)
            return True

    def new_recovery_codes(self) -> list[str]:
        with self._current():
            return self._new_codes()


def _recovery_hash(code: str) -> str:
    return _token_hash(code.strip().lower().replace("-", "").replace(" ", ""))  # high entropy, so a plain hash is enough


def two_factor(db: WebDB, user: Row) -> Off | Enrolling | On:
    states: dict[str, type[Off] | type[Enrolling] | type[On]] = {"off": Off, "enrolling": Enrolling, "on": On}
    return states[TwoFactor._state(user)](db, user)


# ---- invitations --------------------------------------------------------------------
class Invite(Stored):
    """A sign-up invitation that still works."""

    table, what = "invites", "invitation"

    def _use(self) -> None:
        """Count one use inside the caller's transaction."""
        if not _open_invites(self.db, "i.id", self.id):
            raise NotFound("this invitation is invalid, expired or already used")
        self.db.x("UPDATE invites SET uses=uses+1 WHERE id=?", (self.id,))

    def _admit(self, user_id: int) -> None:
        self.db.x("INSERT INTO project_members(project_id, user_id, role) VALUES (?,?,?) "
                  "ON CONFLICT(project_id, user_id) DO UPDATE SET role=excluded.role", (self.row["project_id"], user_id, self.row["role"]))

    def join(self, user_id: int) -> None:
        """Give an existing account the invitation's project role. An invitation that would add nothing is not used up."""
        with self.db.tx():
            own = load(self.db, user_id, Active).row["role"]
            have = max((own, self.db.member_roles(user_id).get(self.row["project_id"], "member")), key=ACCOUNT_ROLES.index)
            if ACCOUNT_ROLES.index(have) >= ACCOUNT_ROLES.index(self.row["role"]):
                raise ValueError("you already have this access to the project")
            self._use()
            self._admit(user_id)

    def accept(self, username: str, password: str) -> int:
        """Create a member account with the invitation's project role. Use count, account and role are saved together or not at all."""
        username = username.strip()
        # Chosen by an outsider and shown next to approvals and in the audit log: no look-alikes and no names rrm itself uses there.
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._@+-]{0,63}", username) or username.lower() in ("system", "worker", "webhook", "scim"):
            raise ValueError("username must be 1-64 letters, digits or . _ @ + -, start with a letter or digit, and not be a reserved name")
        _check_password(password)
        pw_hash = hash_password(password)
        with self.db.tx():
            self._use()
            if self.db.one("SELECT 1 FROM users WHERE username=? COLLATE NOCASE", (username,)):
                raise NameTaken(username)
            uid = _insert(self.db, username, pw_hash, "member")
            self._admit(uid)
        return uid


def _open_invites(db: WebDB, where: str, value: Any) -> list[Row]:
    """Invitations that still work: unexpired, uses left, and their creator still administers the project."""
    rows = db.q("SELECT i.id, i.project_id, i.role, i.max_uses, i.uses, i.created_at, i.expires_at, i.created_by, u.username AS creator, "
                "u.role AS creator_role, p.name AS project FROM invites i JOIN users u ON u.id = i.created_by JOIN projects p ON p.id = i.project_id "
                f"WHERE {where} = ? AND i.uses < i.max_uses AND i.expires_at > ? AND u.active = 1 ORDER BY i.id", (value, now_iso()))
    return [r for r in rows if "admin" in (r["creator_role"], db.member_roles(r["created_by"]).get(r["project_id"]))]


def invites(db: WebDB, project_id: int) -> list[Row]:
    return [{k: r[k] for k in ("id", "role", "max_uses", "uses", "created_at", "expires_at", "creator")}
            for r in _open_invites(db, "i.project_id", project_id)]


def find_invite(db: WebDB, token: str) -> Invite:
    for row in _open_invites(db, "i.token_hash", _token_hash(token)):
        return Invite(db, row)
    raise NotFound("this invitation is invalid, expired or already used")


def create_invite(db: WebDB, project_id: int, created_by: int, role: str, max_uses: int, days: int) -> str:
    """The token of a new sign-up invitation; only its hash is stored."""
    if role not in ROLES:
        raise ValueError(f"role must be one of {', '.join(ROLES)}")
    for name, v, top in (("max_uses", max_uses, 1000), ("days", days, 90)):
        if not isinstance(v, int) or isinstance(v, bool) or not 1 <= v <= top:
            raise ValueError(f"{name} must be a whole number from 1 to {top}")
    token = secrets.token_urlsafe(32)
    expires = (datetime.now(timezone.utc) + timedelta(days=days)).replace(microsecond=0).isoformat()
    with db.tx():
        db.x("DELETE FROM invites WHERE uses >= max_uses OR expires_at <= ?", (now_iso(),))
        db.x("INSERT INTO invites(token_hash, project_id, created_by, role, max_uses, created_at, expires_at) VALUES (?,?,?,?,?,?,?)",
             (_token_hash(token), project_id, created_by, role, max_uses, now_iso(), expires))
    return token


def revoke_invite(db: WebDB, project_id: int, invite_id: int) -> bool:
    """Also one that does not work at the moment: it would work again if its creator became an admin again."""
    return bool(db.x("DELETE FROM invites WHERE id=? AND project_id=?", (invite_id, project_id)).rowcount)
