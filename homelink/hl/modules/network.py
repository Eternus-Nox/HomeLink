"""The Tailscale app, and domains, DNS and certificates."""
from __future__ import annotations

import asyncio
import datetime as dt
import ipaddress
import re
import ssl
from typing import Any
from urllib.parse import quote

from ..net import LOCAL, PUBLIC
from ..util import HLError, iso, now, split_host_port, valid_hostname
from .base import ERROR, OK, SETUP, WARNING, Action, Field, Module, attempt, fact, step, table

TAILSCALE = "a0d7b954_tailscale"
CF_API = "https://api.cloudflare.com/client/v4"


class Tailscale(Module):
    id, tab, name = "vpn", "networking", "Tailscale"  # the id is from when this card also watched the WireGuard app
    about = "Watches the separate Tailscale app, and starts and stops it. You only need it if you use Tailscale."
    rollback = "Turning this off leaves the Tailscale app as it is."
    check_every = 120
    fields = (
        Field("peers", "Devices to check", "list", [], help="One per line: name | address:port. HomeLink checks if it can reach them through Tailscale."),
    )
    actions = (
        Action("start", "Start"),
        Action("restart", "Reconnect", confirm=True),
        Action("stop", "Stop", confirm=True, danger=True),
    )

    def validate(self, cfg: dict[str, Any]) -> dict[str, Any]:
        for name, _host, _port in self.peers(cfg):
            if not name:
                raise HLError("Give every device a name")
        return cfg

    def peers(self, cfg: dict[str, Any]) -> list[tuple[str, str, int]]:
        out = []
        for line in cfg["peers"]:
            name, sep, address = line.partition("|")
            if not sep:
                raise HLError(f"“{line[:60]}” must be: name | address:port")
            out.append((name.strip()[:40], *split_host_port(address)))
        return out

    async def check(self) -> tuple[str, str]:
        info = await self.core.sup.app(TAILSCALE)
        if not info:
            return SETUP, "Tailscale isn't installed. Get it from Settings → Apps → app store, or turn this off."
        if info.get("state") != "started":
            return ERROR, "Tailscale isn't running"
        bad = [name for name, host, port in self.peers(self.cfg) if not (await self._reach(host, port))[0]]
        if bad:
            return WARNING, f"Tailscale runs, but can't reach: {', '.join(bad)}"
        return OK, "Running" + (f". All {len(self.cfg['peers'])} devices answer." if self.cfg["peers"] else "")

    async def _reach(self, host: str, port: int) -> tuple[bool, str]:
        try:
            _reader, writer = await self.core.http.connect(host, port, policy=LOCAL, timeout=6)
            writer.close()
            return True, "It answers"
        except HLError as err:
            return False, str(err)

    async def test(self) -> list[dict[str, Any]]:
        info = await self.core.sup.app(TAILSCALE)
        return [step("Tailscale", bool(info and info.get("state") == "started"), "Not installed" if not info else f"Version {info.get('version')}, {info.get('state')}"),
                *[step(name, *await self._reach(host, port)) for name, host, port in self.peers(self.cfg)]]

    async def details(self) -> dict[str, Any]:
        info = await self.core.sup.app(TAILSCALE)
        return {"facts": [fact("Version", info.get("version"))] if info else [], "notes": ["Sign in to Tailscale from the Tailscale app's own page."]}

    async def preview(self, action: str, params: dict[str, Any], user: str) -> str:
        return f"{'Restart' if action == 'restart' else 'Stop'} Tailscale. Everyone connected through it is cut off{' until it is started again' if action == 'stop' else ' for a moment'}, including you if you're using it now."

    async def act(self, action: str, params: dict[str, Any], user: str) -> dict[str, Any] | str:
        if not await self.core.sup.app(TAILSCALE):
            raise HLError("Tailscale isn't installed")
        await self.core.ha.app_action(action, TAILSCALE)
        return "Done"


