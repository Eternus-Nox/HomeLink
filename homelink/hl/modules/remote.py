"""Cloudflare Tunnel, remote reachability checks, and failover between addresses."""
from __future__ import annotations

import asyncio
import ipaddress
import os
import re
import shutil
import socket
import time
from collections import deque
from typing import Any

from ..net import PUBLIC
from ..util import HLError, iso, lines, valid_hostname
from .base import ERROR, OK, STARTING, WARNING, Action, Field, Module, attempt, fact, step, table

METRICS_PORT = int(os.environ.get("HL_TUNNEL_METRICS_PORT", "20241"))
GLOBALPING = "https://api.globalping.io/v1/measurements"


class Unclear(HLError):
    """The checking service had a problem, so nothing is known about the address itself."""


async def outside_check(core: Any, hostname: str, path: str = "/manifest.json") -> tuple[bool, str]:
    """Ask Globalping's public probes to open the address, so the answer really comes from outside this house."""
    body = {"type": "http", "target": hostname, "limit": 3,
            "measurementOptions": {"protocol": "HTTPS", "request": {"path": path, "method": "GET"}}}
    try:
        reply = await core.http.request("POST", GLOBALPING, policy=PUBLIC, json_body=body, timeout=15)
    except HLError as err:
        raise Unclear(f"The outside checking service can't be reached: {err}") from err
    if reply.status == 429:
        raise Unclear("The outside checking service is busy. Try again later.")
    if reply.status not in (200, 202):
        raise Unclear(f"The outside checking service answered with error {reply.status}")
    ident = str(reply.json().get("id", ""))
    if not re.fullmatch(r"[A-Za-z0-9_-]{4,64}", ident):
        raise Unclear("The outside checking service sent an answer HomeLink can't read")
    data: dict[str, Any] = {}
    for _ in range(20):
        await asyncio.sleep(core.poll)
        try:
            data = (await core.http.request("GET", f"{GLOBALPING}/{ident}", policy=PUBLIC)).json()
        except HLError as err:
            raise Unclear(f"The outside checking service stopped answering: {err}") from err
        if data.get("status") != "in-progress":
            break
    results = data.get("results") or []
    good = [r for r in results if 200 <= int((r.get("result") or {}).get("statusCode") or 0) < 400]
    places = ", ".join(str((r.get("probe") or {}).get("country", "?")) for r in results)
    if not results:
        raise Unclear("No outside probe answered")
    return len(good) * 2 > len(results), f"{len(good)} of {len(results)} outside locations could open it ({places})"


async def is_home_assistant(core: Any, base: str, policy: str) -> str:
    """Open the address and make sure Home Assistant is what answers."""
    reply = await core.http.request("GET", base.rstrip("/") + "/manifest.json", policy=policy, redirects=2, timeout=12)
    if reply.status == 400:
        raise HLError("Home Assistant doesn't trust the tunnel yet. Add 172.30.33.0/24 as a trusted proxy under Settings → System → Network.")
    if reply.status == 403 and reply.body.strip() == b"403: Forbidden":  # Home Assistant's own words, not Cloudflare's
        raise HLError("Home Assistant has banned your home's internet address, because somebody here typed a wrong password too often. "
                      "Take the address out of ip_bans.yaml in Home Assistant's config folder and restart Home Assistant.")
    if reply.status in (502, 503, 504, 530):
        raise HLError(f"The address works, but nothing answers behind it (error {reply.status})")
    if not reply.ok:
        raise HLError(f"It answered with error {reply.status}")
    name = reply.json().get("name") if "json" in reply.headers.get("Content-Type", "json") else None
    if name != "Home Assistant":
        raise HLError("Something else than Home Assistant answered, perhaps a login page in front of it")
    return "Home Assistant answered"


