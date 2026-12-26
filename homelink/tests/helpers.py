"""An in-process stand-in for the Supervisor, Home Assistant and outside services."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
import re
import socket
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from aiohttp import web

from hl.core import Core
from hl.net import Guard, Reply

logging.disable(logging.CRITICAL)
# What the Supervisor allows an app with the role "backup". The same rules as in its own source code.
ALLOWED = re.compile(r"^(?:/.+/info|/backups.*|/addons/self/(?!security|update)[^/]+|/info|/services.*|/discovery.*|/core/api/.*|/supervisor/ping)$")
APP = Path(__file__).parents[1]
ARCH = "arm64" if platform.machine() == "aarch64" else "amd64"
PROGRAM, TURN = (APP / name / f"homelink-{name}-{ARCH}" for name in ("wireguard", "turn"))
ADMIN = {"X-Remote-User-Id": "u-admin", "X-Remote-User-Display-Name": "Sam", "X-Remote-User-Groups": "system-admin"}


async def serve(app: web.Application) -> tuple[web.AppRunner, int]:
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]


def free_port() -> int:
    """A port that is free for both UDP and TCP."""
    while True:
        with socket.socket() as tcp, socket.socket(type=socket.SOCK_DGRAM) as udp:
            tcp.bind(("0.0.0.0", 0))
            try:
                udp.bind(("0.0.0.0", tcp.getsockname()[1]))
            except OSError:
                continue
            return tcp.getsockname()[1]


class World:
    """Supervisor + Home Assistant in one small server."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self.events: list[tuple[str, Any]] = []
        self.services: list[tuple[str, Any]] = []
        self.addons: dict[str, dict[str, Any]] = {}
        self.backups: list[dict[str, Any]] = []
        self.files: dict[str, bytes] = {}
        self.new_file = b""
        self.fail_events = 0
        self.job_errors: list[dict[str, Any]] = []
        self.entries: dict[str, list[dict[str, Any]]] = {}
        self.config = {"version": "2026.12.3", "time_zone": "America/New_York", "internal_url": "", "external_url": "", "components": ["zeroconf"], "state": "RUNNING"}
        self.states = [{"entity_id": "light.kitchen", "state": "on"}]
        self.users = [{"id": "u-admin", "name": "Sam", "is_owner": True, "is_active": True, "group_ids": ["system-admin"]},
                      {"id": "u-kid", "name": "Kid", "is_owner": False, "is_active": True, "group_ids": ["system-users"]}]
        self.hardware: list[dict[str, Any]] = []
        self.word = "app"
        self.jobs: list[dict[str, Any]] | None = None
        self.refused: list[str] = []
        self.slow = 0.0
        self.exposed: dict[str, dict[str, bool]] = {}
        self.areas: list[dict[str, str]] = []
        self.plans: dict[str, Any] = {}  # what Home Assistant would do with a sentence
        self.spoken: list[str] = []
        self.ports: dict[str, Any] = {"8098/tcp": 8098, "10220/tcp": None, "51820/udp": None, "3478/udp": None, "3478/tcp": None}
        self.restarts = 0
        self.ice: list[dict[str, Any]] = []
        self.registry: dict[str, list[dict[str, Any]]] = {"config/entity_registry/list": [], "config/device_registry/list": []}
        self.extra: Any = None  # answers for one test: (method, path, body) for REST, ("WS", type, message) for the WebSocket
        self.cards: list[dict[str, Any]] = [{"interface": "eth0", "primary": True, "enabled": True, "ipv4": {"address": ["192.168.50.10/24"], "gateway": "192.168.50.1"}}]

    def app(self) -> web.Application:
        app = web.Application(client_max_size=50_000_000)
        app.router.add_get("/core/websocket", self.ws)
        app.router.add_route("*", "/{path:.*}", self.http)
        return app

    async def http(self, request: web.Request) -> web.StreamResponse:
        assert request.headers["Authorization"] == "Bearer sup-token"
        path, method = "/" + request.match_info["path"], request.method
        body = await request.json() if request.can_read_body else None
        self.calls.append((method, path, body))
        if self.slow:
            await asyncio.sleep(self.slow)
        if not ALLOWED.match(path):
            self.refused.append(path)
            return web.json_response({"result": "error", "message": "Forbidden"}, status=403)
        ok = lambda data=None: web.json_response({"result": "ok", "data": data if data is not None else {}})  # noqa: E731
        no = lambda message, status=400: web.json_response({"result": "error", "message": message}, status=status)  # noqa: E731
        if path.startswith("/core/api"):
            return await self.ha(method, path[9:], body)
        if path == "/supervisor/ping":
            return ok()
        if path == "/hardware/info":
            return ok({"devices": self.hardware})
        if path == "/addons/self/info":
            return ok({"hostname": "local-homelink", "network": self.ports, "protected": True, "apparmor": "profile"})
        if path == "/network/info":
            return ok({"interfaces": self.cards})
        if path == "/addons/self/options":
            assert method == "POST" and list(body) == ["network"], body
            self.ports = dict(body["network"])
            return ok()
        if path == "/addons/self/restart":
            assert method == "POST"
            self.restarts += 1
            return ok()
        if path.startswith("/addons/"):
            _, _, slug, what = path.split("/")
            if slug not in self.addons:
                return no("App is not installed", 400)
            return ok({**self.addons[slug], "options": {}})  # the Supervisor keeps other apps' settings from this role
        if path == "/backups":
            return ok({"backups": self.backups})
        if path == "/backups/new/full":
            slug = f"new{len(self.backups):05d}"
            self.backups.append({"slug": slug, "name": body["name"], "date": "2026-12-24T03:40:00+00:00", "size_bytes": len(self.new_file), "protected": True})
            self.files[slug] = self.new_file
            return ok({"job_id": "job1"})
        if path == "/jobs/info":
            jobs = self.jobs if self.jobs is not None else [{"uuid": u, "name": "x", "done": True, "progress": 100, "errors": self.job_errors} for u in ("job1", "job2")]
            return ok({"ignore_conditions": [], "jobs": jobs})
        if path.startswith("/backups/"):
            slug = path.split("/")[2]
            if path.endswith("/download"):
                return web.Response(body=self.files[slug])
            if method == "DELETE":
                self.backups = [b for b in self.backups if b["slug"] != slug]
                return ok()
            return ok({"job_id": "job2"})
        return no("Not found", 404)

    async def ha(self, method: str, path: str, body: Any) -> web.Response:
        if self.extra and (answer := self.extra(method, path, body)) is not None:
            return web.json_response(answer[1], status=answer[0])
        if path == "/config":
            return web.json_response(self.config)
        if path == "/conversation/process":
            assert body["agent_id"] == "conversation.home_assistant"
            self.spoken.append(body["text"])
            return web.json_response({"response": {"response_type": "action_done", "speech": {"plain": {"speech": f"Did: {body['text']}"}}}})
        if path == "/states":
            return web.json_response(self.states)
        if path == "/services":
            return web.json_response([{"domain": "notify", "services": {"mobile_app_phone": {}, "family": {}}},
                                      {"domain": "hassio", "services": {f"{self.word}_{what}": {} for what in ("start", "stop", "restart")}}])
        if path.startswith("/services/hassio/"):
            word, what = path[17:].split("_")
            assert word == self.word and list(body) == [word], (path, body)
            self.addons[body[word]]["state"] = "stopped" if what == "stop" else "started"
            return web.json_response([])
        if path.startswith("/services/"):
            self.services.append((path[10:], body))
            return web.json_response([])
        if path.startswith("/events/"):
            if self.fail_events:
                self.fail_events -= 1
                return web.json_response({"message": "starting up"}, status=503)
            self.events.append((path[8:], body))
            return web.json_response({"message": "ok"})
        return web.json_response({"message": "API running."})

    async def ws(self, request: web.Request) -> web.WebSocketResponse:
        sock = web.WebSocketResponse()
        await sock.prepare(request)
        await sock.send_json({"type": "auth_required"})
        good = (await sock.receive_json())["access_token"] == "sup-token"
        await sock.send_json({"type": "auth_ok" if good else "auth_invalid"})
        async for message in sock:
            data = json.loads(message.data)
            result: Any = {"config/auth/list": self.users, "get_config": self.config}.get(data["type"])
            if data["type"] == "web_rtc/ice_servers":
                result = self.ice
            if data["type"] == "config_entries/get":
                result = self.entries.get(data["domain"], [])
            if data["type"] == "conversation/agent/homeassistant/debug":
                result = {"results": [self.plans.get(s.lower()) for s in data["sentences"]]}
            if data["type"] == "homeassistant/expose_entity/list":
                result = {"exposed_entities": self.exposed}
            if data["type"] == "config/area_registry/list":
                result = self.areas
            if data["type"] in self.registry:
                result = self.registry[data["type"]]
            if self.extra and (answer := self.extra("WS", data["type"], data)) is not None:
                result = answer
            await sock.send_json({"id": data["id"], "type": "result", "success": True, "result": result})
        return sock


