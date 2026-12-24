"""LDAP sign-in with a minimal LDAPv3 client (RFC 4511): simple bind as the user, then read the user's own `memberOf`.

# shortcut: the user's DN comes from a template (`uid={user},ou=people,dc=example,dc=org`); there is no search-then-bind,
# no referral following and no SASL. Move to a real LDAP library if the directory needs those."""
from __future__ import annotations

import socket
import ssl
from dataclasses import dataclass, field
from urllib.parse import urlparse

from .db import ACCOUNT_ROLES

TIMEOUT = 10
STARTTLS_OID = "1.3.6.1.4.1.1466.20037"


def parse_role_map(text: str) -> dict[str, str]:
    """`group-DN=role;group-DN=role`: the role follows the last `=` (a DN has `=` in it)."""
    return dict(p.rsplit("=", 1) for p in text.split(";") if p)


class LDAPError(Exception):
    """Directory unreachable or misbehaving (not simply a wrong password)."""


class LDAPDenied(Exception):
    """Wrong credentials or no such user."""


# ---- BER -------------------------------------------------------------------------------
def _len(n: int) -> bytes:
    if n < 0x80:
        return bytes([n])
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(raw)]) + raw


def _tlv(tag: int, body: bytes) -> bytes:
    return bytes([tag]) + _len(len(body)) + body