class Tunnel(Module):
    id, tab, name = "tunnel", "remote", "Cloudflare Tunnel"
    about = "Reach Home Assistant from anywhere through your own domain, without opening a port on your router."
    rollback = ("Turn this off: the tunnel closes within seconds and nothing at home stays reachable through it. "
                "To undo it completely, also delete the tunnel in Cloudflare and take 172.30.33.0/24 out of the trusted proxies.")
    check_every = 30
    fields = (
        Field("hostname", "Public address", "host", help="The name you gave the tunnel in Cloudflare, such as ha.example.com"),
        Field("token", "Tunnel token", "secret", help="From Cloudflare: Zero Trust → Networks → Tunnels → your tunnel"),
        Field("protocol", "Connection type", "select", "auto", options=(("auto", "Automatic"), ("quic", "QUIC"), ("http2", "HTTP/2"))),
        Field("outside_check", "Check from outside", "bool", False,
              help="Asks the free Globalping service to open your address from three places. It gets to see the address, nothing else."),
    )
    actions = (Action("restart", "Restart tunnel"),)

    def __init__(self, core: Any) -> None:
        super().__init__(core)
        self.proc: asyncio.subprocess.Process | None = None
        self.output: deque[str] = deque(maxlen=200)
        self.restarts, self.last_exit, self.connections = 0, "", 0
        self._kick = asyncio.Event()
        self._began = 0.0
        self._address_ok: bool | str = False
        self._address_time = 0.0

    def validate(self, cfg: dict[str, Any]) -> dict[str, Any]:
        if cfg["hostname"]:
            cfg["hostname"] = valid_hostname(cfg["hostname"])
        return cfg

    def missing(self) -> str:
        if not self.secret("token"):
            return "Add the tunnel token"
        return "" if self.cfg["hostname"] else "Add the public address"

    @property
    def binary(self) -> str | None:
        return shutil.which(os.environ.get("HL_CLOUDFLARED", "cloudflared"))

    async def on_start(self) -> None:
        if not self.binary:
            raise HLError("The tunnel program is missing from this installation")
        self.restarts, self.last_exit, self._began, self._address_ok = 0, "", time.monotonic(), False
        self.spawn(self._supervise(), "tunnel")

    async def on_stop(self) -> None:
        await self._end()
        self.connections = 0

    async def _end(self) -> None:
        proc, self.proc = self.proc, None
        if proc and proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 5)
            except TimeoutError:
                proc.kill()
                await proc.wait()

    async def _supervise(self) -> None:
        delay = 2.0
        while True:
            # The token goes in the environment, never on the command line, where other programs could read it.
            env = {"PATH": os.environ.get("PATH", ""), "HOME": "/tmp", "TUNNEL_TOKEN": self.secret("token"),
                   "TUNNEL_TRANSPORT_PROTOCOL": self.cfg["protocol"], "NO_AUTOUPDATE": "true"}
            started = time.monotonic()
            self.proc = proc = await asyncio.create_subprocess_exec(
                self.binary or "cloudflared", "tunnel", "--no-autoupdate", "--metrics", f"127.0.0.1:{METRICS_PORT}", "--grace-period", "3s", "run",
                env=env, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            reader = asyncio.create_task(self._read(proc))
            kicked = asyncio.create_task(self._kick.wait())
            ended = asyncio.create_task(proc.wait())
            try:
                await asyncio.wait({kicked, ended}, return_when=asyncio.FIRST_COMPLETED)
                if self._kick.is_set():
                    self._kick.clear()
                    await self._end()
                    delay = 2.0
                    continue
                await reader
            finally:
                for task in (kicked, ended, reader):
                    task.cancel()
                await self._end()
            self.connections = 0
            self.restarts += 1
            self.last_exit = self._why("\n".join(self.output))
            if time.monotonic() - started > 300:
                delay = 2.0
            self.set_health(ERROR, f"The tunnel stopped and is tried again in {delay:.0f} seconds. {self.last_exit}")
            await asyncio.sleep(delay)
            delay = min(delay * 2, 300)

    @staticmethod
    def _why(log: str) -> str:
        """The usual reasons cloudflared stops, in plain words. The exact text is in the log."""
        for pattern, text in ((r"token is not valid|invalid tunnel secret|unauthorized|bad token|failed to parse token", "Cloudflare doesn't accept the tunnel token. Copy it again from Cloudflare."),
                              (r"no such host|lookup .* (timeout|misbehaving)|network is unreachable", "Home Assistant can't reach the internet right now."),
                              (r"i/o timeout|failed to dial|connection refused", "Something blocks the way to Cloudflare. Try HTTP/2 as the connection type.")):
            if re.search(pattern, log, re.I):
                return text
        return "The log below shows why."

    async def _read(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout
        while raw := await proc.stdout.readline():
            self.output.append(self.safe(raw.decode("utf-8", "replace").rstrip())[:500])

    async def _edge(self) -> int:
        """How many connections cloudflared has to Cloudflare's edge."""
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", METRICS_PORT), 3)
            writer.write(b"GET /ready HTTP/1.0\r\nHost: localhost\r\n\r\n")
            await writer.drain()
            text = (await asyncio.wait_for(reader.read(8192), 5)).decode("utf-8", "replace")
            writer.close()
        except (OSError, TimeoutError):
            return 0
        found = re.search(r'"readyConnections"\s*:\s*(\d+)', text)
        return int(found.group(1)) if found else 0

    async def check(self) -> tuple[str, str]:
        fresh = not self.restarts and time.monotonic() - self._began < 60  # a new tunnel needs a moment
        if not self.proc or self.proc.returncode is not None:
            return (STARTING, "Connecting to Cloudflare") if fresh else (ERROR, f"The tunnel isn't running. {self.last_exit}".strip())
        self.connections = await self._edge()
        if not self.connections:
            return (STARTING, "Connecting to Cloudflare") if fresh else (ERROR, "Not connected to Cloudflare")
        # The tunnel itself is checked every time, the public address less often while it works.
        if self._address_ok is not True or time.monotonic() - self._address_time > 300:
            try:
                await is_home_assistant(self.core, f"https://{self.cfg['hostname']}", PUBLIC)
                self._address_ok = True
            except HLError as err:
                self._address_ok = str(err)
            self._address_time = time.monotonic()
        if self._address_ok is not True:
            return WARNING, f"The tunnel is up, but {self.cfg['hostname']} doesn't work: {self._address_ok}"
        return OK, f"Connected with {self.connections} connection{'s' if self.connections != 1 else ''}"

    async def test(self) -> list[dict[str, Any]]:
        host = self.cfg["hostname"]
        self.connections = await self._edge()
        steps = [step("Tunnel program", bool(self.binary), "Found" if self.binary else "Missing"),
                 step("Cloudflare connection", self.connections > 0, f"{self.connections} connections")]
        steps.append(await self._trusted())
        steps.append(await self._same_address())
        if host:
            steps.append((await attempt(f"Open https://{host}", is_home_assistant(self.core, f"https://{host}", PUBLIC), str))[0])
            if self.cfg["outside_check"]:
                try:
                    good, text = await outside_check(self.core, host)
                    steps.append(step("From outside your home", good, text))
                except HLError as err:
                    steps.append(step("From outside your home", None, str(err)))
            else:
                steps.append(step("From outside your home", None, "Not checked. Turn on “Check from outside”, or open the address on your phone with Wi-Fi off."))
        return steps

    async def _trusted(self) -> dict[str, Any]:
        """Does Home Assistant accept visitors that come through HomeLink?"""
        label = "Home Assistant trusts the tunnel"
        try:
            found = await self.core.ha.ws1({"type": "http/config"})
            active = found["pending"] if found.get("active_config_type") == "pending" else found["stable"]
            address = ipaddress.ip_address(socket.gethostbyname(socket.gethostname()))
            good = bool(active.get("use_x_forwarded_for")) and any(address in ipaddress.ip_network(n, strict=False) for n in active.get("trusted_proxies") or [])
        except (HLError, KeyError, TypeError, ValueError, OSError):
            return step(label, None, "Your Home Assistant version doesn't tell. If you get “400: Bad Request”, add 172.30.33.0/24 as a trusted proxy.")
        if not good:
            return step(label, False, "Add 172.30.33.0/24 as a trusted proxy under Settings → System → Network")
        if found.get("active_config_type") == "pending":
            return step(label, False, "It works now, but you still have to confirm the change in Home Assistant, or it goes back by itself")
        return step(label, True, "Yes")

    async def _same_address(self) -> dict[str, Any]:
        """The phone apps use Home Assistant's own outside address, whatever the tunnel's is."""
        label, ours = "Phone apps use the tunnel", f"https://{self.cfg['hostname']}"
        try:
            theirs = str((await self.core.ha.rest("GET", "/config")).get("external_url") or "").rstrip("/")
        except HLError as err:
            return step(label, None, str(err))
        if theirs.lower() == ours.lower():
            return step(label, True, "Yes")
        return step(label, None, (f"Home Assistant's outside address is {theirs}, so the apps use that one." if theirs else "Home Assistant has no outside address.")
                    + f" For the tunnel, set it to {ours} under Settings → System → Network.")

    async def details(self) -> dict[str, Any]:
        apps = await self._same_address()
        return {"facts": [fact("Address", f"https://{self.cfg['hostname']}" if self.cfg["hostname"] else ""),
                          fact("Connections to Cloudflare", self.connections), fact("Restarts since HomeLink started", self.restarts)],
                "log": list(self.output)[-60:],
                "notes": [*([apps["detail"]] if apps["ok"] is None and self.cfg["hostname"] else []),
                          "Home Assistant must trust the tunnel: Settings → System → Network, turn on reverse proxies and add 172.30.33.0/24. Confirm the change after the restart, or Home Assistant puts the old setting back.",
                          "In Cloudflare, point the public address to http://homeassistant:8123."]}

    async def act(self, action: str, params: dict[str, Any], user: str) -> str:
        if action == "restart":
            self._kick.set()
            return "Restarting the tunnel"
        raise HLError("That action doesn't exist")


class Failover(Module):
    id, tab, name = "failover", "remote", "Failover"
    about = "Watches several ways into your home and, if you allow it, moves your address to one that works."
    rollback = "Use “Undo last switch” to put the DNS record back, then turn this off. HomeLink never deletes the record."
    fields = (
        Field("record", "Address to move", "host", help="The DNS name that should always work, such as home.example.com"),
        Field("routes", "Routes, best first", "list", [],
              help="One per line: name | DNS target | address to test. Example: Tunnel | abc.cfargotunnel.com | https://ha.example.com"),
        Field("mode", "When a route fails", "select", "advise", options=(("advise", "Only tell me"), ("switch", "Switch by itself"))),
        Field("fail_after", "Failed checks before acting", "int", 3, min=2, max=20),
        Field("recover_after", "Good checks before going back", "int", 10, min=2, max=100),
        Field("interval", "Seconds between checks", "int", 60, min=30, max=3600),
        Field("cooldown", "Minutes to wait between switches", "int", 30, min=5, max=1440),
        Field("daily_limit", "Most switches in a day", "int", 4, min=1, max=20),
        Field("outside_check", "Check from outside", "bool", False, help="Uses the free Globalping service, so an outage at home can't fool the check"),
    )
    actions = (Action("switch", "Switch route", (Field("route", "Route"),), confirm=True, row=True),
               Action("undo", "Undo last switch", confirm=True),)
    check_every = 30

    def routes(self, cfg: dict[str, Any] | None = None) -> list[dict[str, str]]:
        out = []
        for line in lines((cfg or self.cfg)["routes"]):
            parts = [p.strip() for p in line.split("|")]
            if len(parts) != 3 or not parts[0]:
                raise HLError(f"Route “{line[:60]}” must be: name | DNS target | address to test")
            url = parts[2] if "://" in parts[2] else f"https://{parts[2]}"
            self.core.http.check_url(url, PUBLIC)
            target = parts[1]
            try:
                target = valid_hostname(target)
            except HLError:
                if not self.core.guard.allowed(target, PUBLIC) if re.fullmatch(r"[0-9a-fA-F:.]+", target) else True:
                    raise
            out.append({"name": parts[0][:40], "target": target, "url": url})
        if len({r["name"] for r in out}) != len(out):
            raise HLError("Give every route its own name")
        return out

    def validate(self, cfg: dict[str, Any]) -> dict[str, Any]:
        if cfg["record"]:
            cfg["record"] = valid_hostname(cfg["record"])
        routes = self.routes(cfg)
        if any(cfg["record"] and cfg["record"] in (r["target"], r["url"].split("/")[2]) for r in routes):
            raise HLError("A route can't use the address that is being moved, because it would check or point to itself")
        return cfg

    def missing(self) -> str:
        if len(self.routes()) < 2:
            return "Add at least two routes"
        if self.cfg["mode"] == "switch" and not (self.cfg["record"] and self.core.module("domains").secret("cf_token")):
            return "Switching needs the address to move, and a Cloudflare DNS token under Networking → Domains"
        return ""

    async def on_start(self) -> None:
        # Globalping allows 250 checks an hour, so outside checks can't run every minute.
        seconds = max(self.cfg["interval"], 180 * len(self.routes())) if self.cfg["outside_check"] else self.cfg["interval"]
        self.spawn(self.every(seconds, self.evaluate), "watch")

    async def _probe(self, route: dict[str, str]) -> tuple[bool | None, str]:
        try:
            if self.cfg["outside_check"]:
                return await outside_check(self.core, route["url"].split("/")[2].split(":")[0])
            return True, await is_home_assistant(self.core, route["url"], PUBLIC)
        except Unclear as err:
            return None, str(err)
        except HLError as err:
            return False, str(err)

    async def _online(self) -> bool:
        """If our own internet is down, every route looks broken. Then nothing may be switched."""
        for url in ("https://cloudflare-dns.com/dns-query?name=example.com&type=A", "https://dns.google/resolve?name=example.com&type=A"):
            try:
                if (await self.core.http.request("GET", url, policy=PUBLIC, timeout=8, headers={"Accept": "application/dns-json"})).ok:
                    return True
            except HLError:
                continue
        return False

    async def evaluate(self) -> None:
        cfg, routes = self.cfg, self.routes()
        if not await self._online():
            self.state["offline"] = True
            self.save_state()
            return
        self.state["offline"] = False
        marks = self.state.setdefault("marks", {})
        for route in routes:
            good, text = await self._probe(route)
            old = marks.get(route["name"], {})
            if good is None:  # the checking service failed, which says nothing about the route
                marks[route["name"]] = {"good": 0, "bad": 0, **old, "text": self.safe(text), "time": iso()}
                continue
            marks[route["name"]] = {"good": old.get("good", 0) + 1 if good else 0, "bad": 0 if good else old.get("bad", 0) + 1,
                                    "text": self.safe(text), "time": iso()}
        for name in [n for n in marks if n not in {r["name"] for r in routes}]:
            del marks[name]
        names = [r["name"] for r in routes]
        active = self.state.get("active")
        if active not in names:
            active = self.state["active"] = names[0]
        best = self.decide(names, active, marks, cfg)
        self.state["advice"] = best if best != active else ""
        self.save_state()
        if best == active or cfg["mode"] != "switch":
            return
        if reason := self.blocked():
            self.state["held"] = reason
            self.save_state()
        else:
            await self.switch(next(r for r in routes if r["name"] == best), "HomeLink", f"{active} stopped working" if marks[active]["bad"] else "a better route works again")

    @staticmethod
    def decide(names: list[str], active: str, marks: dict[str, Any], cfg: dict[str, Any]) -> str:
        """Pick the route to use. Separate limits for leaving and returning stop it from flapping."""
        healthy = [n for n in names if marks[n]["good"] >= 2]
        if marks[active]["bad"] >= cfg["fail_after"]:
            return healthy[0] if healthy else active  # nothing better: stay, don't thrash
        for name in names[:names.index(active)]:
            if marks[name]["good"] >= cfg["recover_after"]:
                return name
        return active

    def blocked(self) -> str:
        switches = [s for s in self.state.get("switches", []) if time.time() - s < 86400]
        self.state["switches"] = switches
        if switches and time.time() - switches[-1] < self.cfg["cooldown"] * 60:
            return "Waiting for the pause between switches"
        if len(switches) >= self.cfg["daily_limit"]:
            return "The daily limit for switches is reached"
        return ""

    async def switch(self, route: dict[str, str], user: str, why: str) -> str:
        dns = self.core.module("domains")
        record = self.cfg["record"]
        kind = "CNAME" if not re.fullmatch(r"[0-9a-fA-F:.]+", route["target"]) else "AAAA" if ":" in route["target"] else "A"
        before = await dns.current(record)
        if len(before) > 1:
            raise HLError(f"{record} has more than one DNS record, so HomeLink won't change it")
        previous = self.state.get("active")
        self.state.setdefault("switches", []).append(time.time())
        # A tunnel only works through Cloudflare's proxy. Anything else keeps the setting it had.
        proxied = True if route["target"].endswith(".cfargotunnel.com") else before[0].get("proxied", False) if before else False
        await dns.put(record, kind, route["target"], user, proxied)
        self.state.update(active=route["name"], undo={"record": before[0] if before else None, "route": previous}, held="")
        self.save_state()
        for _ in range(6):  # does the new route really work?
            await asyncio.sleep(self.core.poll * 5)
            if (await self._probe(route))[0]:
                self.core.audit.log(user, "failover.switch", route["name"], why=why)
                self.core.notify("failover", "Remote access moved", f"{record} now uses {route['name']}, because {why}.")
                return f"{record} now uses {route['name']}"
        await self._restore(user)
        raise HLError(f"{route['name']} didn't work after the switch, so HomeLink put the old route back")

    async def _restore(self, user: str) -> None:
        undo = self.state.get("undo")
        if not undo:
            raise HLError("There is no switch to undo")
        if not undo["record"]:
            raise HLError("The address had no DNS record before the switch. Remove it in Cloudflare if you don't want it.")
        old = undo["record"]
        await self.core.module("domains").put(self.cfg["record"], old["type"], old["content"], user, bool(old.get("proxied")))
        self.state.update(active=undo["route"], undo=None)
        self.save_state()
        self.core.audit.log(user, "failover.undo", str(undo["route"]))

    async def check(self) -> tuple[str, str]:
        marks, active = self.state.get("marks", {}), self.state.get("active")
        if self.state.get("offline"):
            return ERROR, "Your internet connection seems to be down. Nothing is switched until it's back."
        if not active or active not in marks:
            return STARTING, "First checks are running"
        if marks[active]["bad"]:
            held = self.state.get("held")
            return ERROR, f"{active} isn't working. " + (f"{self.state['advice']} works. {held or ''}".strip() if self.state.get("advice") else "No other route works either.")
        down = [n for n, m in marks.items() if m["bad"]]
        return (WARNING, f"Using {active}. Not working: {', '.join(down)}") if down else (OK, f"Using {active}. All routes work.")

    async def details(self) -> dict[str, Any]:
        marks, active = self.state.get("marks", {}), self.state.get("active")
        rows = [{"cells": [("● " if r["name"] == active else "") + r["name"], r["target"],
                           "Not checked yet" if r["name"] not in marks else marks[r["name"]]["text"]],
                 "actions": [] if r["name"] == active or not self.cfg["record"] else [{"id": "switch", "label": "Use this route", "params": {"route": r["name"]}}]}
                for r in self.routes()]
        return {"facts": [fact("Route in use", active), fact("Switches in the last day", len([s for s in self.state.get("switches", []) if time.time() - s < 86400]))],
                "tables": [table("Routes", ["Name", "DNS target", "Last check"], rows)]}

    async def test(self) -> list[dict[str, Any]]:
        steps = [step("Your internet connection", await self._online())]
        for route in self.routes():
            good, text = await self._probe(route)
            steps.append(step(route["name"], good, text))
        return steps

    async def preview(self, action: str, params: dict[str, Any], user: str) -> str:
        if action == "switch":
            route = next((r for r in self.routes() if r["name"] == params.get("route")), None)
            if not route:
                raise HLError("That route doesn't exist")
            return (f"Point {self.cfg['record']} to {route['target']} ({route['name']}) in Cloudflare DNS. HomeLink then tests the route "
                    "and puts the old record back if it doesn't work. People using remote access may lose it for a few minutes.")
        if not self.state.get("undo"):
            raise HLError("There is no switch to undo")
        return f"Put {self.cfg['record']} back to {self.state['undo']['route']}."

    async def act(self, action: str, params: dict[str, Any], user: str) -> str:
        if action == "switch":
            return await self.switch(next(r for r in self.routes() if r["name"] == params["route"]), user, "you asked for it")
        await self._restore(user)
        return "The previous route is back"
