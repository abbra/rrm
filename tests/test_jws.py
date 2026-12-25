"""Signature checks for single sign-on, with keys and signatures made by openssl."""
from __future__ import annotations

import base64
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from rrm.web import jws
from rrm.web.oidc import OIDC, OIDCError

if not shutil.which("openssl"):
    pytest.skip("openssl not installed", allow_module_level=True)

COORDINATE = {"P-256": 32, "P-384": 48, "P-521": 66, "secp256k1": 32}


def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def openssl(*args: str) -> bytes:
    return subprocess.run(["openssl", *args], capture_output=True, check=True).stdout


def make_key(tmp: Path, alg: str) -> tuple[str, dict[str, Any]]:
    """A new private key (its path) and the public half as the issuer would publish it."""
    path = str(tmp / f"{alg}.pem")
    curve = {"ES256": "P-256", "ES384": "P-384", "ES512": "P-521", "ES256K": "secp256k1"}.get(alg)
    kind = "Ed25519" if alg == "EdDSA" else alg
    if curve:
        openssl("genpkey", "-algorithm", "EC", "-pkeyopt", f"ec_paramgen_curve:{curve}", "-out", path)
    elif alg[:2] in ("RS", "PS"):
        openssl("genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", path)
    else:
        try:
            openssl("genpkey", "-algorithm", kind, "-out", path)
        except subprocess.CalledProcessError:
            if not alg.startswith("ML-DSA"):
                raise
            pytest.skip("this openssl has no ML-DSA (needs 3.5)")
    der = openssl("pkey", "-in", path, "-pubout", "-outform", "DER")  # the raw key is at its end
    if curve:
        size = COORDINATE[curve]
        return path, {"kty": "EC", "crv": curve, "x": b64(der[-2 * size:-size]), "y": b64(der[-size:])}
    if alg[:2] in ("RS", "PS"):
        n = openssl("rsa", "-in", path, "-noout", "-modulus").decode().strip().split("=")[1]
        return path, {"kty": "RSA", "n": b64(bytes.fromhex(n)), "e": "AQAB"}
    if alg.startswith("ML-DSA"):
        return path, {"kty": "AKP", "alg": alg, "pub": b64(der[-{"44": 1312, "65": 1952, "87": 2592}[alg[-2:]]:])}
    return path, {"kty": "OKP", "crv": kind, "x": b64(der[-{"Ed25519": 32, "Ed448": 57}[kind]:])}


def sign(tmp: Path, alg: str, key: str, data: bytes) -> bytes:
    (tmp / "data").write_bytes(data)
    options = ["-digest", "sha" + alg[2:5]] if alg[:2] in ("RS", "PS", "ES") else []
    if alg.startswith("PS"):
        options += ["-pkeyopt", "rsa_padding_mode:pss", "-pkeyopt", "rsa_pss_saltlen:digest"]
    sig = openssl("pkeyutl", "-sign", "-inkey", key, "-rawin", "-in", str(tmp / "data"), *options)
    if not alg.startswith("ES"):
        return sig
    size, at, out = {"ES384": 48, "ES512": 66}.get(alg, 32), 3 if sig[1] & 0x80 else 2, b""
    for _ in range(2):  # openssl writes two DER integers, a token holds two numbers of fixed size
        length = sig[at + 1]
        out += int.from_bytes(sig[at + 2:at + 2 + length], "big").to_bytes(size, "big")
        at += 2 + length
    return out


@pytest.mark.parametrize("alg", jws.ALGORITHMS)
def test_a_signature_counts_only_for_its_text_key_and_algorithm(tmp_path: Path, alg: str) -> None:
    path, jwk = make_key(tmp_path, alg)
    sig = sign(tmp_path, alg, path, b"text")
    assert jws.verify(alg, jwk, b"text", sig)
    assert jws.verify(alg, {**jwk, "alg": alg, "use": "sig"}, b"text", sig)
    assert not jws.verify(alg, jwk, b"other", sig)
    assert not jws.verify(alg, jwk, b"text", sig[:-1])
    assert not jws.verify(alg, jwk, b"text", sig[:40] + bytes([sig[40] ^ 1]) + sig[41:])
    assert not jws.verify(alg, make_key(tmp_path, alg)[1], b"text", sig)
    assert not jws.verify(alg, {**jwk, "use": "enc"}, b"text", sig)
    for other in jws.ALGORITHMS:
        if other != alg:
            assert not jws.verify(other, {**jwk, "alg": alg}, b"text", sig) or {alg, other} in ({"EdDSA", "Ed25519"}, {"EdDSA", "Ed448"})


@pytest.mark.parametrize("alg", jws.ALGORITHMS)
def test_a_malformed_key_is_refused_without_an_error(alg: str) -> None:
    for jwk in ({}, {"kty": "RSA"}, {"kty": "EC", "crv": "P-256", "x": 1, "y": None}, {"kty": "AKP", "alg": alg, "pub": "AAAA"},
                {"kty": "OKP", "crv": ["Ed25519"], "x": "AAAA"}, {"kty": "RSA", "n": "", "e": ""}):
        assert not jws.verify(alg, jwk, b"text", b"x" * 64)


def id_token(tmp: Path, alg: str, key: str, **header: Any) -> str:
    text = ".".join(b64(json.dumps(part).encode()) for part in ({"alg": alg, **header}, {"sub": "u1"}))
    return f"{text}.{b64(sign(tmp, alg, key, text.encode()))}"


def test_sign_in_finds_the_key_among_others(tmp_path: Path) -> None:
    ed, ed_jwk = make_key(tmp_path, "Ed25519")
    ec, ec_jwk = make_key(tmp_path, "ES256")
    keys = [{"kty": "unknown", "kid": "new"}, {**ec_jwk, "kid": "a"}, {**ed_jwk, "kid": "b"}]
    oidc = OIDC("https://idp.example", "rrm", "", fetch=lambda url, data=None: {
        "issuer": "https://idp.example", "jwks_uri": "https://idp.example/jwks", "keys": keys})
    assert oidc._verify(id_token(tmp_path, "Ed25519", ed, kid="b")) == {"sub": "u1"}
    assert oidc._verify(id_token(tmp_path, "ES256", ec)) == {"sub": "u1"}  # no kid: every key is tried
    with pytest.raises(OIDCError, match="invalid"):
        oidc._verify(id_token(tmp_path, "Ed25519", ed, kid="a"))
    for alg in ("none", "HS256", None, ["ES256"]):
        head = b64(json.dumps({"alg": alg}).encode())
        with pytest.raises(OIDCError, match="not supported"):
            oidc._verify(f"{head}.{b64(b'{}')}.")


def test_a_missing_openssl_is_named_as_the_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path, jwk = make_key(tmp_path, "ES256")
    token = id_token(tmp_path, "ES256", path)
    oidc = OIDC("https://idp.example", "rrm", "", fetch=lambda url, data=None: {
        "issuer": "https://idp.example", "jwks_uri": "https://idp.example/jwks", "keys": [jwk]})
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(OIDCError, match="cannot run openssl to check an ES256 signature"):
        oidc._verify(token)