def _int(n: int, tag: int = 0x02) -> bytes:
    return _tlv(tag, n.to_bytes(max(1, (n.bit_length() + 8) // 8), "big", signed=True))


def _str(s: str | bytes, tag: int = 0x04) -> bytes:
    return _tlv(tag, s.encode() if isinstance(s, str) else s)


def bind_request(msg_id: int, dn: str, password: str) -> bytes:
    return _tlv(0x30, _int(msg_id) + _tlv(0x60, _int(3) + _str(dn) + _str(password, 0x80)))


def read_attr_request(msg_id: int, dn: str, attr: str) -> bytes:
    op = (_str(dn) + _int(0, 0x0A) + _int(0, 0x0A) + _int(1) + _int(10) + _tlv(0x01, b"\x00")
          + _str("objectClass", 0x87) + _tlv(0x30, _str(attr)))
    return _tlv(0x30, _int(msg_id) + _tlv(0x63, op))


def starttls_request(msg_id: int) -> bytes:
    return _tlv(0x30, _int(msg_id) + _tlv(0x77, _str(STARTTLS_OID, 0x80)))


def unbind_request(msg_id: int) -> bytes:
    return _tlv(0x30, _int(msg_id) + _tlv(0x42, b""))


def parse(buf: bytes, pos: int = 0) -> tuple[int, bytes, int]:
    """-> (tag, value, next position) of the TLV at `pos`."""
    if pos + 2 > len(buf):
        raise LDAPError("truncated LDAP message")
    tag, n, pos = buf[pos], buf[pos + 1], pos + 2
    if n & 0x80:
        k = n & 0x7F
        if k == 0 or k > 4 or pos + k > len(buf):
            raise LDAPError("bad LDAP length")
        n, pos = int.from_bytes(buf[pos:pos + k], "big"), pos + k
    if pos + n > len(buf):
        raise LDAPError("truncated LDAP message")
    return tag, buf[pos:pos + n], pos + n


def children(body: bytes) -> list[tuple[int, bytes]]:
    out, pos = [], 0
    while pos < len(body):
        tag, val, pos = parse(body, pos)
        out.append((tag, val))
    return out


def _read_message(sock: socket.socket | ssl.SSLSocket) -> tuple[int, bytes]:
    """One LDAPMessage -> (protocolOp tag, protocolOp body)."""
    def need(n: int) -> bytes:
        data = b""
        while len(data) < n:
            chunk = sock.recv(n - len(data))
            if not chunk:
                raise LDAPError("connection closed by the directory")
            data += chunk
        return data

    head = need(2)
    n = head[1]
    if n & 0x80:
        extra = need(n & 0x7F)
        head += extra
        n = int.from_bytes(extra, "big")
    if n > 1 << 20:
        raise LDAPError("LDAP message too large")
    _, body, _ = parse(head + need(n))
    parts = children(body)
    if len(parts) < 2:
        raise LDAPError("malformed LDAP message")
    return parts[1][0], parts[1][1]


def _result(body: bytes) -> int:
    return int.from_bytes(children(body)[0][1], "big")


def escape_dn(value: str) -> str:
    """RFC 4514 escaping of an attribute value, so a login name cannot add RDN components."""
    out = "".join("\\" + c if c in ',+"\\<>;=' else "\\%02x" % ord(c) if ord(c) < 0x20 or c == "\x7f" else c for c in value)
    if out.startswith(("#", " ")):
        out = "\\" + out
    if out.endswith(" "):
        out = out[:-1] + "\\ "
    return out


@dataclass
class LDAP:
    url: str  # ldap://host[:389] or ldaps://host[:636]
    user_dn: str  # template with {user}
    starttls: bool = False
    default_role: str = "member"
    role_map: dict[str, str] = field(default_factory=dict)  # group DN (lower case) -> role
    ca_file: str = ""

    def __post_init__(self) -> None:
        u = urlparse(self.url)
        if u.scheme not in ("ldap", "ldaps") or not u.hostname:
            raise ValueError("ldap url must look like ldap://host or ldaps://host")
        if "{user}" not in self.user_dn:
            raise ValueError("ldap user DN template must contain {user}")
        if self.default_role not in ACCOUNT_ROLES or any(r not in ACCOUNT_ROLES for r in self.role_map.values()):
            raise ValueError(f"ldap roles must be one of {', '.join(ACCOUNT_ROLES)}")
        self.role_map = {k.lower(): v for k, v in self.role_map.items()}

    def _connect(self) -> socket.socket | ssl.SSLSocket:
        u = urlparse(self.url)
        ctx = ssl.create_default_context(cafile=self.ca_file or None)
        try:
            sock: socket.socket | ssl.SSLSocket = socket.create_connection((u.hostname, u.port or (636 if u.scheme == "ldaps" else 389)), TIMEOUT)
            if u.scheme == "ldaps":
                sock = ctx.wrap_socket(sock, server_hostname=u.hostname)
            elif self.starttls:
                sock.sendall(starttls_request(1))
                tag, body = _read_message(sock)
                if tag != 0x78 or _result(body) != 0:
                    raise LDAPError("the directory refused StartTLS")
                sock = ctx.wrap_socket(sock, server_hostname=u.hostname)
            return sock
        except (OSError, ssl.SSLError) as exc:
            raise LDAPError(f"cannot reach the directory: {exc}") from None

    def authenticate(self, username: str, password: str) -> tuple[str, list[str]]:
        """-> (user DN, group DNs). Raises LDAPDenied for bad credentials, LDAPError for directory trouble."""
        if not username.strip() or not password:  # an empty password would be an unauthenticated bind that "succeeds"
            raise LDAPDenied("empty user name or password")
        dn = self.user_dn.replace("{user}", escape_dn(username.strip()))
        sock = self._connect()
        try:
            sock.settimeout(TIMEOUT)
            sock.sendall(bind_request(2, dn, password))
            tag, body = _read_message(sock)
            if tag != 0x61:
                raise LDAPError("unexpected reply to bind")
            code = _result(body)
            if code in (49, 32):  # invalidCredentials, noSuchObject
                raise LDAPDenied("invalid credentials")
            if code:
                raise LDAPError(f"bind failed with LDAP result {code}")
            groups: list[str] = []
            sock.sendall(read_attr_request(3, dn, "memberOf"))
            while True:
                tag, body = _read_message(sock)
                if tag == 0x64:  # SearchResultEntry
                    for _, attr in children(children(body)[1][1]):
                        name, vals = children(attr)
                        if name[1].decode().lower() == "memberof":
                            groups += [v.decode("utf-8", "replace") for _, v in children(vals[1])]
                elif tag == 0x65:  # SearchResultDone
                    break
                else:
                    raise LDAPError("unexpected reply to search")
            sock.sendall(unbind_request(4))
            return dn, groups
        except OSError as exc:
            raise LDAPError(f"directory I/O failed: {exc}") from None
        finally:
            sock.close()

    def role_for(self, groups: list[str]) -> str:
        mapped = [self.role_map[g.lower()] for g in groups if g.lower() in self.role_map]
        return max(mapped, key=ACCOUNT_ROLES.index) if mapped else self.default_role