class Case(unittest.IsolatedAsyncioTestCase):
    """Starts a World and a Core that may only talk to this computer."""

    async def asyncSetUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.world = World()
        self.runners: list[web.AppRunner] = []
        self.sup_port = await self.host(self.world.app())
        programs = Path(self.temp.name) / "programs"
        programs.mkdir()
        for file in (PROGRAM, TURN):
            (programs / file.name.rsplit("-", 1)[0]).symlink_to(file)
        os.environ.update(HL_SUPERVISOR_URL=f"http://127.0.0.1:{self.sup_port}", SUPERVISOR_TOKEN="sup-token",
                          HL_LISTENER_PORT="0", HL_INGRESS_PEERS="127.0.0.1/32", HL_VOICE_PORT="0", HL_AI_PORT="0", HL_LISTENER_HOST="127.0.0.1",
                          HL_PROGRAMS=str(programs), HL_WIREGUARD_PORT="0", HL_TURN_PORT=str(free_port()))
        self.core = self.make_core()
        self.outside: dict[str, Any] = {}
        real = self.core.http.request

        async def request(method: str, url: str, **kw: Any) -> Reply:
            """Outside addresses are answered from self.outside, everything else is real."""
            self.core.http.check_url(url, kw.get("policy", "local"))
            for start, answer in self.outside.items():
                if url.startswith(start):
                    value = answer(method, url, kw) if callable(answer) else answer
                    if isinstance(value, Exception):
                        raise value
                    status, body = value if isinstance(value, tuple) else (200, value)
                    return Reply(status, {"Content-Type": "application/json"}, body if isinstance(body, bytes) else json.dumps(body).encode(), url)
            return await real(method, url, **kw)
        self.core.http.request = request  # type: ignore[method-assign]

    def make_core(self) -> Core:
        return Core(Path(self.temp.name) / "data", guard=Guard(["127.0.0.0/8"]), poll=0.001)

    async def host(self, app: web.Application) -> int:
        runner, port = await serve(app)
        self.runners.append(runner)
        return port

    async def asyncTearDown(self) -> None:
        await self.core.stop()
        for runner in self.runners:
            await runner.cleanup()
        self.temp.cleanup()

    async def setup(self, ident: str, values: dict[str, Any] | None = None, secrets: dict[str, str] | None = None, on: bool = True) -> Any:
        await self.core.configure(ident, values or {}, secrets or {}, on, "Sam")
        return self.core.module(ident)

    async def until(self, check: Any, seconds: float = 8) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if check():
                return
            await asyncio.sleep(0.02)
        self.fail("It didn't happen in time")
