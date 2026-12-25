"""Apple HomeKit and the Home Assistant companion apps."""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit

from ..net import LOCAL, PUBLIC
from ..util import HLError, valid_hostname
from .base import ERROR, OK, WARNING, Action, Field, Module, attempt, fact, step, table
from .remote import is_home_assistant, outside_check

BRIDGE_DOMAINS = ("light", "switch", "climate", "cover", "fan", "lock", "sensor", "binary_sensor", "scene", "script", "input_boolean", "humidifier", "vacuum", "alarm_control_panel")


class HomeKit(Module):
    id, tab, name = "homekit", "homekit", "Apple HomeKit"
    about = "Sets up Home Assistant's own HomeKit Bridge, so your devices show up in the Apple Home app."
    rollback = "Delete the bridge under Settings → Devices & services → HomeKit Bridge, and remove it in the Apple Home app."
    check_every = 600
    actions = (
        Action("create", "Create a bridge", (Field("domains", "Kinds of devices to share", default="light, switch, climate", help=f"Choose from: {', '.join(BRIDGE_DOMAINS)}"),), confirm=True),
        Action("reload", "Restart bridge", (Field("id", "Bridge"),), confirm=True, row=True),
    )

    async def _bridges(self) -> list[dict[str, Any]]:
        return await self.core.ha.entries("homekit")

    def _domains(self, text: Any) -> list[str]:
        chosen = [d for d in re.split(r"[,\s]+", str(text or "").lower()) if d]
        if not chosen:
            raise HLError(f"Choose from: {', '.join(BRIDGE_DOMAINS)}")
        if bad := [d for d in chosen if d not in BRIDGE_DOMAINS]:
            raise HLError(f"“{bad[0]}” can't be shared here")
        return chosen

    async def _count(self, domains: list[str]) -> int:
        return sum(1 for s in await self.core.ha.rest("GET", "/states") if s["entity_id"].split(".")[0] in domains)

    async def check(self) -> tuple[str, str]:
        bridges = await self._bridges()
        if not bridges:
            return "needs_setup", "There is no HomeKit Bridge yet"
        bad = [b["title"] for b in bridges if b.get("state") != "loaded" and not b.get("disabled_by")]
        return (ERROR, f"Not running: {', '.join(bad)}") if bad else (OK, f"{len(bridges)} bridge{'s' if len(bridges) != 1 else ''} running")

    async def details(self) -> dict[str, Any]:
        devices = await self.core.ha.entries("homekit_controller")
        return {"tables": [table("Bridges to Apple Home", ["Name", "State"], [
                    {"cells": [b["title"], "Running" if b.get("state") == "loaded" else str(b.get("state"))], "actions": [{"id": "reload", "label": "Restart", "params": {"id": b["entry_id"]}}]} for b in await self._bridges()], "No bridge yet"),
                table("HomeKit devices in Home Assistant", ["Name", "State"], [{"cells": [d["title"], "Running" if d.get("state") == "loaded" else str(d.get("state"))]} for d in devices], "None")],
                "notes": ["To pair: open Notifications in Home Assistant, then scan the code there with the Apple Home app. HomeLink never shows or stores that code.",
                          "To choose single devices: Settings → Devices & services → HomeKit Bridge → Configure.",
                          "Your iPhone and Home Assistant must be on the same network, and the network must pass on mDNS (Bonjour). Guest networks and separate VLANs often block it.",
                          "Away from home, Apple needs a HomePod or Apple TV as a home hub. HomeLink can't replace that."]}

    async def test(self) -> list[dict[str, Any]]:
        first, bridges = await attempt("HomeKit Bridge", self._bridges(), lambda b: f"{len(b)} found")
        zeroconf, _ = await attempt("Bonjour in Home Assistant", self._zeroconf(), str)
        steps = [first, zeroconf] + [step(b["title"], b.get("state") == "loaded", str(b.get("reason") or b.get("state"))) for b in bridges or []]
        return [*steps, step("Pairing with an iPhone", None, "HomeLink can't see this. Check it in the Apple Home app.")]

    async def _zeroconf(self) -> str:
        if "zeroconf" not in (await self.core.ha.rest("GET", "/config")).get("components", []):
            raise HLError("Home Assistant's zeroconf isn't running, so iPhones can't find the bridge")
        return "Running"

    async def preview(self, action: str, params: dict[str, Any], user: str) -> str:
        if action == "reload":
            return "Restart this bridge. Its devices are gone from Apple Home for a moment."
        domains = self._domains(params["domains"])
        count = await self._count(domains)
        extra = " A bridge can hold 150 devices at most, so choose fewer kinds." if count > 149 else ""
        risky = " This includes locks or the alarm, which anyone in your Apple Home can then use." if {"lock", "alarm_control_panel"} & set(domains) else ""
        return f"Create a HomeKit Bridge in Home Assistant that shares {count} entities: {', '.join(domains)}.{risky}{extra}"

    async def act(self, action: str, params: dict[str, Any], user: str) -> str:
        if action == "reload":
            if params["id"] not in [b["entry_id"] for b in await self._bridges()]:
                raise HLError("That bridge doesn't exist")
            await self.core.ha.rest("POST", f"/config/config_entries/entry/{params['id']}/reload", {}, timeout=60)
            return "Restarted"
        domains = self._domains(params["domains"])
        if await self._count(domains) > 149:
            raise HLError("That is more than the 150 devices a bridge can hold. Choose fewer kinds.")
        await self.core.ha.flow("homekit", {"include_domains": domains}, {})
        return "The bridge is ready. Open Notifications in Home Assistant to pair your iPhone."


