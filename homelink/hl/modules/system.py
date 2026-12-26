"""Security, diagnostics and administration. These modules can't be turned off."""
from __future__ import annotations

import json
import platform
import re
import time
from typing import Any

from .. import VERSION
from ..store import SCHEMA, migrate
from ..util import HLError, iso, redact
from .base import ERROR, OK, WARNING, Action, Field, Module, attempt, fact, step, table, when


class Security(Module):
    id, tab, name = "security", "security", "Security and alerts"
    about = "Checks the settings that matter most for safety, keeps a record of what happens, and warns you."
    rollback = "This module only reads. It changes nothing in Home Assistant."
    always_on = True
    check_every = 3600
    fields = (
        Field("in_ha", "Also show alerts in Home Assistant's notifications", "bool", False, help="Alerts are always behind the bell at the top of this page."),
        Field("phone", "Also send alerts to", "str", help="A notify action, such as mobile_app_my_phone. Leave empty for none."),
        Field("quiet_minutes", "Minutes before the same alert may repeat", "int", 60, min=5, max=1440),
    )
    actions = (Action("test_alert", "Send a test alert", needs_enabled=False),)

    def validate(self, cfg: dict[str, Any]) -> dict[str, Any]:
        cfg["phone"] = cfg["phone"].removeprefix("notify.")
        if cfg["phone"] and not re.fullmatch(r"[a-z0-9_]+", cfg["phone"]):
            raise HLError("Enter the name of a notify action, such as mobile_app_my_phone")
        return cfg

    async def findings(self) -> list[dict[str, Any]]:
        out = []
        users = await self.core.ha.ws1({"type": "config/auth/list"})
        people = [u for u in users if not u.get("system_generated") and u.get("is_active", True)]
        admins = [u["name"] for u in people if u.get("is_owner") or "system-admin" in u.get("group_ids", [])]
        out.append(step("Administrators", len(admins) <= 2, f"{len(admins)}: {', '.join(admins)}"))
        tunnel = self.core.module("tunnel")
        if tunnel.running:
            remote = [u["name"] for u in people if not u.get("local_only")]
            out.append(step("People who can sign in from outside", None, f"{', '.join(remote) or 'Nobody'}. Everyone here should use two-factor sign-in."))
        weak = [m.name for m in self.core.modules.values() if m.running and any(str(v).startswith("http://") for v in m.cfg.values()) and m.id in ("webhooks",)]
        out.append(step("Encrypted addresses", not weak, f"Not encrypted: {', '.join(weak)}" if weak else "Fine"))
        backups = self.core.module("backups")
        out.append(step("Encrypted backups", bool(backups.secret("password")) or None, "A backup password is set" if backups.secret("password") else "HomeLink's backups aren't set up"))
        info = await self.core.sup.call("GET", "/addons/self/info")
        out.append(step("HomeLink's protection", bool(info.get("protected", True)) and info.get("apparmor") != "disable", f"Protection mode {'on' if info.get('protected', True) else 'off'}, AppArmor {info.get('apparmor', 'unknown')}"))
        refused = [e for e in self.core.audit.tail(500) if e["result"] == "refused"]
        out.append(step("Refused requests", True if not refused else None, f"{len(refused)} in the recent record"))
        return out

    async def _tidy(self) -> None:
        """Take HomeLink's own messages out of Home Assistant's list when they don't belong there."""
        if self.cfg["in_ha"]:
            self.state["in_ha"] = True
        elif self.state.get("in_ha") is not False:
            for item in await self.core.ha.ws1({"type": "persistent_notification/get"}) or []:
                if str(ident := item.get("notification_id", "")).startswith("homelink_"):
                    await self.core.ha.service("persistent_notification", "dismiss", {"notification_id": ident})
            self.state["in_ha"] = False
        else:
            return
        self.save_state()

    async def check(self) -> tuple[str, str]:
        try:
            await self._tidy()
        except HLError as err:
            self.log.info("Home Assistant's notifications couldn't be tidied yet: %s", self.safe(err))
        bad = [f["name"] for f in await self.findings() if f["ok"] is False]
        return (WARNING, f"Look at: {', '.join(bad)}") if bad else (OK, "Nothing needs your attention")

    async def test(self) -> list[dict[str, Any]]:
        return await self.findings()

    async def details(self) -> dict[str, Any]:
        return {"tables": [table("What happened", ["Time", "Who", "What", "Where", "Result"], [
            {"cells": [when(e["time"]), e["actor"], e["action"], e["target"], e["result"]]} for e in self.core.audit.tail(100)])]}

    async def act(self, action: str, params: dict[str, Any], user: str) -> str:
        self.core.inbox.news("security_test", "Test alert", "This is what an alert looks like.", 0)
        if wrong := await self.core.send_alert("HomeLink", "This is a test alert.", "test"):
            raise HLError(f"It's behind the bell at the top, but it couldn't be sent on. {wrong}")
        return f"Look behind the bell at the top{', and on your phone' if self.cfg['phone'] else ''}"


