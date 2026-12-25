"""HomeLink's own TURN server: camera video away from home, without anybody else's server."""
from __future__ import annotations

import asyncio
import datetime as dt
import ipaddress
import json
import os
import secrets
import time
from typing import Any
from urllib.parse import urlsplit

from .. import stun
from ..net import LOCAL
from ..program import Program
from ..util import HLError, human_size, iso
from .base import ERROR, OK, SETUP, WARNING, Action, Field, Module, attempt, fact, step, when
from .ports import INTERNAL, RESTARTS, home, if_taken, lookup, own_ports, public_host, set_ports

UDP, TCP = "3478/udp", "3478/tcp"  # the ports inside the container, as config.yaml names them
FIXED = "homeassistant"            # the user for Home Assistant's settings, whose password doesn't run out


class Turn(Module):
    id, tab, name = "turn", "cameras", "TURN server"
    about = "Brings live camera video to your phone when you're away from home. It runs in HomeLink, so no video passes through anybody else's server."
    rollback = "Turn this off. Away from home, cameras then need WireGuard again. “Close port” also closes the port in Home Assistant. If you added it to configuration.yaml, take those lines out."
    check_every = 60
    fields = (
        Field("host", "Your public address", help="Leave empty to use the one from the WireGuard card. It must lead straight to your home, such as yourname.duckdns.org, and not through Cloudflare."),
        Field("port", "Port", "int", 3478, "Your router forwards this port to Home Assistant, for UDP and TCP.", min=1024, max=65535),
        Field("reach", "Other camera servers", "list", [], help="Your Vigilume or go2rtc server and Home Assistant itself are allowed already. Add the address of another one only if you have it, such as 192.168.1.70."),
    )
    actions = (
        Action("open_port", "Open port", confirm=True, needs_enabled=False),
        Action("close_port", "Close port", confirm=True, danger=True, needs_enabled=False),
        Action("ha", "Use in Home Assistant"),
        Action("password", "New password", confirm=True, danger=True),
    )

    def __init__(self, core: Any) -> None:
        super().__init__(core)
        self.program = Program("TURN", "homelink-turn", self.safe)
        self.machine, self.mapped = "", (None, None)
        self.asked = -1e9
        self.trouble = ""
        self.peers: list[str] = []
        self.status: dict[str, Any] = {}
        self.in_ha: bool | None = None
        self._changing = asyncio.Lock()

    # settings ----------------------------------------------------------------------
    def validate(self, cfg: dict[str, Any]) -> dict[str, Any]:
        if cfg["host"]:
            cfg["host"] = public_host(cfg["host"])
        reach = []
        for text in cfg["reach"]:
            try:
                ip = ipaddress.IPv4Address(text)
            except ValueError as err:
                raise HLError(f"“{text[:60]}” isn't an address such as 192.168.1.70") from err
            if not self.core.guard.allowed(str(ip), LOCAL) or not ip.is_private or ip in INTERNAL:
                raise HLError(f"{ip} can't be a camera server at home")
            reach.append(str(ip))
        cfg["reach"] = reach
        return cfg

    @property
    def host(self) -> str:
        return self.cfg["host"] or self.core.modules["wireguard"].cfg["host"]

    def missing(self) -> str:
        return "" if self.host else "Fill in your public address under Settings, and save"

    # life cycle ----------------------------------------------------------------------
    async def on_start(self) -> None:
        self.trouble, self.asked, self.in_ha = "", -1e9, None
        for key in ("secret", "fixed"):
            if not self.secret(key):
                self.core.store.set_secret(self.id, key, secrets.token_urlsafe(32))
        try:
            await self._look()
        except HLError as err:
            self.log.info("%s", self.safe(err))
        await self.program.start()
        await self._apply()
        self.spawn(self._watch(), "status")

    async def on_stop(self) -> None:
        await self.program.stop()
        self.status, self.peers = {}, []

    async def _look(self) -> None:
        if time.monotonic() - self.asked < 20:
            return
        ports = await own_ports(self.core)
        self.mapped = (ports.get(UDP), ports.get(TCP))
        self.machine = (await home(self.core))[1] or self.machine
        self.asked = time.monotonic()

    async def _reachable(self) -> list[str]:
        """The only places video may come from. Everything else at home stays closed, even for someone who has a password."""
        cameras, found = self.core.modules["cameras"].cfg, [self.machine, *self.cfg["reach"]]
        for key in ("vigilume", "go2rtc"):
            if host := urlsplit(cameras[key]).hostname if cameras[key] else "":
                found.append(await lookup(host))
        return sorted({a for a in found if a and ":" not in a and ipaddress.ip_address(a).is_private and ipaddress.ip_address(a) not in INTERNAL})

    async def _apply(self) -> None:
        self.peers = await self._reachable()
        await self.program.ask("apply", port=int(os.environ.get("HL_TURN_PORT", "3478")), secret=self.secret("secret"), users={FIXED: self.secret("fixed")}, peers=self.peers)

    async def _watch(self) -> None:
        pause, rounds = max(5 * self.core.poll, 0.05), 0
        while True:
            await asyncio.sleep(pause)
            rounds += 1
            try:
                async with self._changing:
                    if not self.program.running:
                        self.log.warning("TURN stopped, so HomeLink starts it again")
                        await self.program.start()
                        await self._apply()
                    elif rounds % 6 == 0 and await self._reachable() != self.peers:  # your camera address changed
                        await self._apply()
                    self.status = await self.program.ask("status")
                back, self.trouble = bool(self.trouble), ""
                last = self.status.get("last") or ""
                if last and ipaddress.ip_address(last).is_global and not self.state.get("outside"):
                    self.state["outside"] = iso()
                    self.save_state()
                if back:
                    await self.refresh()
            except HLError as err:
                fresh, self.trouble, self.status = not self.trouble, self.safe(err), {}
                if fresh:
                    await self.refresh()
                await asyncio.sleep(pause * 4)

    # for the cameras ---------------------------------------------------------------------
    @property
    def ready(self) -> bool:
        return self.running and self.program.running and not self.trouble and self.mapped == (self.cfg["port"],) * 2

    def _urls(self) -> list[str]:
        where = f"{self.host}:{self.cfg['port']}"
        return [f"turn:{where}?transport=udp", f"turn:{where}?transport=tcp"]

    def ice(self) -> list[dict[str, Any]]:
        """What a browser needs to use it, with a password that stops working by itself."""
        if not self.ready:
            return []
        user, password = stun.short_lived(self.secret("secret"))
        return [{"urls": self._urls(), "username": user, "credential": password}]

    # what the dashboard shows ---------------------------------------------------------------
    async def check(self) -> tuple[str, str]:
        if self.trouble or not self.program.running:
            return ERROR, self.trouble or "TURN isn't running"
        await self._look()
        port = self.cfg["port"]
        if self.mapped == (None, None):
            return SETUP, "Press “Open port” once, so your phone can get in"
        if self.mapped != (port, port):
            return SETUP, f"Port {port} isn't open for both UDP and TCP. Press “Open port”."
        if ":" in self.host:
            return ERROR, "Use a name or an IPv4 address as your public address"
        if not self.peers:
            return WARNING, "HomeLink can't find a camera server at home"
        self.in_ha = await self._used_by_ha()
        count = self.status.get("open", 0)
        return OK, f"{count} connection{'' if count == 1 else 's'} now" if count else "Ready"

    async def _used_by_ha(self) -> bool | None:
        try:
            servers = await self.core.ha.ws1({"type": "web_rtc/ice_servers"})
        except HLError:
            return None
        ours = f"turn:{self.host}:{self.cfg['port']}"
        flat = [u for s in servers or [] if isinstance(s, dict) for u in (s["urls"] if isinstance(s.get("urls"), list) else [s.get("urls")])]
        return any(str(u).split("?")[0].lower() == ours for u in flat)

    async def details(self) -> dict[str, Any]:
        port, last = self.cfg["port"], self.status.get("last_at")
        notes = []
        if self.machine and not self.state.get("outside"):
            notes.append(f"In your router, forward port {port} to {self.machine}, port {port}, for both UDP and TCP. Without that it only works at home.")
        notes.append("The cameras in HomeLink use it by themselves." if self.core.modules["cameras"].running else "Turn on Cameras too. They use this by themselves.")
        if self.in_ha is False:
            notes.append("Home Assistant's own dashboards don't use it yet. Press “Use in Home Assistant” to see how.")
        return {"facts": [fact("Address", f"{self.host}:{port}"), fact("Leads only to", ", ".join(self.peers)),
                          fact("Home Assistant's dashboards", {True: "Use it", False: "Don't use it yet", None: "Can't tell"}[self.in_ha]),
                          fact("Last used", when(iso(dt.datetime.fromtimestamp(last, dt.UTC)) if last else None, "Not since HomeLink started")),
                          fact("Video passed on", human_size(self.status.get("bytes", 0)))],
                "notes": notes}

    async def test(self) -> list[dict[str, Any]]:
        self.asked = -1e9
        await self._look()
        port, guard = self.cfg["port"], self.core.guard
        good = self.mapped == (port, port)
        steps = [step("TURN server", self.program.running and not self.trouble, self.trouble or "It runs"),
                 step("Port in Home Assistant", good, f"Port {port} is open for UDP and TCP" if good else "Press “Open port”")]
        user, password = stun.short_lived(self.secret("secret"), seconds=60)
        if good and self.machine:
            async def refused() -> str:
                try:
                    await stun.probe(guard, f"turn:{self.machine}:{port}", LOCAL, user, "wrong")
                except HLError as err:
                    if "refused the password" in str(err):
                        return "A wrong password is refused"
                    raise
                raise HLError("It accepted a wrong password. Turn it off and tell the maker of HomeLink.")
            inside, _ = await attempt("At home", stun.probe(guard, f"turn:{self.machine}:{port}", LOCAL, user, password), lambda _t: "It gives a camera connection")
            steps.append(inside if inside["ok"] else {**inside, "ok": None, "detail": "No answer from here. Try it with your phone."})
            if inside["ok"]:
                steps.append((await attempt("Strangers", refused(), str))[0])
        if not (address := await lookup(self.host)):
            return [*steps, step("Public address", False, f"{self.host} can't be found")]
        if not ipaddress.ip_address(address).is_global:
            return [*steps, step("Public address", False, f"{self.host} points to {address}, which only works at home")]
        steps.append(step("Public address", True, f"{self.host} points to {address}"))
        if good and ":" not in address:
            outside, _ = await attempt("Through your router", stun.probe(guard, f"turn:{address}:{port}", LOCAL, user, password), lambda _t: "It gives a camera connection")
            if not outside["ok"]:
                outside = step("Through your router", True, "It has been used from outside") if self.state.get("outside") else step(
                    "Through your router", None, f"No answer. Your router doesn't forward UDP port {port} to {self.machine} yet, or it can't be tested from inside. Try a camera on your phone with Wi-Fi off.")
            steps.append(outside)
        return steps

    # actions ----------------------------------------------------------------------------------
    async def preview(self, action: str, params: dict[str, Any], user: str) -> str:
        port = self.cfg["port"]
        if action == "close_port":
            return "Close the TURN port in Home Assistant. Away from home, cameras then need WireGuard. " + RESTARTS
        if action == "password":
            return "Make new passwords. Cameras that are playing away from home stop, and Home Assistant's dashboards need the new lines in configuration.yaml."
        if not self.core.store.enabled(self.id):
            raise HLError("Turn on the TURN server first")
        return (f"Open port {port} for UDP and TCP on Home Assistant. It only answers with a password from HomeLink, and leads only to your camera servers. {RESTARTS}\n\n"
                f"{if_taken(f'port {port}', '3478')}")

    async def act(self, action: str, params: dict[str, Any], user: str) -> dict[str, Any] | str:
        if action in ("open_port", "close_port"):
            port = self.cfg["port"] if action == "open_port" else None
            return await set_ports(self.core, {UDP: port, TCP: port})
        if action == "password":
            async with self._changing:
                for key in ("secret", "fixed"):
                    self.core.store.set_secret(self.id, key, secrets.token_urlsafe(32))
                await self.program.start()
                await self._apply()
            return "Done. If Home Assistant's dashboards used it, press “Use in Home Assistant” for the new lines."
        lines = ["web_rtc:", "  ice_servers:", f"    - url: stun:{self.host}:{self.cfg['port']}", "    - url:", *(f"        - {json.dumps(u)}" for u in self._urls()),
                 f"      username: {FIXED}", f"      credential: {json.dumps(self.secret('fixed'))}"]
        return {"message": "This lets the cameras on Home Assistant's own dashboards use the TURN server too.\n\nAdd these lines to configuration.yaml and restart Home Assistant. "
                           "If it already has a web_rtc part, add only the lines below ice_servers to it. The password is only for this server.", "text": "\n".join(lines)}