class Companion(Module):
    id, tab, name = "companion", "homekit", "Phone apps"
    about = "Checks that the Home Assistant app on your phones can reach home, both on Wi-Fi and away."
    rollback = "This module only looks. Turning it off changes nothing."
    check_every = 1800
    fields = (Field("outside_check", "Check the outside address from outside", "bool", False, help="Uses the free Globalping service, which gets to see the address"),)
    actions = (Action("notify", "Send test notification", (Field("target", "Phone"),), row=True),)

    async def _urls(self) -> tuple[str, str]:
        config = await self.core.ha.rest("GET", "/config")
        return config.get("internal_url") or "", config.get("external_url") or ""

    async def _phones(self) -> list[str]:
        services = await self.core.ha.rest("GET", "/services")
        return sorted(s for d in services if d["domain"] == "notify" for s in d["services"] if s.startswith("mobile_app_"))

    async def _external(self, url: str) -> str:
        parts = urlsplit(url)
        if parts.scheme != "https":
            raise HLError("The outside address must start with https://")
        valid_hostname(parts.hostname or "")
        return await is_home_assistant(self.core, url, PUBLIC)

    async def check(self) -> tuple[str, str]:
        _inside, outside = await self._urls()
        phones = await self._phones()
        if not outside:
            return WARNING, "Home Assistant has no outside address, so the apps only work at home"
        try:
            await self._external(outside)
        except HLError as err:
            return ERROR, f"The outside address doesn't work: {err}"
        return OK, f"The outside address works. {len(phones)} phone{'s' if len(phones) != 1 else ''} connected."

    async def details(self) -> dict[str, Any]:
        inside, outside = await self._urls()
        tunnel = self.core.module("tunnel")
        notes = ["Both addresses are set under Settings → System → Network.", "Notifications travel through Apple's and Google's servers. HomeLink can't replace those."]
        if tunnel.cfg["hostname"] and outside and tunnel.cfg["hostname"] not in outside:
            notes.insert(0, f"Your tunnel uses {tunnel.cfg['hostname']}, but Home Assistant's outside address is different. The apps follow Home Assistant's.")
        return {"facts": [fact("At home", inside or "Automatic"), fact("Away", outside or "Not set")],
                "tables": [table("Phones and tablets", ["Name"], [{"cells": [p.removeprefix("mobile_app_").replace("_", " ")], "actions": [{"id": "notify", "label": "Send test", "params": {"target": p}}]} for p in await self._phones()], "No phone has the app yet")],
                "notes": notes}

    async def test(self) -> list[dict[str, Any]]:
        inside, outside = await self._urls()
        steps = []
        if inside:
            steps.append((await attempt("Address at home", is_home_assistant(self.core, inside, LOCAL), str))[0])
        if outside:
            steps.append((await attempt("Outside address", self._external(outside), str))[0])
            if self.cfg["outside_check"]:
                try:
                    steps.append(step("From outside your home", *await outside_check(self.core, urlsplit(outside).hostname or "")))
                except HLError as err:
                    steps.append(step("From outside your home", None, str(err)))
        else:
            steps.append(step("Outside address", False, "Not set"))
        return [*steps, step("On your phone", None, "Turn Wi-Fi off and open the app. Only that proves it works on mobile data.")]

    async def act(self, action: str, params: dict[str, Any], user: str) -> str:
        if params["target"] not in await self._phones():
            raise HLError("That phone isn't connected")
        await self.core.ha.service("notify", params["target"], {"title": "HomeLink", "message": "Notifications work."})
        return "Sent. It should arrive within a few seconds."