class Diagnostics(Module):
    id, tab, name = "diagnostics", "diagnostics", "Diagnostics"
    about = "Shows how HomeLink itself is doing, and makes a report without passwords or keys."
    rollback = "This module only reads."
    always_on = True
    check_every = 600
    actions = (Action("report", "Download report", needs_enabled=False), Action("test_all", "Test everything that's on", needs_enabled=False))

    async def check(self) -> tuple[str, str]:
        await self.core.sup.call("GET", "/supervisor/ping")
        await self.core.learn()
        await self.core.ha.rest("GET", "/")
        return OK, "Home Assistant and the Supervisor answer"

    async def test(self) -> list[dict[str, Any]]:
        return [(await attempt("Supervisor", self.core.sup.call("GET", "/supervisor/ping")))[0],
                (await attempt("Home Assistant", self.core.ha.rest("GET", "/config"), lambda c: f"Version {c.get('version')}"))[0],
                (await attempt("Live connection", self.core.ha.ws1({"type": "get_config"}), lambda c: str(c.get("state", ""))))[0],
                step("Storage", self.core.writable(), "HomeLink can save its settings" if self.core.writable() else "HomeLink can't save its settings")]

    async def details(self) -> dict[str, Any]:
        up = int(time.monotonic() - self.core.began)
        return {"facts": [fact("HomeLink", VERSION), fact("Running for", f"{up // 86400} days, {up % 86400 // 3600} hours, {up % 3600 // 60} minutes"),
                          fact("Processor type", platform.machine()), fact("Python", platform.python_version()), fact("Background tasks", sum(len(m.tasks) for m in self.core.modules.values()))],
                "tables": [table("Modules", ["Module", "State", "Message", "Last check"], [
                    {"cells": [m.name, m.health.state.replace("_", " "), m.health.message, when(m.health.checked)]} for m in self.core.modules.values()])],
                "log": list(self.core.log_lines)[-200:]}

    async def act(self, action: str, params: dict[str, Any], user: str) -> dict[str, Any]:
        if action == "test_all":
            rows = []
            for module in self.core.modules.values():
                if module.running and module is not self:
                    for s in await self.core.run_test(module):
                        rows.append({"cells": [module.name, s["name"], {True: "Works", False: "Problem", None: "Can't tell"}[s["ok"]], s["detail"]]})
            return {"message": f"{sum(r['cells'][2] == 'Works' for r in rows)} of {len(rows)} checks work", "table": table("Results", ["Module", "Check", "Result", "Detail"], rows)}
        report = {"made": iso(), "homelink": VERSION, "machine": platform.machine(), "python": platform.python_version(),
                  "modules": {m.id: {"on": m.running, "state": m.health.state, "message": m.health.message, "settings": m.cfg,
                                     "secrets_set": [f.key for f in m.fields if f.type == "secret" and m.secret(f.key)]} for m in self.core.modules.values()},
                  "log": list(self.core.log_lines)[-300:], "record": self.core.audit.tail(100)}
        return {"message": "Check the report before you share it: it has your addresses in it, but no passwords or keys.",
                "file": {"name": f"homelink-report-{iso()[:10]}.json", "text": json.dumps(redact(report, self.core.store.known_secrets()), indent=1, ensure_ascii=False)}}


