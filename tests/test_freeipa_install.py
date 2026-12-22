"""deploy/freeipa/rrm-ipa-install against fake ipa/certmonger/systemctl: files, IPA calls, idempotence, and a unit rrm can really parse."""
from __future__ import annotations

import os
import re
import shlex
import subprocess
from pathlib import Path

import pytest

from rrm.cli import build_parser

SCRIPT = Path(__file__).resolve().parent.parent / "deploy" / "freeipa" / "rrm-ipa-install"
FAKE = '#!/bin/sh\necho "$(basename "$0") $*" >> "$FAKE_LOG"\n'
# lookups (`ipa *-show`, getent, getcert) fail until the flag file exists, i.e. "not there yet"; everything else logs and succeeds
LOOKUP = 'case "$(basename "$0") $1" in *-show|"getent "*|"getcert "*) [ -e "$FAKE_LOG.exists" ] || exit 2;; esac\n'


@pytest.fixture
def env(tmp_path):
    root, bin_, log = tmp_path / "root", tmp_path / "bin", tmp_path / "calls.log"
    (root / "etc/ipa").mkdir(parents=True)
    (root / "etc/ipa/default.conf").write_text("[global]\nhost = rrm.example.test\nserver = ipa1.example.test\nbasedn = dc=example,dc=test\nrealm = EXAMPLE.TEST\n")
    (root / "etc/ipa/ca.crt").write_text("x")
    bin_.mkdir()
    for n in ("ipa", "ipa-getcert", "systemctl", "useradd", "firewall-cmd", "chgrp", "klist", "getent", "getcert", "hostname"):
        f = bin_ / n
        f.write_text(FAKE + (LOOKUP if n in ("ipa", "getent", "getcert") else "echo rrm.example.test\n" if n == "hostname" else ""))
        f.chmod(0o755)
    e = {**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}", "FAKE_LOG": str(log)}

    def run(*args, check=True):
        log.write_text("") if not log.exists() else None
        r = subprocess.run(["sh", str(SCRIPT), "--root", str(root), "--rrm-bin", "/opt/rrm/bin/rrm", *args], env=e, capture_output=True, text=True)
        assert not check or r.returncode == 0, r.stdout + r.stderr
        return r

    run.root, run.log = root, log
    return run


def calls(env):
    return env.log.read_text().splitlines()


def test_install_writes_a_unit_rrm_accepts_and_calls_ipa(env):
    env("--admin-user", "alice", "--admin-user", "bob", "--firewall")
    c = calls(env)
    assert "ipa group-add rrm-admins --desc rrm admins" in c and "ipa group-add rrm-viewers --desc rrm viewers" in c
    assert "ipa group-add-member rrm-admins --users=alice" in c and "ipa group-add-member rrm-admins --users=bob" in c
    assert "ipa service-add HTTP/rrm.example.test" in c
    req = next(x for x in c if x.startswith("ipa-getcert request"))
    assert "-K HTTP/rrm.example.test" in req and "-D rrm.example.test" in req and "-f /etc/rrm/tls/server.crt" in req and "-o rrm" in req
    assert "try-restart rrm-web.service" in req
    assert "firewall-cmd --permanent --add-port=9443/tcp" in c and "systemctl enable rrm-web.service" in c and "systemctl restart rrm-web.service" in c and any(x.startswith("useradd") for x in c)
    # key directory must be reachable by the service user
    assert "chgrp rrm " + str(env.root / "etc/rrm/tls") in c

    unit = (env.root / "etc/systemd/system/rrm-web.service").read_text()
    exec_line = re.search(r"^ExecStart=(.*?)^StateDirectory", unit, re.S | re.M).group(1).replace("\\\n", " ")
    argv = shlex.split(exec_line)
    assert argv[0] == "/opt/rrm/bin/rrm"
    a = build_parser().parse_args(argv[1:])  # every option name and value is one rrm knows
    assert (a.port, a.tls_cert, a.tls_key, a.ldap_url) == (9443, "/etc/rrm/tls/server.crt", "/etc/rrm/tls/server.key", "ldaps://ipa1.example.test")
    assert a.ldap_user_dn == "uid={user},cn=users,cn=accounts,dc=example,dc=test" and a.ldap_ca_file == "/etc/ipa/ca.crt"
    assert a.ldap_role_map == ("cn=rrm-admins,cn=groups,cn=accounts,dc=example,dc=test=admin;"
                               "cn=rrm-approvers,cn=groups,cn=accounts,dc=example,dc=test=approver;"
                               "cn=rrm-viewers,cn=groups,cn=accounts,dc=example,dc=test=viewer")
    assert a.public_url == "https://rrm.example.test:9443" and a.admin_user == "rrm-admin"
    envf = env.root / "etc/rrm/rrm.env"
    assert re.fullmatch(r"RRM_ADMIN_PASSWORD=[0-9a-f]{48}\n", envf.read_text()) and envf.stat().st_mode & 0o777 == 0o600


def test_second_run_keeps_the_password_and_does_not_recreate_what_exists(env):
    env()
    pw = (env.root / "etc/rrm/rrm.env").read_text()
    Path(str(env.log) + ".exists").write_text("")  # now every lookup says "exists"
    env.log.write_text("")
    r = env()
    assert (env.root / "etc/rrm/rrm.env").read_text() == pw
    c = calls(env)
    assert not any(x.startswith(("ipa group-add ", "ipa service-add", "ipa-getcert request", "useradd")) for x in c) and "exists" in r.stdout


def test_dry_run_changes_nothing_and_shows_the_plan(env):
    r = env("--dry-run", "--port", "9443")
    assert "+ ipa group-add rrm-admins" in r.stdout and "https://rrm.example.test:9443" in r.stdout
    assert not (env.root / "etc/rrm").exists() and not (env.root / "etc/systemd").exists()
    assert not any(x.startswith(("ipa ", "ipa-getcert", "systemctl", "useradd")) for x in calls(env)) if env.log.exists() else True


@pytest.mark.parametrize("args,msg", [(["--skip-ipa"], "--tls-cert"), (["--tls-cert", "a"], "go together"), (["--port", "x"], "--port")])
def test_bad_options_are_refused(env, args, msg):
    r = env(*args, check=False)
    assert r.returncode != 0 and msg in r.stderr


def test_unenrolled_host_is_refused(env):
    (env.root / "etc/ipa/default.conf").unlink()
    r = env(check=False)
    assert r.returncode != 0 and "ipa-client-install" in r.stderr


def test_skip_ipa_uses_given_certificate_and_makes_no_ipa_calls(env):
    env("--skip-ipa", "--tls-cert", "/c.pem", "--tls-key", "/k.pem")
    assert "--tls-cert /c.pem --tls-key /k.pem" in (env.root / "etc/systemd/system/rrm-web.service").read_text()
    assert not any(x.startswith(("ipa", "ipa-getcert")) for x in calls(env))
