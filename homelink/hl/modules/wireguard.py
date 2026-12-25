"""A WireGuard server inside HomeLink: makes the devices' profiles and shows who is connected."""
from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import ipaddress
import os
import re
import secrets
import time
from typing import Any

import segno

from ..net import LOCAL
from ..program import Program
from ..util import HLError, human_size, iso, now
from .base import ERROR, OK, SETUP, WARNING, Action, Field, Module, fact, step, table, when
from .ports import INTERNAL, RESTARTS, Net, home, if_taken, lookup, own_ports, public_host, set_ports

INSIDE = "51820/udp"                # the port inside the container, as config.yaml names it
APP = "a0d7b954_wireguard"          # the community app, which may already use the usual port
MTU = 1280                          # fits through every mobile network
KEEPALIVE = 25
HANDSHAKE, SILENCE = 190, 70        # seconds: a connected device is heard every 25 seconds
MOST = 50
ACCESS = {"home": "Your home network", "ha": "Only Home Assistant", "all": "Everything, internet too"}


class WireGuard(Module):
    id, tab, name = "wireguard", "networking", "WireGuard"
    about = "Reach your home from anywhere, without a cloud. HomeLink makes a profile for each phone or laptop and shows which ones are connected."
    rollback = "Turn this off. Every device is cut off, and the profiles work again when you turn it back on. “Close port” also closes the port in Home Assistant."
    check_every = 60
    fields = (
        Field("host", "Your public address", help="How your home is found on the internet, such as yourname.duckdns.org. It must lead straight to your home, so an address that goes through Cloudflare doesn't work here."),
        Field("port", "Port", "int", 51820, "The UDP port that your router forwards to Home Assistant.", min=1024, max=65535),
        Field("network", "VPN network", default="10.66.0.0/24", help="Addresses for your devices while they're connected. It must differ from your home network."),
        Field("home_networks", "Your home networks", "list", [], help="Leave this empty and HomeLink finds it by itself. Otherwise one per line, such as 192.168.1.0/24."),
        Field("dns", "DNS server", help="Such as your AdGuard or router address. Leave it empty to use Home Assistant's."),
    )
    actions = (
        Action("add", "Add device", (
            Field("name", "Device name", help="Such as Sam's phone"),
            Field("access", "It may reach", "select", "home", options=tuple(ACCESS.items()))),
               help="You get a QR code to scan and a profile to download."),
        Action("open_port", "Open port", confirm=True, needs_enabled=False),
        Action("close_port", "Close port", confirm=True, danger=True, needs_enabled=False),
        Action("profile", "New profile", (Field("id", "Device"),), confirm=True, row=True),
        Action("remove", "Remove", (Field("id", "Device"),), confirm=True, danger=True, row=True),
    )

    def __init__(self, core: Any) -> None:
        super().__init__(core)
        self.wg = Program("WireGuard", "homelink-wireguard", self.safe)
        self.found: list[Net] = []          # home networks the Supervisor told us about
        self.machine = ""                   # Home Assistant's own address at home
        self.mapped: int | None = None      # the port as it is open in Home Assistant now
        self.app = False                    # whether the separate WireGuard app runs as well
        self.asked = -1e9
        self.trouble = ""
        self.seen: dict[str, tuple[int, float]] = {}  # public key: bytes received, and when that last grew
        self.status: dict[str, dict[str, Any]] = {}
        self._changing = asyncio.Lock()

    # settings ------------------------------------------------------------------
    def validate(self, cfg: dict[str, Any]) -> dict[str, Any]:
        if host := cfg["host"]:
            cfg["host"] = public_host(host)
        net = self._net(cfg["network"])
        if not net.is_private or not 16 <= net.prefixlen <= 28:
            raise HLError("VPN network: use a private network from /16 to /28, such as 10.66.0.0/24")
        homes = [self._net(n) for n in cfg["home_networks"]]
        for home in homes:
            if not home.is_private or home.prefixlen < 8 or home.overlaps(INTERNAL) or home.is_loopback or home.is_link_local:
                raise HLError(f"{home} can't be a home network")
        if clash := next((n for n in [*(homes or self.found), INTERNAL] if n.overlaps(net)), None):
            raise HLError(f"VPN network: {net} overlaps with {clash}. Choose another one, such as 10.77.0.0/24.")
        cfg["network"], cfg["home_networks"] = str(net), [str(n) for n in homes]
        if cfg["dns"]:
            try:
                cfg["dns"] = str(ipaddress.ip_address(cfg["dns"]))
            except ValueError as err:
                raise HLError("DNS server: enter an address such as 192.168.1.1") from err
            if not self.core.guard.allowed(cfg["dns"], LOCAL):
                raise HLError("DNS server: that address can't be used")
        if any(self._number(d) >= net.num_addresses - 1 for d in self.devices):
            raise HLError("VPN network: it's too small for the devices you have")
        return cfg

    @staticmethod
    def _net(text: str) -> Net:
        try:
            return ipaddress.IPv4Network(text.strip(), strict=False)
        except ValueError as err:
            raise HLError(f"“{text[:60]}” isn't a network such as 192.168.1.0/24") from err

    def missing(self) -> str:
        return "" if self.cfg["host"] else "Fill in your public address under Settings, and save"

    async def start(self) -> None:
        if not self.running and self.core.store.enabled(self.id) and not self.state.get("suggested"):
            await self._suggest()
        await super().start()

    async def _suggest(self) -> None:
        """The first time, stay out of the way of the separate WireGuard app. The Supervisor tells its port, but rightly keeps its settings to itself."""
        try:
            info = await self.core.sup.app(APP)
        except HLError:
            return
        cfg = self.cfg
        if self._taken(info) == cfg["port"]:
            self.core.store.update(self.id, config={**cfg, "port": cfg["port"] + 1})
        self.state["suggested"] = True
        self.save_state()

    @staticmethod
    def _taken(info: dict[str, Any] | None) -> int | None:
        if not info or info.get("state") != "started":
            return None
        return (info.get("network") or {INSIDE: 51820}).get(INSIDE)

    # devices ----------------------------------------------------------------------
    @property
    def devices(self) -> list[dict[str, Any]]:
        return self.state.setdefault("devices", [])

    @staticmethod
    def _number(device: dict[str, Any]) -> int:
        return int(device["number"])

    def _device(self, ident: str) -> dict[str, Any]:
        if found := next((d for d in self.devices if d["id"] == ident), None):
            return found
        raise HLError("That device doesn't exist any more")

    def _address(self, number: int) -> str:
        return str(self._net(self.cfg["network"])[number])

    def _address6(self, number: int) -> str:
        """An address of our own for IPv6, so “Everything” really is everything and nothing slips past the VPN."""
        return str(ipaddress.IPv6Address(b"\xfd" + hashlib.sha256(self.state["public"].encode()).digest()[:7] + number.to_bytes(8, "big")))

    @property
    def homes(self) -> list[Net]:
        return [self._net(n) for n in self.cfg["home_networks"]] or self.found

    def _networks(self, access: str) -> list[str]:
        if access == "ha":
            return [f"{self.machine}/32"] if self.machine else []
        return [str(n) for n in self.homes]

    def _peers(self) -> list[dict[str, Any]]:
        return [{"public": d["public"], "shared": self.secret(f"shared_{d['id']}"), "address": self._address(self._number(d)), "address6": self._address6(self._number(d)),
                 "networks": self._networks(d["access"]), "internet": d["access"] == "all", "endpoint": d.get("endpoint", "") if self.mapped else ""} for d in self.devices]  # a closed port means closed: no calling out either

    async def _apply(self) -> None:
        dns = self.cfg["dns"]
        await self.wg.ask("apply", private=self.secret("server_key"), port=int(os.environ.get("HL_WIREGUARD_PORT", "51820")), mtu=MTU, address=self._address(1), address6=self._address6(1),
                          dns=[f"[{dns}]:53" if ":" in dns else f"{dns}:53"] if dns else [], blocked=[self.cfg["network"]], peers=self._peers())

    # life cycle --------------------------------------------------------------------
    async def on_start(self) -> None:
        self.trouble, self.asked = "", -1e9
        try:
            await self._look()
        except HLError as err:
            self.log.info("%s", self.safe(err))
        await self._run()
        self.spawn(self._watch(), "status")

    async def on_stop(self) -> None:
        self._note_seen()
        await self.wg.stop()
        self.status, self.seen = {}, {}

    async def _run(self) -> None:
        await self.wg.start()
        if not self.secret("server_key"):
            keys = await self.wg.ask("keys")
            self.core.store.set_secret(self.id, "server_key", keys["private"])
            self.state["public"] = keys["public"]
            self.save_state()
        await self._apply()

    async def _look(self) -> None:
        """Our own port, and the network at home."""
        if time.monotonic() - self.asked < 20:
            return
        self.mapped = (await own_ports(self.core)).get(INSIDE)
        self.app = self._taken(await self.core.sup.app(APP)) is not None
        found, machine = await home(self.core)
        if found:
            changed = (found, machine) != (self.found, self.machine)
            self.found, self.machine = found, machine
            if changed and self.wg.running and self.state.get("public"):
                await self._apply()
        self.asked = time.monotonic()

    async def _watch(self) -> None:
        pause = max(5 * self.core.poll, 0.05)
        while True:
            await asyncio.sleep(pause)
            try:
                async with self._changing:
                    if not self.wg.running:
                        self.log.warning("WireGuard stopped, so HomeLink starts it again")
                        await self._run()
                    self.status = (await self.wg.ask("status"))["peers"]
                back, self.trouble = bool(self.trouble), ""
            except HLError as err:
                fresh, self.trouble = not self.trouble, self.safe(err)
                self.status = {}
                if fresh:
                    await self.refresh()
                await asyncio.sleep(pause * 4)
                continue
            before = [d["id"] for d in self.devices if self.connected(d)]
            for key, peer in self.status.items():
                if peer["received"] != self.seen.get(key, (0, 0.0))[0]:
                    self.seen[key] = (peer["received"], time.monotonic())
            after = [d["id"] for d in self.devices if self.connected(d)]
            self._note_seen(force=set(before) != set(after))
            if back or before != after or self.health.message != self._summary() and self.health.state == OK:
                await self.refresh()

    def _note_seen(self, force: bool = False) -> None:
        """Remember when each device was last here. Not at every packet: that would wear out the disk."""
        changed = False
        for d in self.devices:
            if self.connected(d):
                old = d.get("seen")
                if force or not old or now() - dt.datetime.fromisoformat(old) > dt.timedelta(minutes=10):
                    d["seen"], changed = iso(), True
                if (where := self.status[d["public"]]["endpoint"]) != d.get("endpoint"):
                    d["endpoint"] = where  # so HomeLink can greet it after a restart
                    changed = True
                if not d.get("outside") and self._place(d)[0] == "Away":
                    d["outside"] = changed = True
        if changed:
            self.save_state()

    def connected(self, device: dict[str, Any]) -> bool:
        peer = self.status.get(device["public"])
        _size, last = self.seen.get(device["public"], (0, -1e9))
        return bool(peer and peer["handshake"] and time.time() - peer["handshake"] < HANDSHAKE and time.monotonic() - last < SILENCE)

    def _place(self, device: dict[str, Any]) -> tuple[str, str]:
        text = (self.status.get(device["public"]) or {}).get("endpoint", "")
        host = text.rsplit(":", 1)[0].strip("[]").split("%")[0]
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            return "", ""
        return "Away" if ip.is_global else "At home", str(ip)

    # what the dashboard shows ---------------------------------------------------------
    def _summary(self) -> str:
        if not self.devices:
            return "Ready. Press “Add device” for your first phone or laptop."
        count = sum(self.connected(d) for d in self.devices)
        return f"{count} of {len(self.devices)} devices connected" if len(self.devices) > 1 else f"{self.devices[0]['name']} is {'connected' if count else 'not connected'}"

    async def check(self) -> tuple[str, str]:
        if self.trouble or not self.wg.running:
            return ERROR, self.trouble or "WireGuard isn't running"
        await self._look()
        if self.mapped is None:
            return SETUP, "Press “Open port” once, so your devices can get in"
        if self.mapped != self.cfg["port"]:
            return SETUP, f"Port {self.mapped} is open and your settings say {self.cfg['port']}. Press “Open port” to change it."
        if not self.homes:
            return WARNING, "HomeLink can't find your home network. Fill it in under Settings."
        if clash := next((n for n in self.homes if n.overlaps(self._net(self.cfg["network"]))), None):
            return ERROR, f"Your VPN network overlaps with your home network {clash}. Choose another one under Settings, such as 10.77.0.0/24."
        return OK, self._summary()

    def _old(self, device: dict[str, Any]) -> bool:
        return device.get("made") != self._mark(device["access"])

    def _mark(self, access: str) -> str:
        cfg = self.cfg
        return hashlib.sha256(repr((cfg["host"], cfg["port"], cfg["network"], [] if access == "all" else self._networks(access), access == "all" or bool(cfg["dns"]))).encode()).hexdigest()[:12]

    async def details(self) -> dict[str, Any]:
        rows = []
        for d in self.devices:
            live = self.connected(d)
            place, address = self._place(d) if live else ("", "")
            peer = self.status.get(d["public"]) or {}
            rows.append({"cells": [d["name"], {"dot": "ok" if live else "error", "text": "Connected" if live else "Not connected"}, f"{place} ({address})" if place else "—",
                                   "Now" if live else when(d.get("seen"), "Never"),
                                   f"{human_size(peer.get('sent', 0))} down, {human_size(peer.get('received', 0))} up", ACCESS[d["access"]]],
                         "actions": [{"id": "profile", "label": "New profile", "params": {"id": d["id"]}}, {"id": "remove", "label": "Remove", "params": {"id": d["id"]}}]})
        notes = []
        if old := [d["name"] for d in self.devices if self._old(d)]:
            notes.append(f"Your settings have changed since you made the profile for {', '.join(old)}. Press “New profile” there, or it may not connect.")
        if self.machine and not any(d.get("outside") for d in self.devices):
            notes.append(f"In your router, forward UDP port {self.cfg['port']} to {self.machine}, port {self.cfg['port']}. Without that it only works at home.")
        if self.app:
            notes.append("The separate WireGuard app is running too. HomeLink doesn't need it. Once your devices are green here, you can uninstall that app.")
        notes.append("A device turns red about a minute after it leaves.")
        return {"facts": [fact("Your public address", f"{self._endpoint()}"), fact("Home network", ", ".join(map(str, self.homes)) or "Not found")],
                "tables": [table("Devices", ["Device", "Status", "Where", "Last seen", "Traffic", "May reach"], rows, "No devices yet")], "notes": notes}

    def _endpoint(self) -> str:
        host = self.cfg["host"]
        return f"[{host}]:{self.cfg['port']}" if ":" in host else f"{host}:{self.cfg['port']}"

    async def test(self) -> list[dict[str, Any]]:
        self.asked = -1e9
        await self._look()
        port = self.cfg["port"]
        steps = [step("WireGuard", self.wg.running and not self.trouble, self.trouble or "It runs"),
                 step("Port in Home Assistant", self.mapped == port, f"UDP port {port} is open" if self.mapped == port else "Press “Open port”")]
        if self.mapped == port and self.machine:
            good = await self._probe(f"{self.machine}:{port}")
            steps.append(step("At home", good or None, "A test device could connect" if good else "The test device got no answer. Try it with your phone on Wi-Fi."))
        host = self.cfg["host"]
        if not (address := await lookup(host)):
            return [*steps, step("Public address", False, f"{host} can't be found")]
        if not ipaddress.ip_address(address).is_global:
            return [*steps, step("Public address", False, f"{host} points to {address}, which only works at home")]
        steps.append(step("Public address", True, f"{host} points to {address}"))
        if self.mapped == port:
            good = await self._probe(f"[{address}]:{port}" if ":" in address else f"{address}:{port}")
            before = next((d["name"] for d in self.devices if d.get("outside")), "")
            steps.append(step("Through your router", True if good or before else None, "A test device could connect" if good else f"{before} has connected from outside" if before else
                              f"No answer. Your router doesn't forward UDP port {port} to {self.machine} yet, or it can't be tested from inside. Try your phone with Wi-Fi off."))
        return steps

    async def _probe(self, endpoint: str) -> bool:
        try:
            await self.wg.ask("probe", timeout=12, endpoint=endpoint, seconds=6)
            return True
        except HLError:
            return False

    # actions ------------------------------------------------------------------------------
    async def preview(self, action: str, params: dict[str, Any], user: str) -> str:
        if action in ("open_port", "close_port"):
            if not self.core.store.enabled(self.id) and action == "open_port":
                raise HLError("Turn on WireGuard first")
            if action == "close_port":
                return "Close the WireGuard port in Home Assistant. No device can connect any more. " + RESTARTS
            port = self.cfg["port"]
            if self._taken(await self.core.sup.app(APP)) == port:
                raise HLError(f"The WireGuard app already uses port {port}. Choose another port under Settings, or stop that app first.")
            return (f"Open UDP port {port} on Home Assistant for WireGuard. It only answers devices that you add here. {RESTARTS}\n\n"
                    f"{if_taken(f'port {port}', INSIDE)}")
        device = self._device(params["id"])
        if action == "remove":
            return f"Remove {device['name']}. It is cut off at once, and its profile never works again."
        return f"Make a new profile for {device['name']}. The one it has now stops working at once."

    async def act(self, action: str, params: dict[str, Any], user: str) -> dict[str, Any] | str:
        if action in ("open_port", "close_port"):
            return await set_ports(self.core, {INSIDE: self.cfg["port"] if action == "open_port" else None})
        async with self._changing:
            if action == "add":
                return await self._add(params["name"], params["access"])
            device = self._device(params["id"])
            if action == "remove":
                self.state["devices"] = [d for d in self.devices if d["id"] != device["id"]]
                await self._apply()
                self.core.store.set_secret(self.id, f"shared_{device['id']}", "")
                self.save_state()
                return f"{device['name']} is removed"
            return await self._profile(device)

    async def _add(self, name: str, access: str) -> dict[str, Any]:
        name = " ".join(name.split())
        if not 1 <= len(name) <= 32:
            raise HLError("Give the device a name of at most 32 characters")
        if any(d["name"].lower() == name.lower() for d in self.devices):
            raise HLError(f"There already is a device called {name}")
        used = {self._number(d) for d in self.devices}
        number = next((n for n in range(2, min(self._net(self.cfg["network"]).num_addresses - 1, 65535)) if n not in used), None)
        if number is None or len(self.devices) >= MOST:
            raise HLError("There is no room for another device")
        device = {"id": secrets.token_hex(4), "name": name, "access": access, "number": number, "created": iso()}
        return await self._profile(device)

    async def _profile(self, device: dict[str, Any]) -> dict[str, Any]:
        """New keys for a device. The private one goes into the profile and is never stored."""
        networks = self._networks(device["access"])
        if not networks:
            raise HLError("HomeLink can't find your home network. Fill it in under Settings first.")
        keys = await self.wg.ask("keys")
        old, slot, before = [dict(d) for d in self.devices], f"shared_{device['id']}", self.secret(f"shared_{device['id']}")
        fresh = {**{k: v for k, v in device.items() if k not in ("seen", "outside", "endpoint")}, "public": keys["public"], "made": self._mark(device["access"])}
        self.core.store.set_secret(self.id, slot, keys["shared"])
        self.state["devices"] = [fresh if d["id"] == device["id"] else d for d in self.devices] if any(d["id"] == device["id"] for d in old) else [*self.devices, fresh]
        try:
            await self._apply()
        except HLError:
            self.state["devices"] = old
            self.core.store.set_secret(self.id, slot, before)
            raise
        self.save_state()
        everything, server = device["access"] == "all", self._address(1)
        own = [f"{self._address(self._number(device))}/32", *([f"{self._address6(self._number(device))}/128"] if everything else [])]
        text = "\n".join([
            "[Interface]", f"PrivateKey = {keys['private']}", f"Address = {', '.join(own)}", *([f"DNS = {server}"] if everything or self.cfg["dns"] else []), f"MTU = {MTU}", "",
            "[Peer]", f"PublicKey = {self.state['public']}", f"PresharedKey = {keys['shared']}", f"Endpoint = {self._endpoint()}",
            f"AllowedIPs = {'0.0.0.0/0, ::/0' if everything else ', '.join([f'{server}/32', *networks])}", f"PersistentKeepalive = {KEEPALIVE}", ""])
        code = segno.make(text, error="l", micro=False)
        # WireGuard names the connection after the file, and allows 15 plain characters.
        file = re.sub(r"[^A-Za-z0-9]+", "-", device["name"]).strip("-")[:15].strip("-") or "homelink"
        return {"message": f"This is the profile for {device['name']}. Install the WireGuard app on it, then scan this code there, or save the file on that device and open it with WireGuard.\n\n"
                           "HomeLink doesn't keep the private key, so you see this only once. Lost it? Press “New profile”.",
                "qr": ["".join("1" if dot else "0" for dot in row) for row in code.matrix], "file": {"name": f"{file}.conf", "text": text, "type": "application/octet-stream"}, "hidden": text}
