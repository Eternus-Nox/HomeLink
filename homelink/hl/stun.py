"""Just enough STUN and TURN to prove that a server works and accepts HomeLink's short-lived passwords."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import os
import struct
import time
import base64

from .net import Guard
from .util import HLError, split_host_port

MAGIC = 0x2112A442
USERNAME, INTEGRITY, ERROR_CODE, REALM, NONCE = 0x0006, 0x0008, 0x0009, 0x0014, 0x0015
XOR_MAPPED, XOR_RELAYED, TRANSPORT, LIFETIME = 0x0020, 0x0016, 0x0019, 0x000D


def short_lived(secret: str, user: str = "homelink", seconds: int = 3600) -> tuple[str, str]:
    """A user name and password that stop working by themselves (the TURN REST scheme)."""
    name = f"{int(time.time()) + seconds}:{user}"
    return name, base64.b64encode(hmac.new(secret.encode(), name.encode(), hashlib.sha1).digest()).decode()


def parse_url(url: str) -> tuple[str, str, int]:
    scheme, _, rest = url.partition(":")
    if scheme not in ("stun", "turn") or not rest:
        raise HLError(f"“{url}” must look like stun:host:port or turn:host:port")
    rest, _, query = rest.partition("?")
    if query not in ("", "transport=udp", "transport=tcp"):
        raise HLError(f"“{url}” has an option HomeLink doesn't know")
    return (scheme, *split_host_port(rest, 3478))


def _attr(kind: int, value: bytes) -> bytes:
    return struct.pack("!HH", kind, len(value)) + value + b"\0" * (-len(value) % 4)


def _message(method: int, ident: bytes, attrs: bytes, key: bytes | None = None) -> bytes:
    if key is not None:
        head = struct.pack("!HHI", method, len(attrs) + 24, MAGIC) + ident
        attrs += _attr(INTEGRITY, hmac.new(key, head + attrs, hashlib.sha1).digest())
    return struct.pack("!HHI", method, len(attrs), MAGIC) + ident + attrs


def _parse(data: bytes, ident: bytes) -> tuple[int, dict[int, bytes]] | None:
    if len(data) < 20 or data[8:20] != ident or struct.unpack("!I", data[4:8])[0] != MAGIC:
        return None
    kind, size = struct.unpack("!HH", data[:4])
    attrs, pos, end = {}, 20, min(len(data), 20 + size)
    while pos + 4 <= end:
        name, length = struct.unpack("!HH", data[pos:pos + 4])
        attrs.setdefault(name, data[pos + 4:pos + 4 + length])
        pos += 4 + length + (-length % 4)
    return kind, attrs


def _address(value: bytes, ident: bytes) -> str:
    port = struct.unpack("!H", value[2:4])[0] ^ (MAGIC >> 16)
    mask = struct.pack("!I", MAGIC) + ident
    raw = bytes(a ^ b for a, b in zip(value[4:], mask))
    return f"{ipaddress.ip_address(raw)}:{port}"


class _Client(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.inbox: asyncio.Queue[bytes] = asyncio.Queue(32)

    def datagram_received(self, data: bytes, addr: object) -> None:
        if not self.inbox.full():
            self.inbox.put_nowait(data)


async def _ask(transport: asyncio.DatagramTransport, client: _Client, method: int, attrs: bytes, key: bytes | None = None) -> tuple[int, dict[int, bytes], bytes]:
    ident = os.urandom(12)
    packet = _message(method, ident, attrs, key)
    for wait in (0.5, 1, 2):
        transport.sendto(packet)
        until = time.monotonic() + wait
        while (left := until - time.monotonic()) > 0:
            try:
                parsed = _parse(await asyncio.wait_for(client.inbox.get(), left), ident)
            except TimeoutError:
                break
            if parsed:
                return (*parsed, ident)
    raise HLError("The server doesn't answer")


async def probe(guard: Guard, url: str, policy: str, user: str = "", password: str = "") -> str:
    """Ask a STUN server for our address, or reserve and release a relay on a TURN server."""
    scheme, host, port = parse_url(url)
    address = (await guard.resolve(host, port, policy))[0][1]
    transport, client = await asyncio.get_running_loop().create_datagram_endpoint(_Client, remote_addr=(address, port))
    try:
        if scheme == "stun":
            kind, attrs, ident = await _ask(transport, client, 0x0001, b"")
            if kind != 0x0101 or XOR_MAPPED not in attrs:
                raise HLError("The STUN server sent a strange answer")
            return f"Your address from outside is {_address(attrs[XOR_MAPPED], ident).rsplit(':', 1)[0]}"
        want = _attr(TRANSPORT, b"\x11\0\0\0")
        kind, attrs, ident = await _ask(transport, client, 0x0003, want)
        if kind == 0x0113 and REALM in attrs and NONCE in attrs:
            if not user:
                raise HLError("The TURN server wants a password")
            key = hashlib.md5(f"{user}:{attrs[REALM].decode()}:{password}".encode()).digest()
            sign = _attr(USERNAME, user.encode()) + _attr(REALM, attrs[REALM]) + _attr(NONCE, attrs[NONCE])
            kind, attrs, ident = await _ask(transport, client, 0x0003, want + sign, key)
            if kind == 0x0103:
                relay = _address(attrs[XOR_RELAYED], ident) if XOR_RELAYED in attrs else "?"
                await _ask(transport, client, 0x0004, _attr(LIFETIME, b"\0\0\0\0") + sign, key)
                return f"It reserved a relay at {relay} and released it again"
        elif kind == 0x0103:
            raise HLError("This TURN server needs no password, so anyone can use it. Set one.")
        code = attrs.get(ERROR_CODE, b"\0\0\0\0")
        number = code[2] * 100 + code[3] if len(code) >= 4 else 0
        raise HLError("The TURN server refused the password. Check the shared secret." if number in (401, 403, 441) else f"The TURN server answered with error {number}")
    finally:
        transport.close()
