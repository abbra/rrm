"""Rules of the account, two-factor and invitation states that the API tests do not reach."""

from __future__ import annotations

import secrets
import time
from pathlib import Path

import pytest

from rrm.web import accounts, scim, totp
from rrm.web.db import WebDB
from rrm.web.typestate import NotFound, WrongState

PASSWORD = secrets.token_urlsafe(16)


@pytest.fixture
def db(tmp_path: Path) -> WebDB:
    db = WebDB(tmp_path / "web.db")
    accounts.create(db, "admin", PASSWORD)
    return db


def code(secret: str, ahead: int = 0) -> str:
    return totp.code_at(secret, int(time.time() // totp.STEP) + ahead)


def test_a_deactivated_admin_does_not_count_as_the_remaining_one(db: WebDB) -> None:
    gone = accounts.provision(db, "gone", "admin", active=False, external_id="")
    for change in (lambda a: a.set_role("viewer"), lambda a: a.delete(), lambda a: a.deactivate()):
        with pytest.raises(ValueError, match="last admin"):
            change(accounts.load(db, 1, accounts.Active))
    accounts.load(db, gone, accounts.Deactivated).activate()
    accounts.load(db, 1).set_role("viewer")
    assert accounts.load(db, 1).row["role"] == "viewer"


def test_a_change_decided_on_an_old_state_is_refused(db: WebDB) -> None:
    uid = accounts.create(db, "bob", PASSWORD, "viewer")
    seen = accounts.load(db, uid, accounts.Active)
    accounts.load(db, uid, accounts.Active).deactivate()
    with pytest.raises(WrongState):
        seen.set_password(PASSWORD + "x")
    assert db.check_login("bob", PASSWORD) is None


def test_scim_changes_everything_or_nothing(db: WebDB) -> None:
    users = scim.Users(db)
    uid = users.create({"userName": "carol", "active": False, "externalId": "x1"}, "")["id"]
    assert accounts.load(db, int(uid), accounts.Deactivated)
    with pytest.raises(scim.ScimError) as err:
        users.replace(uid, {"userName": "admin", "active": True, "externalId": "x2"}, "")
    assert err.value.status == 409
    now = users.get(uid, "")
    assert (now["userName"], now["active"], now["externalId"]) == ("carol", False, "x1")
    assert users.replace(uid, {"userName": "caz", "active": True, "externalId": "x2"}, "")["userName"] == "caz"


def test_an_identity_provider_account_has_no_password(db: WebDB) -> None:
    user = accounts.sso(db, "oidc|1", "dan", "viewer")
    for guess in ("", "\0", "scrypt$00$00", accounts.NO_PASSWORD):
        assert db.check_login(user["username"], guess) is None
    assert accounts.sso(db, "oidc|1", "renamed" * 20, "admin")["role"] == "viewer"  # found by its subject, role not synced


def test_two_factor_is_on_only_with_a_proven_secret_and_its_codes(db: WebDB) -> None:
    def factor() -> accounts.TwoFactor:
        return accounts.two_factor(db, accounts.load(db, 1).row)

    off = factor()
    assert isinstance(off, accounts.Off)
    first, old = off.begin()
    enrolling, secret = first.begin()  # starting again replaces the secret
    assert enrolling.finish(code(old)) is None and isinstance(factor(), accounts.Enrolling)
    codes = enrolling.finish(code(secret))
    assert codes and factor().recovery_left() == len(codes)
    on = factor()
    assert isinstance(on, accounts.On)
    assert [on.check(code(secret)), on.check(codes[0]), on.check(codes[0])] == [False, True, False]  # each code works once
    with pytest.raises(WrongState):
        off.begin()  # a second tab cannot replace a secret that is in use
    on.disable()
    assert factor().recovery_left() == 0
    with pytest.raises(WrongState):
        on.check(codes[1])


def test_an_opened_invitation_ends_with_its_creators_role(db: WebDB) -> None:
    pid = db.save_project({"slug": "demo", "forge": "github", "repo": "a/b"}, None)
    boss = accounts.create(db, "boss", PASSWORD)
    invite = accounts.find_invite(db, accounts.create_invite(db, pid, boss, "viewer", 1, 7))
    accounts.load(db, boss).set_role("viewer")  # after the page with the invitation was opened
    with pytest.raises(NotFound):
        invite.accept("eve", PASSWORD)
    assert db.one("SELECT 1 FROM users WHERE username='eve'") is None
