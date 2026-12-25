"""Checks the signature of a signed token (JWS) against a public key (JWK) from the issuer's key set. Also used for ML-DSA passkeys.

All public-key algorithms of the IANA JOSE registry: RS*, PS*, ES* (RFC 7518), ES256K (RFC 8812), Ed25519 and Ed448
(RFC 8037, RFC 9864) and ML-DSA (RFC 9964). RS* is plain integer arithmetic; the rest goes through the `openssl` binary.
"none" and the shared-secret HS* algorithms are left out on purpose: whoever can check such a token can also forge it.
"""
from __future__ import annotations

import base64
import hashlib
import secrets
import subprocess
import tempfile
from pathlib import Path
from typing import Any

_SHA2 = {"256": "2.16.840.1.101.3.4.2.1", "384": "2.16.840.1.101.3.4.2.2", "512": "2.16.840.1.101.3.4.2.3"}
# algorithm -> curve, its object identifier, bytes per coordinate, digest
_ECDSA = {"ES256": ("P-256", "1.2.840.10045.3.1.7", 32, "256"),
          "ES384": ("P-384", "1.3.132.0.34", 48, "384"),
          "ES512": ("P-521", "1.3.132.0.35", 66, "512"),
          "ES256K": ("secp256k1", "1.3.132.0.10", 32, "256")}
# algorithm -> key type, its object identifier, bytes in the public key, bytes in a signature
_RAW = {"Ed25519": ("OKP", "1.3.101.112", 32, 64),
        "Ed448": ("OKP", "1.3.101.113", 57, 114),
        "ML-DSA-44": ("AKP", "2.16.840.1.101.3.4.3.17", 1312, 2420),
        "ML-DSA-65": ("AKP", "2.16.840.1.101.3.4.3.18", 1952, 3309),
        "ML-DSA-87": ("AKP", "2.16.840.1.101.3.4.3.19", 2592, 4627)}
ALGORITHMS = ("RS256", "RS384", "RS512", "PS256", "PS384", "PS512", *_ECDSA, "EdDSA", *_RAW)
_NULL = b"\x05\x00"


class CannotCheck(Exception):
    """The signature may be fine, but this server's openssl cannot tell."""


def supported(alg: str) -> bool:
    """Whether the openssl on this server can check this algorithm (one of the AKP or OKP ones)."""
    kty, _, key_size, signature_size = _RAW[alg]
    key = base64.urlsafe_b64encode(bytes(key_size)).decode()
    try:
        verify(alg, {"kty": kty, "alg": alg, "crv": alg, "pub": key, "x": key}, b"x", bytes(signature_size))  # OpenSSL 3.5 refuses empty data
    except CannotCheck:
        return False
    return True


def key_size(alg: str) -> int:
    return _RAW[alg][2]


def b64decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _int(text: str) -> int:
    return int.from_bytes(b64decode(text), "big")


