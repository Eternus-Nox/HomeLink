"""The second web server: webhooks and the MCP server. It is only open while one of them is on."""
from __future__ import annotations

import ipaddress
import os
from typing import TYPE_CHECKING

from aiohttp import web

if TYPE_CHECKING:
    from .core import Core


class Listener:
    def __init__(self, core: Core) -> None:
        self.core = core
        self.port = int(os.environ.get("HL_LISTENER_PORT", "8098"))
        self.shown_port: int | str = "port"
        self.runner: web.AppRunner | None = None
        self.error = ""

    @staticmethod
    def sender(request: web.Request) -> str:
        """The sender's address. Through HomeLink's own tunnel everything comes from inside, and Cloudflare says who it was."""
        peer = request.remote or "?"
        local = request.transport.get_extra_info("sockname") if request.transport else None
        if peer == "127.0.0.1" or (local and peer == local[0]):
            try:
                return str(ipaddress.ip_address(request.headers.get("Cf-Connecting-Ip", "")))
            except ValueError:
                pass
        return peer

    @property
    def running(self) -> bool:
        return self.runner is not None

    def _wanted(self) -> bool:
        return self.core.module("webhooks").running or self.core.module("mcp").serving

    async def sync(self) -> None:
        if self._wanted() and not self.runner:
            app = web.Application(client_max_size=2 * 1024 * 1024)
            app.router.add_post("/hook/{id}", self.core.module("webhooks").receive)
            app.router.add_post("/mcp", self.core.module("mcp").serve)
            app.router.add_get("/mcp", self._no_stream)
            app.on_response_prepare.append(self._headers)
            runner = web.AppRunner(app, access_log=None, handle_signals=False, keepalive_timeout=20, shutdown_timeout=2)
            await runner.setup()
            try:
                await web.TCPSite(runner, "0.0.0.0", self.port).start()
            except OSError:
                await runner.cleanup()
                self.error = f"Port {self.port} is already in use"
                return
            self.runner, self.error = runner, ""
        elif not self._wanted() and self.runner:
            runner, self.runner = self.runner, None
            await runner.cleanup()

    async def _no_stream(self, _request: web.Request) -> web.Response:
        return web.Response(status=405, headers={"Allow": "POST"})

    async def _headers(self, _request: web.Request, response: web.StreamResponse) -> None:
        response.headers.update({"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store", "Server": "HomeLink"})
