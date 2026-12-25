"""WebAuthn passkeys (W3C Web Authentication level 2), stdlib only.

ML-DSA is offered first, if the openssl on this server can check it, then ES256 (P-256), which every authenticator has.
ES256 is checked in pure Python (about a millisecond), so passkeys work without openssl.

# shortcut: attestation is not checked (format "none" is requested, so there is nothing to trust). Add RS256/EdDSA when a
# deployment needs authenticators that lack ES256."""
from __future__ import annotations

import base64
import hashlib
import json
import struct
from typing import Any, NamedTuple
from urllib.parse import urlparse

from . import jws

P = 2**256 - 2**224 + 2**192 + 2**96 - 1
A = P - 3
B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
G = (0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
     0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5)
Point = tuple[int, int] | None
ES256 = -7
ML_DSA = {-49: "ML-DSA-65", -48: "ML-DSA-44", -50: "ML-DSA-87"}  # COSE number -> name, in the order we ask browsers to prefer


class PublicKey(NamedTuple):
    """As stored: ES256 has x and y in hexadecimal, ML-DSA has pub in base64url."""
    alg: str
    x: str = ""
    y: str = ""
    pub: str = ""


class WebAuthnError(Exception):
    pass


def b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def unb64u(text: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (ValueError, TypeError):
        raise WebAuthnError("bad base64url value") from None


# ---- P-256 ------------------------------------------------------------------------------
def _add(p: Point, q: Point) -> Point:
    if p is None or q is None:
        return p or q
    if p[0] == q[0]:
        if (p[1] + q[1]) % P == 0:
            return None
        lam = (3 * p[0] * p[0] + A) * pow(2 * p[1], -1, P) % P
    else:
        lam = (q[1] - p[1]) * pow(q[0] - p[0], -1, P) % P
    x = (lam * lam - p[0] - q[0]) % P
    return x, (lam * (p[0] - x) - p[1]) % P


def _mul(k: int, p: Point) -> Point:
    out: Point = None
    while k:
        if k & 1:
            out = _add(out, p)
        p, k = _add(p, p), k >> 1
    return out


def on_curve(x: int, y: int) -> bool:
    return 0 <= x < P and 0 <= y < P and (y * y - (x * x * x + A * x + B)) % P == 0


def ecdsa_verify(pub: tuple[int, int], digest: bytes, r: int, s: int) -> bool:
    if not (on_curve(*pub) and 0 < r < N and 0 < s < N):
        return False
    z, w = int.from_bytes(digest, "big"), pow(s, -1, N)
    pt = _add(_mul(z * w % N, G), _mul(r * w % N, pub))
    return pt is not None and pt[0] % N == r


def der_signature(sig: bytes) -> tuple[int, int]:
    try:
        if sig[0] != 0x30:
            raise ValueError
        i = 2 if sig[1] < 0x80 else 2 + (sig[1] & 0x7F)
        out = []
        for _ in range(2):
            if sig[i] != 0x02:
                raise ValueError
            n = sig[i + 1]
            out.append(int.from_bytes(sig[i + 2:i + 2 + n], "big"))
            i += 2 + n
        return out[0], out[1]
    except (IndexError, ValueError):
        raise WebAuthnError("malformed signature") from None


# ---- CBOR (the subset WebAuthn uses) -----------------------------------------------------
def cbor(buf: bytes, pos: int = 0, depth: int = 0) -> tuple[Any, int]:
    if depth > 8 or pos >= len(buf):
        raise WebAuthnError("malformed CBOR")
    head = buf[pos]
    major, info = head >> 5, head & 31
    pos += 1
    if info < 24:
        n = info
    elif info in (24, 25, 26, 27):
        size = 1 << (info - 24)
        if pos + size > len(buf):
            raise WebAuthnError("malformed CBOR")
        n, pos = int.from_bytes(buf[pos:pos + size], "big"), pos + size
    else:
        raise WebAuthnError("unsupported CBOR")
    if major == 0:
        return n, pos
    if major == 1:
        return -1 - n, pos
    if major in (2, 3):
        if pos + n > len(buf):
            raise WebAuthnError("malformed CBOR")
        raw = buf[pos:pos + n]
        return (raw if major == 2 else raw.decode("utf-8", "replace")), pos + n
    if major == 4 or major == 5:
        if n > 64:
            raise WebAuthnError("CBOR container too large")
        items = []
        for _ in range(n * (2 if major == 5 else 1)):
            v, pos = cbor(buf, pos, depth + 1)
            items.append(v)
        return (items, pos) if major == 4 else (dict(zip(items[::2], items[1::2])), pos)
    raise WebAuthnError("unsupported CBOR")


def algorithms() -> list[int]:
    """What a new passkey may use. Registering proves nothing about the signature, so offer only what sign-in can check."""
    return [*(number for number, alg in ML_DSA.items() if jws.supported(alg)), ES256]


def _public_key(cose: Any) -> PublicKey:
    if not isinstance(cose, dict):
        raise WebAuthnError("invalid credential public key")
    if cose.get(1) == 2 and cose.get(3) == ES256 and cose.get(-1) == 1 and isinstance(cose.get(-2), bytes) and isinstance(cose.get(-3), bytes):
        x, y = int.from_bytes(cose[-2], "big"), int.from_bytes(cose[-3], "big")
        if on_curve(x, y):
            return PublicKey("ES256", x=f"{x:x}", y=f"{y:x}")
    elif cose.get(1) == 7 and cose.get(3) in algorithms() and isinstance(cose.get(-1), bytes):
        alg = ML_DSA.get(cose[3], "")
        if alg and len(cose[-1]) == jws.key_size(alg):
            return PublicKey(alg, pub=b64u(cose[-1]))
    else:
        raise WebAuthnError("this server does not support the passkey's algorithm")
    raise WebAuthnError("invalid credential public key")


def _signed(key: PublicKey, data: bytes, signature: bytes) -> bool:
    if key.alg == "ES256":
        return ecdsa_verify((int(key.x, 16), int(key.y, 16)), hashlib.sha256(data).digest(), *der_signature(signature))
    try:
        return jws.verify(key.alg, {"kty": "AKP", "alg": key.alg, "pub": key.pub}, data, signature)
    except jws.CannotCheck as exc:
        raise WebAuthnError(str(exc)) from None


# ---- ceremonies -------------------------------------------------------------------------
def rp_of(public_url: str) -> tuple[str, str]:
    """(relying-party id, origin) from the configured public URL."""
    u = urlparse(public_url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise WebAuthnError("passkeys need the server's --public-url")
    return u.hostname, f"{u.scheme}://{u.netloc}"


def _client(client_data_json: str, kind: str, challenge: str, origin: str) -> bytes:
    raw = unb64u(client_data_json)
    try:
        data = json.loads(raw)
    except ValueError:
        raise WebAuthnError("bad clientDataJSON") from None
    if data.get("type") != kind or data.get("challenge") != challenge:
        raise WebAuthnError("challenge or ceremony type mismatch")
    if data.get("origin") != origin:
        raise WebAuthnError("origin mismatch")
    return raw


def _auth_data(auth: bytes, rp_id: str) -> tuple[int, int]:
    if len(auth) < 37 or auth[:32] != hashlib.sha256(rp_id.encode()).digest():
        raise WebAuthnError("relying party mismatch")
    flags = auth[32]
    if not flags & 0x01:
        raise WebAuthnError("user presence missing")
    return flags, struct.unpack(">I", auth[33:37])[0]


def verify_registration(rp_id: str, origin: str, challenge: str, client_data_json: str, attestation_object: str) -> tuple[bytes, PublicKey, int]:
    """-> (credential id, public key, sign count)."""
    _client(client_data_json, "webauthn.create", challenge, origin)
    att, _ = cbor(unb64u(attestation_object))
    auth = att.get("authData") if isinstance(att, dict) else None
    if not isinstance(auth, bytes):
        raise WebAuthnError("no authenticator data")
    flags, count = _auth_data(auth, rp_id)
    if not flags & 0x40 or len(auth) < 55:
        raise WebAuthnError("no credential in the response")
    n = struct.unpack(">H", auth[53:55])[0]
    cred_id = auth[55:55 + n]
    if not cred_id:
        raise WebAuthnError("no credential in the response")
    return cred_id, _public_key(cbor(auth, 55 + n)[0]), count


def verify_assertion(rp_id: str, origin: str, challenge: str, key: PublicKey, stored_count: int,
                     client_data_json: str, authenticator_data: str, signature: str) -> int:
    """-> the new sign count. Raises WebAuthnError unless the signature, challenge, origin and RP all check out."""
    client = _client(client_data_json, "webauthn.get", challenge, origin)
    auth = unb64u(authenticator_data)
    _, count = _auth_data(auth, rp_id)
    if not _signed(key, auth + hashlib.sha256(client).digest(), unb64u(signature)):
        raise WebAuthnError("bad signature")
    if (count or stored_count) and count <= stored_count:
        raise WebAuthnError("authenticator counter did not advance (cloned key?)")
    return count