class Domains(Module):
    id, tab, name = "domains", "networking", "Domains, DNS and certificates"
    about = "Checks that your addresses exist, point to the right place and have a valid certificate."
    rollback = "“Undo last DNS change” puts the earlier record back. HomeLink only changes DNS when you confirm it, or when you let Failover do it."
    check_every = 6 * 3600
    fields = (
        Field("names", "Addresses to watch", "list", [], help="One per line, such as ha.example.com"),
        Field("warn_days", "Warn this many days before a certificate ends", "int", 14, min=1, max=60),
        Field("cf_token", "Cloudflare DNS token", "secret", help="Optional. Only needed to change records. Give it the Zone → DNS → Edit permission for one domain, nothing more."),
    )
    actions = (
        Action("show_records", "Show DNS records", (Field("domain", "Domain", help="Such as example.com"),)),
        Action("set_record", "Set DNS record", (
            Field("name", "Name", help="Such as home.example.com"),
            Field("type", "Type", "select", "CNAME", options=(("CNAME", "CNAME (another name)"), ("A", "A (IPv4)"), ("AAAA", "AAAA (IPv6)"))),
            Field("content", "Points to")), confirm=True),
        Action("undo_dns", "Undo last DNS change", confirm=True),
    )

    def validate(self, cfg: dict[str, Any]) -> dict[str, Any]:
        cfg["names"] = list(dict.fromkeys(valid_hostname(n) for n in cfg["names"]))
        return cfg

    def missing(self) -> str:
        return "" if self.cfg["names"] or self.secret("cf_token") else "Add at least one address to watch"

    async def lookup(self, name: str) -> dict[str, list[str]]:
        """Ask a public DNS service, so the answer isn't coloured by the DNS server at home."""
        out: dict[str, list[str]] = {}
        for kind, number in (("A", 1), ("AAAA", 28), ("CNAME", 5)):
            reply = await self.core.http.request("GET", f"https://cloudflare-dns.com/dns-query?name={quote(name)}&type={kind}",
                                                 policy=PUBLIC, headers={"Accept": "application/dns-json"})
            if not reply.ok:
                raise HLError(f"The DNS service answered with error {reply.status}")
            data = reply.json()
            if data.get("Status") == 3:
                raise HLError(f"{name} doesn't exist in DNS")
            if data.get("Status") not in (0, None):
                raise HLError(f"DNS for {name} is broken (code {data['Status']})")
            found = [str(a.get("data", "")).rstrip(".") for a in data.get("Answer", []) or [] if a.get("type") == number]
            if found:
                out[kind] = found
        if not out.get("A") and not out.get("AAAA"):
            raise HLError(f"{name} has no address in DNS")
        return out

    async def certificate(self, name: str, port: int = 443) -> dict[str, Any]:
        context = ssl.create_default_context()
        for ca in self.core.extra_ca:
            context.load_verify_locations(ca)
        try:
            _r, writer = await self.core.http.connect(name, port, policy=PUBLIC, tls=context)
        except ssl.SSLCertVerificationError as err:
            raise HLError(f"The certificate of {name} isn't valid: {err.verify_message}") from err
        try:
            cert = writer.get_extra_info("peercert")
        finally:
            writer.close()
        ends = dt.datetime.fromtimestamp(ssl.cert_time_to_seconds(cert["notAfter"]), dt.UTC)
        issuer = {k: v for part in cert.get("issuer", ()) for k, v in part}
        return {"ends": iso(ends), "days": (ends - now()).days, "issuer": issuer.get("organizationName") or issuer.get("commonName", "unknown")}

    async def _look(self, name: str) -> dict[str, Any]:
        result: dict[str, Any] = {"dns": "", "cert": "", "days": None, "ok": False}
        try:
            records = await self.lookup(name)
            result["dns"] = ", ".join((records.get("CNAME") or []) + (records.get("A") or records.get("AAAA") or []))[:200]
            private = [a for a in (records.get("A", []) + records.get("AAAA", [])) if not self.core.guard.allowed(a, PUBLIC)]
            if private:
                result["cert"] = f"Points to {private[0]}, which only works at home"
                return result
            cert = await self.certificate(name)
            result.update(cert=f"Valid for {cert['days']} more days ({cert['issuer']})", days=cert["days"], ok=True)
        except HLError as err:
            result["cert" if result["dns"] else "dns"] = str(err)
        return result

    async def check(self) -> tuple[str, str]:
        names = self.cfg["names"]
        if not names:
            return OK, "Ready to manage DNS. No addresses are being watched."
        found = await asyncio.gather(*(self._look(n) for n in names))
        self.state["names"] = {n: {**r, "time": iso()} for n, r in zip(names, found)}
        self.save_state()
        bad = [n for n, r in zip(names, found) if not r["ok"]]
        soon = [n for n, r in zip(names, found) if r["ok"] and r["days"] < self.cfg["warn_days"]]
        if bad:
            return ERROR, f"Needs attention: {', '.join(bad)}"
        if soon:
            return WARNING, f"The certificate ends soon for {', '.join(soon)}. It may not be renewing itself."
        return OK, f"{len(names)} address{'es' if len(names) != 1 else ''} fine"

    async def details(self) -> dict[str, Any]:
        seen = self.state.get("names", {})
        rows = [{"cells": [n, seen.get(n, {}).get("dns") or "Not checked yet", seen.get(n, {}).get("cert") or "—"]} for n in self.cfg["names"]]
        return {"tables": [table("Addresses", ["Name", "DNS", "Certificate"], rows)]}

    async def test(self) -> list[dict[str, Any]]:
        steps = []
        for name in self.cfg["names"]:
            dns, records = await attempt(f"DNS for {name}", self.lookup(name), lambda r: ", ".join(v for vs in r.values() for v in vs)[:200])
            steps.append(dns)
            if records:
                steps.append((await attempt(f"Certificate for {name}", self.certificate(name), lambda c: f"{c['days']} days left, from {c['issuer']}"))[0])
        if self.secret("cf_token"):
            steps.append((await attempt("Cloudflare DNS token", self._cf("GET", "/user/tokens/verify"), lambda r: str(r.get("status", ""))))[0])
        return steps

    # Cloudflare -----------------------------------------------------------
    async def _cf(self, method: str, path: str, body: Any = None) -> Any:
        token = self.secret("cf_token")
        if not token:
            raise HLError("Add a Cloudflare DNS token first")
        reply = await self.core.http.request(method, CF_API + path, policy=PUBLIC, json_body=body, headers={"Authorization": f"Bearer {token}"})
        data = reply.json()
        if not data.get("success"):
            errors = "; ".join(str(e.get("message", "")) for e in data.get("errors", []) or []) or f"error {reply.status}"
            raise HLError(f"Cloudflare said: {self.safe(errors)}")
        return data.get("result")

    async def _zone(self, name: str) -> str:
        parts = valid_hostname(name).split(".")
        for start in range(len(parts) - 1):
            found = await self._cf("GET", f"/zones?name={quote('.'.join(parts[start:]))}")
            if found:
                return str(found[0]["id"])
        raise HLError(f"Your Cloudflare token has no access to the domain of {name}")

    async def current(self, name: str) -> list[dict[str, Any]]:
        zone = await self._zone(name)
        return [r for r in await self._cf("GET", f"/zones/{zone}/dns_records?name={quote(valid_hostname(name))}") if r.get("type") in ("A", "AAAA", "CNAME")]

    async def put(self, name: str, kind: str, content: str, user: str, proxied: bool | None = None) -> None:
        name = valid_hostname(name)
        if kind == "CNAME":
            content = valid_hostname(content)
        else:
            try:
                ip = ipaddress.ip_address(content)
            except ValueError as err:
                raise HLError(f"“{content}” isn't an IP address") from err
            if (ip.version == 4) != (kind == "A") or not ip.is_global:
                raise HLError(f"{content} isn't a public address that fits an {kind} record")
            content = str(ip)
        zone, old = await self._zone(name), await self.current(name)
        if len(old) > 1:
            raise HLError(f"{name} has more than one record, so HomeLink won't change it")
        if proxied is None:
            proxied = True if content.endswith(".cfargotunnel.com") else bool(old[0].get("proxied")) if old else False
        body = {"type": kind, "name": name, "content": content, "proxied": proxied, "ttl": 1}
        if old:  # PATCH leaves your own notes and tags on the record alone
            await self._cf("PATCH", f"/zones/{zone}/dns_records/{old[0]['id']}", body)
        else:
            await self._cf("POST", f"/zones/{zone}/dns_records", {**body, "comment": "Set by HomeLink"})
        self.state["undo"] = {"name": name, "old": {k: old[0].get(k) for k in ("type", "content", "proxied")} if old else None}
        self.save_state()
        self.core.audit.log(user, "dns.set", name, type=kind, content=content)

    async def preview(self, action: str, params: dict[str, Any], user: str) -> str:
        if action == "set_record":
            old = await self.current(params["name"])
            was = f" It now points to {', '.join(r['content'] for r in old)}." if old else " It doesn't exist yet."
            return f"Point {valid_hostname(params['name'])} to {params['content']} with a {params['type']} record in Cloudflare.{was}"
        undo = self.state.get("undo")
        if not undo:
            raise HLError("There is no DNS change to undo")
        if not undo["old"]:
            raise HLError(f"{undo['name']} was new, so there is no earlier record. Remove it in Cloudflare if you don't want it.")
        return f"Point {undo['name']} back to {undo['old']['content']}."

    async def act(self, action: str, params: dict[str, Any], user: str) -> dict[str, Any] | str:
        if action == "show_records":
            zone = await self._zone(params["domain"])
            records = await self._cf("GET", f"/zones/{zone}/dns_records?per_page=100")
            return {"message": f"{len(records)} records", "table": table("DNS records", ["Name", "Type", "Points to"], [
                {"cells": [r["name"], r["type"], str(r["content"])[:120]]} for r in records])}
        if action == "set_record":
            await self.put(params["name"], params["type"], params["content"], user)
            return "The record is set. It can take a few minutes before everyone sees it."
        undo = self.state["undo"]
        await self.put(undo["name"], undo["old"]["type"], undo["old"]["content"], user, bool(undo["old"].get("proxied")))
        return "The earlier record is back"
