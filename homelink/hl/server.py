"""The dashboard's web server. Only Home Assistant's ingress may reach it, and only administrators may use it."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
import time
from pathlib import Path
from typing import Any

from aiohttp import web

from . import VERSION
from .core import Core
from .modules import TABS
from .modules.base import Action, Field, Module
from .util import HLError

log = logging.getLogger("homelink.web")
WEB = Path(__file__).resolve().parent.parent / "web"
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; media-src 'self' data: blob:; "
       "form-action 'none'; base-uri 'none'; frame-ancestors 'self'")
USER, NAME = web.RequestKey("user", str), web.RequestKey("name", str)
FILES = {"": "index.html", "app.js": "app.js", "style.css": "style.css"}


class Dashboard:
    def __init__(self, core: Core) -> None:
        self.core = core
        self.peers = [ipaddress.ip_network(p) for p in os.environ.get("HL_INGRESS_PEERS", "172.30.32.2/32").split(",")]
        self._key = secrets.token_bytes(32)
        self._admins: dict[str, tuple[float, bool]] = {}
        self._confirm: dict[str, tuple[float, str]] = {}

    def app(self) -> web.Application:
        app = web.Application(middlewares=[self._guard], client_max_size=2 * 1024 * 1024)
        app.router.add_get("/", self._file)
        app.router.add_get("/{name:app\\.js|style\\.css}", self._file)
        app.router.add_get("/api/overview", self._overview)
        app.router.add_get("/api/modules/{id}", self._module)
        app.router.add_get("/api/modules/{id}/details", self._details)
        app.router.add_get("/api/modules/{id}/choices/{key}", self._choices)
        app.router.add_post("/api/modules/{id}/settings", self._settings)
        app.router.add_post("/api/modules/{id}/test", self._test)
        app.router.add_post("/api/modules/{id}/actions/{action}", self._action)
        app.router.add_get("/api/inbox", self._inbox)
        app.router.add_post("/api/inbox/{what:seen|clear}", self._inbox_change)
        app.router.add_post("/api/cameras/webrtc", self._webrtc)
        return app

    # who may come in ---------------------------------------------------------
    async def _is_admin(self, user: str, groups: str | None) -> bool:
        # Home Assistant itself decides. The group header alone isn't enough: an older Supervisor passes on what the browser made up.
        if groups is not None and "system-admin" not in groups.split(","):
            return False
        moment = time.monotonic()
        if (known := self._admins.get(user)) and moment - known[0] < 60:
            return known[1]
        try:
            users = await self.core.ha.ws1({"type": "config/auth/list"})
        except HLError:
            return False  # can't tell, so no
        found = next((u for u in users if u.get("id") == user), None)
        admin = bool(found and found.get("is_active", True) and (found.get("is_owner") or "system-admin" in found.get("group_ids", [])))
        self._admins[user] = (moment, admin)
        return admin

    def _csrf(self, user: str) -> str:
        return hmac.new(self._key, user.encode(), hashlib.sha256).hexdigest()

    @web.middleware
    async def _guard(self, request: web.Request, handler: Any) -> web.StreamResponse:
        try:
            response = await self._checked(request, handler)
        except web.HTTPException as err:
            response = self._error(err.reason if err.status in (404, 405, 413) else "Something went wrong", err.status)
        except HLError as err:
            response = self._error(self._safe(err), 400)
        except Exception as err:  # noqa: BLE001 - never show internals to the browser
            log.exception("Unexpected error in %s", request.path)
            response = self._error(f"HomeLink ran into a problem ({type(err).__name__}). The details are in the log under Diagnostics.", 500)
        response.headers.update({"Content-Security-Policy": CSP, "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
                                 "Cache-Control": "no-store", "X-Frame-Options": "SAMEORIGIN", "Cross-Origin-Resource-Policy": "same-origin", "Server": "HomeLink"})
        return response

    async def _checked(self, request: web.Request, handler: Any) -> web.StreamResponse:
        try:
            peer = ipaddress.ip_address((request.transport.get_extra_info("peername") or ("0.0.0.0",))[0])  # type: ignore[union-attr]
        except (ValueError, AttributeError):
            return self._error("Not allowed", 403)
        if not any(peer in n for n in self.peers if n.version == peer.version):
            return self._error("Open HomeLink from the Home Assistant sidebar", 403)
        user = request.headers.get("X-Remote-User-Id", "")
        name = request.headers.get("X-Remote-User-Display-Name") or request.headers.get("X-Remote-User-Name") or "Admin"
        if not user or not await self._is_admin(user, request.headers.get("X-Remote-User-Groups")):
            self.core.audit.log(name if user else "?", "dashboard.refused", request.path, "refused")
            return self._error("Only administrators can use HomeLink", 403)
        request[USER], request[NAME] = user, name[:80]
        if request.method not in ("GET", "HEAD"):
            if request.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin" or request.content_type != "application/json" \
                    or not hmac.compare_digest(request.headers.get("X-HomeLink-CSRF", "").encode(), self._csrf(user).encode()):
                self.core.audit.log(name, "dashboard.refused", request.path, "refused", reason="CSRF")
                return self._error("Your page is out of date. Reload it and try again.", 403)
        return await handler(request)

    def _safe(self, err: Any) -> str:
        return self.core.modules["security"].safe(err)

    @staticmethod
    def _error(message: str, status: int) -> web.Response:
        return web.json_response({"error": message}, status=status)

    @staticmethod
    async def _body(request: web.Request) -> dict[str, Any]:
        try:
            data = await request.json()
        except (ValueError, RecursionError) as err:
            raise HLError("The request can't be read") from err
        if not isinstance(data, dict):
            raise HLError("The request can't be read")
        return data

    # pages ---------------------------------------------------------------------
    async def _file(self, request: web.Request) -> web.StreamResponse:
        return web.FileResponse(WEB / FILES[request.match_info.get("name", "")])

    def _health(self, module: Module) -> dict[str, Any]:
        h = module.health
        return {"id": module.id, "tab": module.tab, "name": module.name, "on": module.always_on or self.core.store.enabled(module.id),
                "state": h.state, "message": h.message, "since": h.since, "checked": h.checked, "locked": module.always_on}

    async def _overview(self, request: web.Request) -> web.Response:
        return web.json_response({"version": VERSION, "user": request[NAME], "csrf": self._csrf(request[USER]), "unread": self.core.inbox.unread,
                                  "tabs": [{"id": i, "name": n} for i, n in TABS], "modules": [self._health(m) for m in self.core.modules.values()]})

    @staticmethod
    def _field(field: Field, value: Any = None) -> dict[str, Any]:
        return {"key": field.key, "label": field.label, "type": field.type, "help": field.help, "options": field.options, "min": field.min, "max": field.max,
                "value": field.default if value is None else value}

    async def _module(self, request: web.Request) -> web.Response:
        module = self.core.module(request.match_info["id"])
        cfg = module.cfg
        fields = [{**self._field(f), "value": "", "saved": bool(module.secret(f.key))} if f.type == "secret" else self._field(f, cfg[f.key]) for f in module.fields]
        return web.json_response({**self._health(module), "about": module.about, "rollback": module.rollback, "fields": fields, "running": module.running,
                                  "actions": [{"id": a.id, "label": a.label, "confirm": a.confirm, "danger": a.danger, "row": a.row, "help": a.help,
                                               "needs_enabled": a.needs_enabled, "fields": [self._field(f) for f in a.fields]} for a in module.actions]})

    async def _details(self, request: web.Request) -> web.Response:
        """Kept apart from the card itself, so a service that doesn't answer never holds up the page."""
        module = self.core.module(request.match_info["id"])
        details: dict[str, Any] = {}
        if module.running:
            try:
                async with asyncio.timeout(20):
                    details = await module.details()
            except HLError as err:
                details = {"error": self._safe(err)}
            except TimeoutError:
                details = {"error": "It takes too long to get the details"}
        return web.json_response({**self._health(module), "details": details})

    async def _choices(self, request: web.Request) -> web.Response:
        """Asked for after the card is there, because it may have to come from another service."""
        module, key = self.core.module(request.match_info["id"]), request.match_info["key"]
        if not any(f.key == key and f.type == "choice" for f in (*module.fields, *(f for a in module.actions for f in a.fields))):
            raise HLError("That list doesn't exist")
        try:
            async with asyncio.timeout(15):
                return web.json_response({"choices": await module.choices(key)})
        except TimeoutError as err:
            raise HLError("It takes too long to get the list") from err

    async def _settings(self, request: web.Request) -> web.Response:
        data, ident = await self._body(request), request.match_info["id"]
        enabled = data.get("enabled")
        if enabled is not None and not isinstance(enabled, bool):
            raise HLError("The request can't be read")
        values, secret_values = data.get("values", {}), data.get("secrets", {})
        if not isinstance(values, dict) or not isinstance(secret_values, dict):
            raise HLError("The request can't be read")
        await self.core.configure(ident, values, secret_values, enabled, request[NAME])
        return web.json_response({"message": "Saved", "module": self._health(self.core.module(ident))})

    async def _test(self, request: web.Request) -> web.Response:
        module = self.core.module(request.match_info["id"])
        if not module.running and not module.missing():
            raise HLError(f"Turn on {module.name} first")
        steps = await self.core.run_test(module)
        self.core.audit.log(request[NAME], "module.test", module.id, "failed" if any(s["ok"] is False for s in steps) else "ok")
        await module.refresh() if module.running else None
        return web.json_response({"steps": [{**s, "detail": module.safe(s["detail"])} for s in steps]})

    def _params(self, module: Module, action: Action, given: Any) -> dict[str, Any]:
        if not isinstance(given, dict) or set(given) - {f.key for f in action.fields}:
            raise HLError("The request can't be read")
        out = {}
        for field in action.fields:
            value = given.get(field.key, field.default)
            if field.type == "file":
                if not isinstance(value, str):
                    raise HLError("Choose a file")
                out[field.key] = value
            else:
                out[field.key] = field.clean(value)
        return out

    async def _action(self, request: web.Request) -> web.Response:
        module = self.core.module(request.match_info["id"])
        action = next((a for a in module.actions if a.id == request.match_info["action"]), None)
        if not action:
            raise HLError("That action doesn't exist")
        if action.needs_enabled and not module.running:
            raise HLError(f"Turn on {module.name} first")
        data = await self._body(request)
        params = self._params(module, action, data.get("params") or {})
        if action.confirm:
            # The confirmation is tied to this person, action and input, works once, and expires.
            bound = json.dumps([request[USER], module.id, action.id, params], sort_keys=True)
            moment = time.monotonic()
            self._confirm = {k: v for k, v in self._confirm.items() if moment - v[0] < 300}
            given = data.get("confirm")
            if not given:
                summary = await module.preview(action.id, params, request[NAME])
                token = secrets.token_urlsafe(24)
                self._confirm[token] = (moment, bound)
                return web.json_response({"confirm": token, "summary": module.safe(summary), "danger": action.danger, "label": action.label.rstrip("…")})
            held = self._confirm.pop(str(given), None)
            if not held or held[1] != bound:
                raise HLError("That confirmation has expired. Try again.")
        try:
            result = await module.act(action.id, params, request[NAME])
        except HLError as err:
            self.core.audit.log(request[NAME], f"{module.id}.{action.id}", str(params.get("id") or params.get("name") or params.get("slug") or ""), "failed", error=str(err))
            raise
        self.core.audit.log(request[NAME], f"{module.id}.{action.id}", str(params.get("name") or params.get("slug") or params.get("app") or ""))
        if module.running:
            module.spawn(module.refresh(), "refresh")
        return web.json_response(result if isinstance(result, dict) else {"message": result or "Done"})

    async def _inbox(self, _request: web.Request) -> web.Response:
        return web.json_response({"messages": self.core.messages()})

    async def _inbox_change(self, request: web.Request) -> web.Response:
        ident = (await self._body(request)).get("id", "")
        if not isinstance(ident, str):
            raise HLError("The request can't be read")
        if request.match_info["what"] == "seen":
            self.core.inbox.seen()
        else:
            self.core.inbox.clear(ident)
        return web.json_response({"messages": self.core.messages()})

    async def _webrtc(self, request: web.Request) -> web.Response:
        data = await self._body(request)
        sdp = await self.core.module("cameras").offer(str(data.get("stream", "")), str(data.get("sdp", "")), request[NAME])
        return web.json_response({"sdp": sdp})
