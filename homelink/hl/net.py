"""Outgoing connections, with protection against server-side request forgery.

Every address HomeLink connects to is checked after DNS resolution, and the
checked address is the one that gets used, so a name that changes between the
check and the connection cannot reach something it should not.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import socket
import ssl
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Iterator
from urllib.parse import urljoin, urlsplit

import aiohttp
from aiohttp.abc import AbstractResolver, ResolveResult

from .util import HLError

PUBLIC, LOCAL = "public", "local"
_BLOCKED_NAMES = {"supervisor", "hassio", "observer", "localhost", "homeassistant", "metadata.google.internal", "metadata"}
_BLOCKED_NETS = [ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "127.0.0.0/8", "169.254.0.0/16", "172.30.32.0/24", "192.0.0.0/24", "224.0.0.0/4", "240.0.0.0/4",
    "::/128", "::1/128", "fe80::/10", "ff00::/8", "fd00:ec2::254/128")]
_LOCAL_NETS = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "fc00::/7")]
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
MAX_BODY = 4 * 1024 * 1024


class Blocked(HLError):
    """The destination is not allowed."""


def _unwrap(ip: ipaddress.IPv4Address | ipaddress.IPv6Address):
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            return ip.ipv4_mapped
        if ip.sixtofour:
            return ip.sixtofour
        if ip in _NAT64:
            return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip


@dataclass
class Guard:
    """Decides which addresses may be contacted."""
    extra: list[str] = field(default_factory=list)  # only used by the test suite

    def allowed(self, address: str, policy: str) -> bool:
        ip = _unwrap(ipaddress.ip_address(address.split("%")[0]))
        if any(ip in ipaddress.ip_network(n) for n in self.extra if ipaddress.ip_network(n).version == ip.version):
            return True
        if any(ip in n for n in _BLOCKED_NETS if n.version == ip.version):
            return False
        if any(ip in n for n in _LOCAL_NETS if n.version == ip.version):
            return policy == LOCAL
        return ip.is_global

    def check_name(self, host: str) -> None:
        name = host.lower().rstrip(".")
        if name in _BLOCKED_NAMES or name.endswith((".localhost", ".local.hass.io")):
            raise Blocked(f"{host} is an internal Home Assistant address and can't be used here")

    async def resolve(self, host: str, port: int, policy: str, family: int = socket.AF_UNSPEC) -> list[tuple[int, str]]:
        self.check_name(host)
        try:
            found = [(ipaddress.ip_address(host).version, host)]
        except ValueError:
            try:
                infos = await asyncio.wait_for(
                    asyncio.get_running_loop().getaddrinfo(host, port, family=family, type=socket.SOCK_STREAM), 10)
            except (OSError, TimeoutError) as err:
                raise HLError(f"Can't find {host}: the name doesn't resolve") from err
            found = [(6 if i[0] == socket.AF_INET6 else 4, str(i[4][0])) for i in infos]
        bad = [a for _, a in found if not self.allowed(a, policy)]
        if bad or not found:
            raise Blocked(f"{host} points to {bad[0] if bad else 'nothing'}, which HomeLink is not allowed to contact")
        return list(dict.fromkeys(found))


class _Resolver(AbstractResolver):
    def __init__(self, guard: Guard, policy: str) -> None:
        self.guard, self.policy = guard, policy

    async def resolve(self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET) -> list[ResolveResult]:
        found = await self.guard.resolve(host, port, self.policy, family)
        return [ResolveResult(hostname=host, host=a, port=port, family=socket.AF_INET6 if v == 6 else socket.AF_INET,
                              proto=0, flags=socket.AI_NUMERICHOST) for v, a in found]

    async def close(self) -> None:
        return None


@dataclass
class Reply:
    status: int
    headers: dict[str, str]
    body: bytes
    url: str

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    def text(self) -> str:
        return self.body.decode("utf-8", "replace")

    def json(self) -> dict[str, Any]:
        """Every service HomeLink talks to answers with an object. Anything else is a wrong address or a broken service."""
        try:
            data = json.loads(self.body)
        except (ValueError, RecursionError) as err:
            raise HLError(f"{urlsplit(self.url).hostname} sent an answer HomeLink can't read") from err
        if data is None:
            return {}
        if not isinstance(data, dict):
            raise HLError(f"{urlsplit(self.url).hostname} sent an unexpected answer. Is the address right?")
        return data


    def rows(self) -> list[dict[str, Any]]:
        """For the few services that answer with a plain list."""
        try:
            data = json.loads(self.body)
        except (ValueError, RecursionError) as err:
            raise HLError(f"{urlsplit(self.url).hostname} sent an answer HomeLink can't read") from err
        if not isinstance(data, list):
            raise HLError(f"{urlsplit(self.url).hostname} sent an unexpected answer. Is the address right?")
        return [row for row in data if isinstance(row, dict)]


@contextmanager
def plain_errors(who: str) -> Iterator[None]:
    """Turn every way a transfer can break into one readable error."""
    try:
        yield
    except HLError:
        raise
    except TimeoutError as err:
        raise HLError(f"{who} stopped answering") from err
    except (aiohttp.ClientError, OSError, ValueError) as err:
        raise HLError(f"The connection to {who} broke ({type(err).__name__})") from err


class Http:
    """HTTP client with an address policy, timeouts and size limits."""

    def __init__(self, guard: Guard) -> None:
        self.guard = guard
        self._sessions: dict[str, aiohttp.ClientSession] = {}
        self._slots = asyncio.Semaphore(16)

    def _session(self, policy: str) -> aiohttp.ClientSession:
        session = self._sessions.get(policy)
        if session is None or session.closed:
            connector = aiohttp.TCPConnector(resolver=_Resolver(self.guard, policy), use_dns_cache=False, limit=16)
            session = self._sessions[policy] = aiohttp.ClientSession(connector=connector, trust_env=False,
                                                                     cookie_jar=aiohttp.DummyCookieJar())
        return session

    async def close(self) -> None:
        for session in self._sessions.values():
            await session.close()

    def check_url(self, url: str, policy: str) -> str:
        try:
            parts = urlsplit(url)
            host = parts.hostname if parts.scheme in ("http", "https") and parts.port != 0 else None
        except ValueError:
            parts, host = urlsplit(""), None
        if not host or any(c.isspace() for c in url):
            raise HLError(f"“{url}” isn't a web address. It must look like http://192.168.1.50:8080 or https://example.com")
        if parts.username or parts.password:
            raise HLError("Put the user name and password in their own fields, not in the address")
        self.guard.check_name(host)
        try:  # aiohttp skips the resolver for plain IP addresses
            literal = str(ipaddress.ip_address(host))
        except ValueError:
            return url
        if not self.guard.allowed(literal, policy):
            raise Blocked(f"HomeLink is not allowed to contact {literal}")
        return url

    async def request(self, method: str, url: str, *, policy: str = LOCAL, headers: dict[str, str] | None = None,
                      json_body: Any = None, data: Any = None, timeout: float = 15, max_bytes: int = MAX_BODY,
                      redirects: int = 0, verify: bool = True) -> Reply:
        headers = dict(headers or {})
        origin = urlsplit(url)[:2]
        async with self._slots:
            for _ in range(redirects + 1):
                self.check_url(url, policy)
                try:
                    async with self._session(policy).request(
                        method, url, headers=headers, json=json_body, data=data, allow_redirects=False,
                        ssl=True if verify else False, timeout=aiohttp.ClientTimeout(total=timeout, connect=min(timeout, 10))) as resp:
                        if resp.status in (301, 302, 303, 307, 308) and redirects and resp.headers.get("Location"):
                            url = urljoin(url, resp.headers["Location"])
                            if urlsplit(url)[:2] != origin:
                                headers = {k: v for k, v in headers.items() if k.lower() not in ("authorization", "cookie")}
                            continue
                        body = bytearray()
                        async for chunk in resp.content.iter_chunked(65536):
                            body += chunk
                            if len(body) > max_bytes:
                                raise HLError(f"{urlsplit(url).hostname} sent more data than expected")
                        return Reply(resp.status, dict(resp.headers), bytes(body), url)
                except aiohttp.ClientConnectorCertificateError as err:
                    raise HLError(f"{urlsplit(url).hostname} has a certificate that can't be trusted") from err
                except aiohttp.ClientConnectorError as err:
                    if isinstance(err.__cause__, HLError):
                        raise err.__cause__ from None
                    raise HLError(f"Can't connect to {urlsplit(url).netloc}") from err
                except TimeoutError as err:
                    raise HLError(f"{urlsplit(url).netloc} didn't answer within {timeout:g} seconds") from err
                except (aiohttp.ClientError, ssl.SSLError, OSError) as err:
                    raise HLError(f"The connection to {urlsplit(url).netloc} failed ({type(err).__name__})") from err
            raise HLError(f"{urlsplit(url).hostname} redirects too many times")

    async def stream(self, method: str, url: str, **kw: Any) -> aiohttp.ClientResponse:
        """A raw streamed response for large files. The caller must release it."""
        policy, idle = kw.pop("policy", LOCAL), kw.pop("idle", 300)
        self.check_url(url, policy)
        try:
            with plain_errors(urlsplit(url).netloc):
                return await self._session(policy).request(method, url, allow_redirects=False,
                                                           timeout=aiohttp.ClientTimeout(total=None, connect=15, sock_read=idle), **kw)
        except HLError as err:
            if isinstance(err.__cause__, aiohttp.ClientConnectorError):
                raise (err.__cause__.__cause__ if isinstance(err.__cause__.__cause__, HLError) else HLError(f"Can't connect to {urlsplit(url).netloc}")) from None
            raise

    async def connect(self, host: str, port: int, *, policy: str = LOCAL, timeout: float = 8,
                      tls: ssl.SSLContext | None = None, sni: str | None = None):
        """Open a checked TCP (or TLS) connection."""
        last: Exception | None = None
        for _, address in await self.guard.resolve(host, port, policy):
            try:
                return await asyncio.wait_for(asyncio.open_connection(
                    address, port, ssl=tls, server_hostname=(sni or host) if tls else None), timeout)
            except ssl.SSLCertVerificationError:
                raise
            except (OSError, TimeoutError) as err:
                last = err
        raise HLError(f"Can't connect to {host}:{port}") from last
