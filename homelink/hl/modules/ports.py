"""Opening and closing HomeLink's own ports, and finding out where home is."""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import socket
from typing import TYPE_CHECKING, Any

from ..util import HLError, valid_hostname

if TYPE_CHECKING:
    from ..core import Core

Net = ipaddress.IPv4Network
INTERNAL = ipaddress.ip_network("172.30.32.0/23")  # Home Assistant's own network for apps
RESTARTS = "HomeLink restarts for this, which takes about half a minute."


async def own_ports(core: Core) -> dict[str, int | None]:
    """HomeLink's ports as they are open in Home Assistant now."""
    return (await core.sup.call("GET", "/addons/self/info")).get("network") or {}


async def set_ports(core: Core, wanted: dict[str, int | None]) -> str:
    """The Supervisor lets every app change its own ports. It takes a restart to use them."""
    ports = await own_ports(core)
    if missing := set(wanted) - set(ports):
        raise HLError(f"Home Assistant doesn't know port {min(missing)} yet. Update HomeLink on its app page first.")
    if all(ports[k] == v for k, v in wanted.items()):
        return "Nothing to change"
    await core.sup.call("POST", "/addons/self/options", {"network": {**ports, **wanted}})

    async def restart() -> None:
        await asyncio.sleep(1.5 * core.poll)
        try:
            await core.sup.call("POST", "/addons/self/restart", timeout=120)
        except HLError as err:
            logging.getLogger("homelink").warning("HomeLink couldn't restart itself. Restart it on its app page. %s", err)
    core.keep(asyncio.create_task(restart()))
    return "HomeLink restarts now. This page works again in about half a minute."


def if_taken(ports: str, inside: str) -> str:
    return (f"If HomeLink doesn't come back, something else uses {ports}. Then open HomeLink under Settings → Apps → Configuration, "
            f"and give {inside} another number under Network.")


async def home(core: Core) -> tuple[list[Net], str]:
    """The networks at home and Home Assistant's own address there."""
    found, machine = [], ""
    cards = (await core.sup.call("GET", "/network/info")).get("interfaces") or []
    for card in sorted(cards, key=lambda c: not c.get("primary")):
        for text in ((card.get("ipv4") or {}).get("address") or []) if card.get("enabled", True) else []:
            try:
                own = ipaddress.IPv4Interface(text)
            except ValueError:
                continue
            if own.is_private and not own.network.overlaps(INTERNAL) and not own.is_loopback and not own.is_link_local:
                found.append(own.network)
                machine = machine or str(own.ip)
    return found, machine


def public_host(text: str) -> str:
    """What someone typed as the address of home: a name or an address, without https:// or a port."""
    host = re.sub(r"^\w+://", "", text.strip()).split("/")[0]
    host = re.sub(r"^\[(.+)\](:\d+)?$", r"\1", host) if host.startswith("[") else re.sub(r"^([^:]+):\d+$", r"\1", host)
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        return valid_hostname(host)


async def lookup(host: str) -> str:
    """The address behind a name, or an empty string."""
    try:
        found: Any = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(host, 0, type=socket.SOCK_DGRAM), 10)
        return str(found[0][4][0]).split("%")[0]
    except (OSError, TimeoutError):
        return ""
