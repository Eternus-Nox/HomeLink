"""Clients for the Supervisor and for Home Assistant itself."""
from __future__ import annotations

import asyncio
import itertools
import json
import os
import re
import time
from typing import Any

import aiohttp

from .net import plain_errors
from .util import HLError, redact_text


class Supervisor:
    """The Supervisor REST API. Its address is fixed, so the address guard does not apply."""

    def __init__(self) -> None:
        self.url = os.environ.get("HL_SUPERVISOR_URL", "http://supervisor").rstrip("/")
        self.token = os.environ.get("SUPERVISOR_TOKEN", "")
        self._session: aiohttp.ClientSession | None = None

    @property
    def available(self) -> bool:
        return bool(self.token)

    @property
    def session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(headers={"Authorization": f"Bearer {self.token}"}, trust_env=False)
        return self._session

    async def close(self) -> None:
        if self._session:
            await self._session.close()

    async def call(self, method: str, path: str, body: Any = None, timeout: float = 30) -> Any:
        if not self.available:
            raise HLError("This needs the Home Assistant Supervisor, which isn't available here")
        try:
            async with self.session.request(method, self.url + path, json=body, timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
                try:
                    data = await resp.json(content_type=None)
                except ValueError:
                    data = None
                if resp.status >= 400 or (isinstance(data, dict) and data.get("result") == "error"):
                    message = data.get("message") if isinstance(data, dict) else None
                    if resp.status == 403 and not message:
                        message = "HomeLink isn't allowed to do that"
                    raise HLError(redact_text(message or f"The Supervisor answered with error {resp.status}"))
                return data.get("data", data) if isinstance(data, dict) else data
        except TimeoutError as err:
            raise HLError("The Supervisor didn't answer in time") from err
        except aiohttp.ClientError as err:
            raise HLError("Can't reach the Supervisor") from err

    async def app(self, slug: str) -> dict[str, Any] | None:
        """What the Supervisor tells about another app, or None when it isn't installed."""
        try:
            info = await self.call("GET", f"/addons/{slug}/info")
        except HLError as err:
            if re.search(r"not installed|does not exist|not exist|error 404", str(err), re.I):
                return None
            raise
        return info if info.get("state") not in (None, "unknown") and info.get("version") is not None else None

    async def job(self, ident: str) -> dict[str, Any] | None:
        """One running or finished job. HomeLink's role may only read the whole list."""
        return next((j for j in (await self.call("GET", "/jobs/info")).get("jobs", []) if j.get("uuid") == ident), None)

    async def download(self, path: str) -> aiohttp.ClientResponse:
        with plain_errors("the Supervisor"):
            resp = await self.session.get(self.url + path, timeout=aiohttp.ClientTimeout(total=None, connect=15, sock_read=300))
        if resp.status != 200:
            resp.release()
            raise HLError(f"The Supervisor refused the download (error {resp.status})")
        return resp


class HomeAssistant:
    """Home Assistant's REST and WebSocket APIs, through the Supervisor's proxy."""

    def __init__(self, supervisor: Supervisor) -> None:
        self.sup = supervisor
        self._ran = -1e9
        self.api = os.environ.get("HL_HA_API", f"{supervisor.url}/core/api").rstrip("/")
        self.ws_url = os.environ.get("HL_HA_WS", f"{supervisor.url}/core/websocket".replace("http", "ws", 1))

    async def rest(self, method: str, path: str, body: Any = None, timeout: float = 30) -> Any:
        if not self.sup.available:
            raise HLError("Home Assistant's API isn't available here")
        try:
            async with self.sup.session.request(method, f"{self.api}{path}", json=body, timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
                text = await resp.text()
                if resp.status >= 400:
                    raise HLError(f"Home Assistant answered with error {resp.status}: {redact_text(text)[:200]}")
                return json.loads(text) if text and "json" in resp.headers.get("Content-Type", "") else text
        except TimeoutError as err:
            raise HLError("Home Assistant didn't answer in time") from err
        except aiohttp.ClientError as err:
            raise HLError("Can't reach Home Assistant") from err

    async def ws(self, *commands: dict[str, Any], timeout: float = 20) -> list[Any]:
        """Run WebSocket commands and return their results in order. A failed command returns an HLError."""
        if not self.sup.available:
            raise HLError("Home Assistant's API isn't available here")
        try:
            async with asyncio.timeout(timeout):
                async with self.sup.session.ws_connect(self.ws_url, max_msg_size=32 * 1024 * 1024) as sock:
                    await sock.receive_json()
                    await sock.send_json({"type": "auth", "access_token": self.sup.token})
                    if (await sock.receive_json()).get("type") != "auth_ok":
                        raise HLError("Home Assistant refused HomeLink's sign-in")
                    ids = itertools.count(1)
                    wanted: dict[int, int] = {}
                    for index, command in enumerate(commands):
                        number = next(ids)
                        wanted[number] = index
                        await sock.send_json({"id": number, **command})
                    results: list[Any] = [None] * len(commands)
                    while wanted:
                        message = await sock.receive_json()
                        if message.get("type") != "result" or message.get("id") not in wanted:
                            continue
                        index = wanted.pop(message["id"])
                        results[index] = message.get("result") if message.get("success") else HLError(
                            redact_text((message.get("error") or {}).get("message") or "Home Assistant refused the request"))
                    return results
        except TimeoutError as err:
            raise HLError("Home Assistant didn't answer in time") from err
        except (aiohttp.ClientError, TypeError) as err:
            raise HLError("Can't reach Home Assistant") from err

    async def ws1(self, command: dict[str, Any]) -> Any:
        result = (await self.ws(command))[0]
        if isinstance(result, HLError):
            raise result
        return result

    async def service(self, domain: str, service: str, data: dict[str, Any]) -> Any:
        return await self.rest("POST", f"/services/{domain}/{service}", data)

    async def running(self) -> bool:
        """Whether Home Assistant has finished starting. Before that, automations don't listen yet."""
        if time.monotonic() - self._ran > 5:
            if (await self.rest("GET", "/config", timeout=10)).get("state", "RUNNING") != "RUNNING":
                return False
            self._ran = time.monotonic()
        return True

    async def app_action(self, what: str, slug: str) -> None:
        """Start, stop or restart another app with Home Assistant's own action, so HomeLink needs no manager rights."""
        services = next((d["services"] for d in await self.rest("GET", "/services") if d["domain"] == "hassio"), {})
        for word in ("app", "addon"):
            if f"{word}_{what}" in services:
                await self.rest("POST", f"/services/hassio/{word}_{what}", {word: slug}, timeout=180)
                return
        raise HLError(f"Home Assistant can't {what} apps for HomeLink. Do it on the app's own page.")

    async def fire(self, event: str, data: dict[str, Any]) -> None:
        await self.rest("POST", f"/events/{event}", data, timeout=10)

    async def entries(self, domain: str) -> list[dict[str, Any]]:
        return await self.ws1({"type": "config_entries/get", "domain": domain})

    async def flow(self, handler: str, *steps: dict[str, Any]) -> dict[str, Any]:
        """Run a config flow with fixed answers. Any form that is left over is cancelled."""
        return await self._flow("/config/config_entries/flow", {"handler": handler, "show_advanced_options": False}, steps)

    async def subflow(self, entry: str, kind: str, *steps: dict[str, Any]) -> dict[str, Any]:
        """The same for a part of an existing connection, such as one conversation agent."""
        return await self._flow("/config/config_entries/subentries/flow", {"handler": [entry, kind]}, steps)

    async def _flow(self, path: str, start: dict[str, Any], steps: tuple[dict[str, Any], ...]) -> dict[str, Any]:
        result = await self.rest("POST", path, start)
        for answers in steps:
            if result.get("type") != "form":
                break
            result = await self.rest("POST", f"{path}/{result['flow_id']}", answers, timeout=60)
            if result.get("errors"):
                await self._cancel(path, result)
                raise HLError(f"Home Assistant said: {', '.join(map(str, result['errors'].values()))}")
        if result.get("type") == "form":
            await self._cancel(path, result)
            raise HLError("Home Assistant asks for more details. Add it under Settings → Devices & services instead.")
        if result.get("type") == "abort":
            reason = result.get("reason", "")
            raise HLError("It's already set up in Home Assistant" if "already" in reason else f"Home Assistant stopped the setup: {reason}")
        return result

    async def _cancel(self, path: str, result: dict[str, Any]) -> None:
        try:
            await self.rest("DELETE", f"{path}/{result['flow_id']}")
        except HLError:
            pass