class Administration(Module):
    id, tab, name = "administration", "administration", "Settings and versions"
    about = "Save, move and undo HomeLink's settings."
    rollback = "Every change to the settings is kept. Choose an earlier version below to go back."
    always_on = True
    check_every = 3600
    actions = (
        Action("export", "Download settings", needs_enabled=False),
        Action("import", "Load settings", (Field("text", "Settings file", "file"),), confirm=True, needs_enabled=False),
        Action("rollback", "Go back to this", (Field("version", "Version"),), confirm=True, needs_enabled=False, row=True),
    )

    async def check(self) -> tuple[str, str]:
        return (OK, f"HomeLink {VERSION}") if self.core.writable() else (ERROR, "HomeLink can't save its settings. The disk may be full.")

    async def details(self) -> dict[str, Any]:
        rows = []
        for name in self.core.store.history()[:15]:
            saved = f"{name[:10]}T{name[11:13]}:{name[13:15]}:{name[15:17]}+00:00"
            rows.append({"cells": [when(saved), self._difference(self.core.store.history_item(name))], "actions": [{"id": "rollback", "label": "Go back to this", "params": {"version": name}}]})
        return {"facts": [fact("HomeLink", VERSION), fact("Settings format", SCHEMA)],
                "tables": [table("Earlier settings", ["Saved", "What would change"], rows, "No earlier versions yet")],
                "notes": ["The settings file has no passwords or keys. After loading it on another system, enter those again.",
                          "Updates come through Home Assistant's app page. To go back to an earlier HomeLink, restore the app from a backup made before the update."]}

    def _difference(self, settings: dict[str, Any]) -> str:
        now_, then = self.core.store.settings["modules"], settings["modules"]
        parts = []
        for ident, module in self.core.modules.items():
            a, b = now_.get(ident, {}), then.get(ident, {})
            if bool(a.get("enabled")) != bool(b.get("enabled")):
                parts.append(f"{module.name} {'on' if b.get('enabled') else 'off'}")
            elif a.get("config", {}) != b.get("config", {}):
                parts.append(f"{module.name} settings")
        return ", ".join(parts) or "Nothing"

    def _parse(self, text: str) -> dict[str, Any]:
        """Check a settings file completely before any of it is used."""
        if len(text) > 1_000_000:
            raise HLError("That file is too large")
        try:
            data = json.loads(text)
        except (ValueError, RecursionError) as err:
            raise HLError("That isn't a HomeLink settings file") from err
        if not isinstance(data, dict) or data.get("kind") != "homelink-settings" or not isinstance(data.get("settings"), dict) or not isinstance(data["settings"].get("modules", {}), dict):
            raise HLError("That isn't a HomeLink settings file")
        clean: dict[str, Any] = {"schema": SCHEMA, "modules": {}}
        for ident, entry in migrate(data["settings"])["modules"].items():
            module = self.core.modules.get(ident)
            if module and isinstance(entry, dict) and isinstance(entry.get("config", {}), dict):
                clean["modules"][ident] = {"enabled": entry.get("enabled") is True, "config": self.core.clean(module, entry.get("config", {}), partial=True)}
        return clean

    async def preview(self, action: str, params: dict[str, Any], user: str) -> str:
        settings = self._parse(params["text"]) if action == "import" else self.core.store.history_item(params["version"])
        return f"This would change: {self._difference(settings)}.\nPasswords and keys stay as they are now. You can undo this afterwards."

    async def act(self, action: str, params: dict[str, Any], user: str) -> dict[str, Any] | str:
        if action == "export":
            text = json.dumps({"kind": "homelink-settings", "homelink": VERSION, "made": iso(), "settings": self.core.store.settings}, indent=1, ensure_ascii=False)
            return {"message": "The file has no passwords or keys.", "file": {"name": f"homelink-settings-{iso()[:10]}.json", "text": text}}
        settings = self._parse(params["text"]) if action == "import" else self.core.store.history_item(params["version"])
        await self.core.apply(settings)
        return "The settings are loaded"