def _der(tag: int, *parts: bytes) -> bytes:
    body = b"".join(parts)
    size = len(body).to_bytes((len(body).bit_length() + 7) // 8, "big")
    return bytes([tag]) + (bytes([len(body)]) if len(body) < 128 else bytes([0x80 | len(size)]) + size) + body


def _der_int(n: int) -> bytes:
    return _der(2, n.to_bytes(n.bit_length() // 8 + 1, "big"))


def _oid(dotted: str) -> bytes:
    first, second, *rest = map(int, dotted.split("."))
    out = b""
    for n in (first * 40 + second, *rest):  # base 128, the high bit on every byte but the last
        part = bytes([n & 127])
        while n := n >> 7:
            part = bytes([n & 127 | 128]) + part
        out += part
    return _der(6, out)


def _public_key(algorithm: bytes, key: bytes) -> bytes:
    """SubjectPublicKeyInfo, the form openssl reads."""
    return _der(0x30, _der(0x30, algorithm), _der(3, b"\0", key))


def _openssl(alg: str, key: bytes, data: bytes, signature: bytes, *options: str) -> bool:
    with tempfile.TemporaryDirectory(prefix="rrm-jws-") as tmp:  # files, as openssl cannot read all of these from a pipe
        for name, content in (("key", key), ("data", data), ("sig", signature)):
            Path(tmp, name).write_bytes(content)
        try:
            done = subprocess.run(["openssl", "pkeyutl", "-verify", "-pubin", "-keyform", "DER", "-inkey", "key", "-rawin",
                                   "-in", "data", "-sigfile", "sig", *options], cwd=tmp, capture_output=True, timeout=15)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CannotCheck(f"cannot run openssl to check an {alg} signature: {exc}") from None
    if done.returncode and b"Verification Failure" not in done.stdout + done.stderr:
        hint = " (needs OpenSSL 3.5 or later)" if alg.startswith("ML-DSA") else ""
        raise CannotCheck(f"openssl on this server cannot check this {alg} signature{hint}")
    return done.returncode == 0


def _rsa(alg: str, jwk: dict[str, Any], data: bytes, signature: bytes) -> bool:
    n, e, bits = _int(jwk["n"]), _int(jwk["e"]), alg[2:]
    k = (n.bit_length() + 7) // 8
    if jwk["kty"] != "RSA" or len(signature) != k or int.from_bytes(signature, "big") >= n or n.bit_length() < 1024:
        return False
    if alg.startswith("PS"):
        return _openssl(alg, _public_key(_oid("1.2.840.113549.1.1.1") + _NULL, _der(0x30, _der_int(n), _der_int(e))), data, signature, "-digest", f"sha{bits}",
                        "-pkeyopt", "rsa_padding_mode:pss", "-pkeyopt", "rsa_pss_saltlen:digest")
    em = pow(int.from_bytes(signature, "big"), e, n).to_bytes(k, "big")
    tail = _der(0x30, _der(0x30, _oid(_SHA2[bits]), _NULL), _der(4, hashlib.new(f"sha{bits}", data).digest()))  # RFC 8017 section 9.2
    return secrets.compare_digest(em, b"\x00\x01" + b"\xff" * (k - len(tail) - 3) + b"\x00" + tail)


def _ecdsa(alg: str, jwk: dict[str, Any], data: bytes, signature: bytes) -> bool:
    curve, oid, size, bits = _ECDSA[alg]
    if jwk["kty"] != "EC" or jwk["crv"] != curve or len(signature) != 2 * size:
        return False
    point = b"\x04" + _int(jwk["x"]).to_bytes(size, "big") + _int(jwk["y"]).to_bytes(size, "big")
    r, s = (int.from_bytes(part, "big") for part in (signature[:size], signature[size:]))
    return _openssl(alg, _public_key(_oid("1.2.840.10045.2.1") + _oid(oid), point), data, _der(0x30, _der_int(r), _der_int(s)), "-digest", f"sha{bits}")


def verify(alg: str, jwk: dict[str, Any], data: bytes, signature: bytes) -> bool:
    """False if the key does not fit the algorithm or the signature is wrong; CannotCheck if openssl is missing or too old."""
    names: tuple[str | None, ...]  # what the key may say it is for
    try:
        if alg == "EdDSA":  # the older name for both curves; the key says which
            alg = jwk["crv"] if jwk["crv"] in ("Ed25519", "Ed448") else ""
            names = (None, "EdDSA", alg)
        else:
            names = (None, alg, "EdDSA") if alg in ("Ed25519", "Ed448") else (None, alg)
        if alg not in ALGORITHMS or jwk.get("alg") not in names or jwk.get("use", "sig") != "sig":
            return False
        if alg in _ECDSA:
            return _ecdsa(alg, jwk, data, signature)
        if alg not in _RAW:
            return _rsa(alg, jwk, data, signature)
        kty, oid, key_size, signature_size = _RAW[alg]
        key = b64decode(jwk["x" if kty == "OKP" else "pub"])
        if jwk["kty"] != kty or jwk["alg" if kty == "AKP" else "crv"] != alg or len(key) != key_size or len(signature) != signature_size:
            return False
        return _openssl(alg, _public_key(_oid(oid), key), data, signature)
    except (KeyError, TypeError, ValueError, OverflowError):  # a malformed key
        return False
