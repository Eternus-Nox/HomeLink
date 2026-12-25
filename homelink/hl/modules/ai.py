"""Ollama, graphics card checks, and the Model Context Protocol."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
import secrets
import time
from typing import Any

from aiohttp import web

from .. import VERSION
from ..net import LOCAL, plain_errors
from ..util import HLError, human_size, iso, redact
from .base import ERROR, OK, WARNING, Action, Field, Module, attempt, fact, step, table, when
from .webhooks import RateLimit

MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}")


class Ollama(Module):
    id, tab, name = "ollama", "ai", "Ollama"
    about = "Connects to your own AI models on this or another computer."
    rollback = "Turn this off. The Ollama integration in Home Assistant keeps working on its own."
    check_every = 120
    fields = (
        Field("url", "Ollama address", "url", help="Such as http://192.168.1.50:11434"),
        Field("api_key", "API key", "secret", help="Only if your server asks for one"),
        Field("model", "Model to use for tests", "str", help="Leave empty for the first one"),
        Field("timeout", "Longest answer time in seconds", "int", 90, min=5, max=600),
        Field("allow_changes", "Allow downloading and deleting models", "bool", False),
    )
    actions = (
        Action("ask", "Ask", (Field("prompt", "Question", default="Say hello in five words."), Field("model", "Model", help="Leave empty for the model above"))),
        Action("pull", "Download model", (Field("model", "Model", help="Such as llama3.2:3b"),), confirm=True),
        Action("delete", "Delete", (Field("model", "Model"),), confirm=True, danger=True, row=True),
        Action("unload", "Free memory", (Field("model", "Model"),), row=True),
        Action("connect", "Add to Home Assistant", confirm=True),
    )

    def __init__(self, core: Any) -> None:
        super().__init__(core)
        self.pulling: dict[str, Any] = {}
        self._one = asyncio.Semaphore(1)

    def validate(self, cfg: dict[str, Any]) -> dict[str, Any]:
        if cfg["url"]:
            cfg["url"] = self.core.http.check_url(cfg["url"].rstrip("/"), LOCAL)
        if cfg["model"]:
            self._model(cfg["model"])
        return cfg

    def missing(self) -> str:
        return "" if self.cfg["url"] else "Add the address of your Ollama server"

    @staticmethod
    def _model(name: Any) -> str:
        if not MODEL.fullmatch(str(name or "").strip()):
            raise HLError("That isn't a model name")
        return str(name).strip()

    async def call(self, method: str, path: str, body: Any = None, timeout: float = 15) -> Any:
        if not self.cfg["url"]:
            raise HLError("Add the address of your Ollama server")
        key = self.secret("api_key")
        reply = await self.core.http.request(method, self.cfg["url"] + path, policy=LOCAL, json_body=body, timeout=timeout,
                                             headers={"Authorization": f"Bearer {key}"} if key else {})
        if reply.status in (401, 403):
            raise HLError("Ollama refused the API key")
        data = reply.json() if reply.body and (reply.ok or reply.body[:1] == b"{") else {}
        if not reply.ok:
            raise HLError(f"Ollama said: {str(data.get('error', f'error {reply.status}'))[:200]}")
        return data

    async def models(self) -> list[dict[str, Any]]:
        return (await self.call("GET", "/api/tags")).get("models") or []

    async def loaded(self) -> list[dict[str, Any]]:
        return (await self.call("GET", "/api/ps")).get("models") or []

    async def ask(self, prompt: str, model: str = "") -> dict[str, Any]:
        prompt = str(prompt).strip()[:4000]
        if not prompt:
            raise HLError("Enter a question")
        name = model or self.cfg["model"]
        if not name:
            found = [m for m in await self.models() if "embed" not in m["name"]]
            if not found:
                raise HLError("Ollama has no models yet")
            name = found[0]["name"]
        if self._one.locked():
            raise HLError("Ollama is still answering another question")
        async with self._one:
            return await self.call("POST", "/api/generate", {"model": self._model(name), "prompt": prompt, "stream": False,
                                                             "options": {"num_predict": 300}}, timeout=self.cfg["timeout"])

    async def check(self) -> tuple[str, str]:
        version = (await self.call("GET", "/api/version")).get("version", "?")
        names = [m["name"] for m in await self.models()]
        if not names:
            return WARNING, f"Ollama {version} has no models yet"
        if self.cfg["model"] and self.cfg["model"] not in names and f"{self.cfg['model']}:latest" not in names:
            return WARNING, f"The model {self.cfg['model']} isn't on the server"
        return OK, f"Ollama {version} with {len(names)} model{'s' if len(names) != 1 else ''}"

    async def details(self) -> dict[str, Any]:
        loaded = {m["name"]: m for m in await self.loaded()}
        rows = []
        for m in await self.models():
            live, info = loaded.get(m["name"]), m.get("details") or {}
            buttons = ([{"id": "unload", "label": "Free memory", "params": {"model": m["name"]}}] if live else []) + (
                [{"id": "delete", "label": "Delete", "params": {"model": m["name"]}}] if self.cfg["allow_changes"] else [])
            rows.append({"cells": [m["name"], human_size(m.get("size")), f"{info.get('parameter_size', '')} {info.get('quantization_level', '')}".strip() or "—",
                                   placement(live) if live else "Not loaded"], "actions": buttons})
        return {"progress": self.pulling or None, "tables": [table("Models", ["Name", "Size", "Type", "In memory"], rows)]}

    async def test(self) -> list[dict[str, Any]]:
        first, _ = await attempt("Server", self.call("GET", "/api/version"), lambda v: f"Version {v.get('version')}")
        if not first["ok"]:
            return [first]
        began = time.monotonic()
        answer, _ = await attempt("Short answer", self.ask("Reply with the word ready."), lambda r: f"“{str(r.get('response', '')).strip()[:80]}” in {time.monotonic() - began:.1f} s")
        steps = [first, answer]
        entries = await self.core.ha.entries("ollama")
        steps.append(step("Home Assistant", bool(entries) or None, f"{len(entries)} Ollama connection{'s' if len(entries) != 1 else ''}" if entries else "Not added yet"))
        return steps

    async def preview(self, action: str, params: dict[str, Any], user: str) -> str:
        if action == "connect":
            return f"Add your Ollama server ({self.cfg['url']}) to Home Assistant. After that you can choose a model there as a voice assistant's brain."
        if not self.cfg["allow_changes"]:
            raise HLError("Changing models is turned off in the settings")
        model = self._model(params["model"])
        return f"Download {model} to your Ollama server. This can be many gigabytes." if action == "pull" else f"Delete {model} from your Ollama server. You can download it again later."

    async def _pull(self, model: str) -> None:
        self.pulling = {"label": f"Downloading {model}", "progress": 0, "stage": ""}
        try:
            resp = await self.core.http.stream("POST", self.cfg["url"] + "/api/pull", json={"model": model, "stream": True},
                                               headers={"Authorization": f"Bearer {self.secret('api_key')}"} if self.secret("api_key") else {})
            try:
                with plain_errors("Ollama"):
                    async for raw in resp.content:
                        try:
                            line = json.loads(raw)
                        except ValueError:
                            continue
                        if line.get("error"):
                            raise HLError(f"Ollama said: {str(line['error'])[:200]}")
                        if line.get("total"):
                            self.pulling["progress"] = round(100 * line.get("completed", 0) / line["total"], 1)
                        self.pulling["stage"] = str(line.get("status", ""))[:80]
                        if line.get("status") == "success":
                            self.core.notify("ollama_pull", "Model ready", f"{model} is downloaded.")
                            return
            finally:
                resp.close()
            raise HLError("The download stopped halfway")
        except HLError as err:
            self.core.notify("ollama_pull", "Model download failed", f"{model}: {err}")
        finally:
            self.pulling = {}

    async def act(self, action: str, params: dict[str, Any], user: str) -> dict[str, Any] | str:
        if action == "ask":
            reply = await self.ask(params["prompt"], params.get("model", ""))
            return {"message": str(reply.get("response", "")).strip() or "It gave an empty answer", "stay": True}
        if action == "connect":
            key = self.secret("api_key")
            await self.core.ha.flow("ollama", {"url": self.cfg["url"], **({"api_key": key} if key else {})})
            return "Added. Open Settings → Devices & services → Ollama to add a conversation agent."
        model = self._model(params["model"])
        if action == "unload":
            await self.call("POST", "/api/generate", {"model": model, "keep_alive": 0})
            return f"{model} is taken out of memory"
        if not self.cfg["allow_changes"]:
            raise HLError("Changing models is turned off in the settings")
        if action == "pull":
            if self.pulling:
                raise HLError("Another model is still downloading")
            self.spawn(self._pull(model), "pull")
            return "The download has started"
        await self.call("DELETE", "/api/delete", {"model": model})
        return f"{model} is deleted"


def placement(model: dict[str, Any]) -> str:
    """Where a loaded model really runs, from Ollama's own numbers."""
    size, vram = model.get("size") or 0, model.get("size_vram") or 0
    if not size:
        return "Unknown"
    share = round(100 * min(vram, size) / size)
    return "All on the graphics card" if share >= 99 else "All on the processor" if share == 0 else f"{share}% on the graphics card, the rest on the processor"


class Gpu(Module):
    id, tab, name = "gpu", "ai", "Graphics card"
    about = "Finds graphics cards in this device and measures whether your AI models really run on one."
    rollback = "This module only looks. Turning it off changes nothing."
    check_every = 900
    fields = (Field("expect", "AI models should run on a graphics card", "bool", False, help="Get a warning when a model runs on the processor instead"),)

    async def local(self) -> list[tuple[str, str]]:
        """Cards the Supervisor sees in this device, and what Home Assistant OS can do with them."""
        out: dict[str, str] = {}
        for device in (await self.core.sup.call("GET", "/hardware/info")).get("devices", []):
            path, sub, attrs = device.get("dev_path") or "", device.get("subsystem") or "", device.get("attributes") or {}
            if path.startswith("/dev/nvidia"):
                out["NVIDIA card"] = "Found, but Home Assistant OS has no NVIDIA driver for apps. Run the models on another computer."
            elif path.startswith("/dev/dri/render"):
                driver = str(attrs.get("ID_PATH", ""))
                out[f"Video chip {path.rsplit('/', 1)[1]}"] = "Can help apps that support it with video. Ollama doesn't use it." + (f" ({driver})" if driver else "")
            elif path == "/dev/kfd":
                out["AMD compute"] = "Found. Few apps on Home Assistant OS can use it."
            elif sub == "apex" or path.startswith("/dev/apex"):
                out["Coral accelerator"] = "Good for camera detection in Frigate. It can't run language models."
        return list(out.items())

    async def remote(self) -> list[dict[str, Any]]:
        ollama = self.core.module("ollama")
        return await ollama.loaded() if ollama.cfg["url"] else []

    async def check(self) -> tuple[str, str]:
        cards = await self.local()
        slow = [m["name"] for m in await self.remote() if (m.get("size_vram") or 0) < 0.99 * (m.get("size") or 1)]
        if slow and self.cfg["expect"]:
            return WARNING, f"Not fully on the graphics card: {', '.join(slow)}"
        return OK, f"{len(cards)} found in this device" if cards else "None in this device. Models run on the processor or on another computer."

    async def details(self) -> dict[str, Any]:
        cards = await self.local()
        try:
            models = await self.remote()
        except HLError:
            models = []
        return {"tables": [table("In this device", ["Card", "What it can do"], [{"cells": list(c)} for c in cards], "No graphics card found"),
                           table("Loaded AI models", ["Model", "Runs on"], [{"cells": [m["name"], placement(m)]} for m in models], "No model is loaded. Run the test to load one.")]}

    async def test(self) -> list[dict[str, Any]]:
        cards = await self.local()
        steps = [step("This device", bool(cards) or None, ", ".join(c[0] for c in cards) or "No graphics card")]
        ollama = self.core.module("ollama")
        if not ollama.cfg["url"]:
            return [*steps, step("AI model", None, "Set up Ollama to measure this")]
        answer, reply = await attempt("Run an AI model", ollama.ask("Reply with the word ready."))
        steps.append(answer)
        if reply:
            speed = (reply.get("eval_count") or 0) / max((reply.get("eval_duration") or 0) / 1e9, 1e-6)
            answer["detail"] = f"{speed:.0f} words or parts of words per second" if reply.get("eval_duration") else ""
            for model in await ollama.loaded():
                on_card = (model.get("size_vram") or 0) >= 0.99 * (model.get("size") or 1)
                steps.append(step(model["name"], True if on_card else (False if self.cfg["expect"] else None), placement(model)))
        return steps


PROTOCOL = "2025-06-18"
SPOKEN = ("2025-06-18", "2025-03-26", "2024-11-05")


class Mcp(Module):
    id, tab, name = "mcp", "ai", "MCP"
    about = "Lets AI assistants read HomeLink's status, and lets you use tools from other MCP servers. Anything that changes something waits for your approval."
    rollback = "Turn this off, or remove a key. AI assistants lose access right away."
    check_every = 300
    fields = (
        Field("server", "Let AI assistants connect to HomeLink", "bool", False, help="They need a key, which you make below"),
        Field("per_minute", "Requests per minute, per key", "int", 60, min=5, max=600),
        Field("timeout", "Seconds to wait for other servers", "int", 30, min=5, max=300),
    )
    actions = (
        Action("add_key", "Make a key", (Field("name", "Name", help="Such as Claude on my laptop"),
               Field("scope", "May do", "select", "read", options=(("read", "Read status only"), ("ask", "Read, and ask me to approve changes"))))),
        Action("remove_key", "Remove", (Field("id", "Key"),), confirm=True, danger=True, row=True),
        Action("approve", "Approve", (Field("id", "Request"),), row=True),
        Action("deny", "Deny", (Field("id", "Request"),), row=True),
        Action("add_server", "Add MCP server", (Field("name", "Name"), Field("url", "Address", help="Such as http://192.168.1.50:3000/mcp"), Field("token", "Token", help="If it needs one"))),
        Action("remove_server", "Remove", (Field("name", "Server"),), confirm=True, danger=True, row=True),
        Action("list_tools", "Show tools", (Field("name", "Server"),), row=True),
        Action("call_tool", "Use a tool", (Field("server", "Server"), Field("tool", "Tool"), Field("arguments", "Input as JSON", default="{}")), confirm=True),
    )

    TOOLS: dict[str, tuple[str, str, dict[str, Any]]] = {
        # name: (scope, description, input schema)
        "homelink_status": ("read", "The state of every HomeLink module.", {}),
        "homelink_backups": ("read", "The backups Home Assistant has, and whether they passed HomeLink's check.", {}),
        "homelink_ollama_models": ("read", "The AI models on the Ollama server.", {}),
        "homelink_test_module": ("read", "Run the connection test of one module.", {"module": {"type": "string", "description": "Module id from homelink_status"}}),
        "homelink_backup_now": ("ask", "Make a backup. The owner has to approve it first.", {}),
        "homelink_restart_tunnel": ("ask", "Restart the Cloudflare tunnel. The owner has to approve it first.", {}),
    }

    def __init__(self, core: Any) -> None:
        super().__init__(core)
        self.state.setdefault("keys", {})
        self.state.setdefault("servers", {})
        self.asks: dict[str, dict[str, Any]] = {}
        self._testing = asyncio.Lock()
        self.limits = RateLimit()
        self._noted: dict[str, float] = {}

    @property
    def serving(self) -> bool:
        return self.running and self.cfg["server"]

    async def on_start(self) -> None:
        await self.core.listener.sync()

    async def on_stop(self) -> None:
        self.asks.clear()
        await self.core.listener.sync()

    # server ------------------------------------------------------------------
    def _who(self, request: web.Request) -> tuple[str, dict[str, Any]] | None:
        given = request.headers.get("Authorization", "")
        digest = hashlib.sha256(given[7:].encode()).hexdigest() if given.startswith("Bearer ") else "x"
        found = None
        for ident, key in self.state["keys"].items():
            if hmac.compare_digest(key["hash"], digest):
                found = (ident, key)
        return found

    async def serve(self, request: web.Request) -> web.Response:
        if not self.serving:
            return web.json_response({"error": "not found"}, status=404)
        if request.headers.get("Origin"):  # browsers send this; AI assistants don't. Stops DNS rebinding.
            return web.json_response({"error": "not allowed from a web page"}, status=403)
        who = self._who(request)
        if not who:
            sender = self.core.listener.sender(request)
            if self.limits.allow(f"bad:{sender}", 5):
                self.core.audit.log(sender, "mcp.refused", "", "refused", reason="wrong key")
            return web.json_response({"error": "wrong key"}, status=401, headers={"WWW-Authenticate": "Bearer"})
        if not self.limits.allow(who[0], self.cfg["per_minute"]):
            return web.json_response({"error": "too many requests"}, status=429, headers={"Retry-After": "60"})
        try:
            message = await request.json()
        except (ValueError, RecursionError):
            return web.json_response({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Not valid JSON"}}, status=400)
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
            return web.json_response({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Not a valid request"}}, status=400)
        if "id" not in message:
            return web.Response(status=202)
        reply: dict[str, Any] = {"jsonrpc": "2.0", "id": message["id"]}
        params = message.get("params")
        params = params if isinstance(params, dict) else {}
        try:
            reply["result"] = await self._method(message["method"], params, *who)
        except KeyError:
            reply["error"] = {"code": -32601, "message": "Unknown method"}
        except HLError as err:
            reply["error"] = {"code": -32602, "message": self.safe(err)}
        if who[0] in self.state["keys"] and time.monotonic() - self._noted.get(who[0], -1e9) > 600:
            self._noted[who[0]] = time.monotonic()
            self.state["keys"][who[0]]["last"] = iso()
            self.save_state()
        return web.json_response(reply)

    async def _method(self, method: str, params: dict[str, Any], ident: str, key: dict[str, Any]) -> Any:
        if method == "initialize":
            wanted = params.get("protocolVersion")
            return {"protocolVersion": wanted if wanted in SPOKEN else PROTOCOL, "capabilities": {"tools": {}},
                    "serverInfo": {"name": "HomeLink", "version": VERSION}, "instructions": "Read the state of a Home Assistant home. Changes need the owner's approval in HomeLink."}
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": [{"name": n, "description": d, "inputSchema": {"type": "object", "properties": p, "required": list(p), "additionalProperties": False},
                               "annotations": {"readOnlyHint": s == "read", "destructiveHint": False}}
                              for n, (s, d, p) in self.TOOLS.items() if s == "read" or key["scope"] == "ask"]}
        if method != "tools/call":
            raise KeyError(method)
        name, args = str(params.get("name", "")), params.get("arguments") or {}
        tool = self.TOOLS.get(name)
        if not tool or not isinstance(args, dict) or set(args) != set(tool[2]):
            raise HLError("Unknown tool or wrong input")
        if tool[0] == "ask" and key["scope"] != "ask":
            self.core.audit.log(f"AI: {key['name']}", "mcp.refused", name, "refused", reason="read only key")
            raise HLError("This key may only read")
        try:
            text = await self._tool(name, args, ident, key)
            failed = False
        except HLError as err:
            text, failed = self.safe(err), True
        self.core.audit.log(f"AI: {key['name']}", "mcp.call", name, "failed" if failed else "ok")
        return {"content": [{"type": "text", "text": text}], "isError": failed}

    async def _tool(self, name: str, args: dict[str, Any], ident: str, key: dict[str, Any]) -> str:
        if name == "homelink_status":
            return json.dumps([{"module": m.id, "name": m.name, "state": m.health.state, "message": m.health.message} for m in self.core.modules.values()])
        if name == "homelink_backups":
            backups = self.core.module("backups")
            return json.dumps([{"name": b.get("name"), "date": b.get("date"), "passed_check": bool(backups.state.get("checks", {}).get(b["slug"], {}).get("ok"))}
                               for b in (await backups.listing())[:30]])
        if name == "homelink_ollama_models":
            return json.dumps([m["name"] for m in await self.core.module("ollama").models()])
        if name == "homelink_test_module":
            module = self.core.modules.get(str(args["module"]))
            if not module or not module.running or module is self:
                raise HLError("That module doesn't exist or is turned off")
            if self._testing.locked():
                raise HLError("Another test is still running")
            async with self._testing:
                return json.dumps(redact(await self.core.run_test(module), self.core.store.known_secrets()))
        for old in [k for k, a in self.asks.items() if time.time() - a["made"] > 3600]:
            del self.asks[old]
        if len(self.asks) >= 20:
            raise HLError("Too many requests are waiting for approval")
        request = secrets.token_hex(6)
        self.asks[request] = {"tool": name, "by": key["name"], "key": ident, "made": time.time()}
        self.core.notify("mcp", "An AI assistant asks for approval", f"{key['name']} wants to use {name}. Approve or deny it in HomeLink under AI.")
        return "The owner has been asked to approve this in HomeLink. It has not happened yet."

    # client --------------------------------------------------------------------
    async def _rpc(self, name: str, method: str, params: dict[str, Any] | None = None) -> Any:
        """Open a session with another MCP server, make one call, and close the session."""
        server = self.state["servers"].get(name)
        if not server:
            raise HLError("That server doesn't exist")
        headers = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": PROTOCOL}
        if token := self.secret(f"server_{name}"):
            headers["Authorization"] = f"Bearer {token}"

        async def send(body: dict[str, Any]) -> Any:
            reply = await self.core.http.request("POST", server["url"], policy=LOCAL, json_body={"jsonrpc": "2.0", **body}, headers=headers, timeout=self.cfg["timeout"])
            if reply.status in (401, 403):
                raise HLError(f"{name} refused the token")
            if not reply.ok:
                raise HLError(f"{name} answered with error {reply.status}")
            for key, value in reply.headers.items():
                if key.lower() == "mcp-session-id":
                    headers["Mcp-Session-Id"] = value
            if "id" not in body:
                return None
            texts = [reply.text()]
            if "event-stream" in reply.headers.get("Content-Type", ""):
                texts = ["\n".join(part[5:].strip() for part in block.splitlines() if part.startswith("data:")) for block in re.split(r"\r?\n\r?\n", reply.text())]
            for text in texts:
                try:
                    message = json.loads(text)
                except ValueError:
                    continue
                if isinstance(message, dict) and message.get("id") == body["id"]:
                    if "error" in message:
                        raise HLError(f"{name} said: {self.safe(message['error'].get('message', 'error'))[:300]}")
                    return message.get("result")
            raise HLError(f"{name} sent an answer HomeLink can't read")

        hello = await send({"id": 1, "method": "initialize", "params": {"protocolVersion": PROTOCOL, "capabilities": {}, "clientInfo": {"name": "HomeLink", "version": VERSION}}})
        headers["MCP-Protocol-Version"] = str((hello or {}).get("protocolVersion", PROTOCOL))[:20]
        await send({"method": "notifications/initialized"})
        try:
            return hello if method == "initialize" else await send({"id": 2, "method": method, "params": params or {}})
        finally:
            if "Mcp-Session-Id" in headers:
                try:
                    await self.core.http.request("DELETE", server["url"], policy=LOCAL, headers=headers, timeout=5)
                except HLError:
                    pass

    async def tools(self, name: str) -> list[dict[str, Any]]:
        found = (await self._rpc(name, "tools/list") or {}).get("tools") or []
        return [t for t in found if isinstance(t, dict) and isinstance(t.get("name"), str)][:200]

    # dashboard -------------------------------------------------------------------
    async def check(self) -> tuple[str, str]:
        if self.cfg["server"] and self.core.listener.error:
            return ERROR, self.core.listener.error
        if self.asks:
            return WARNING, f"{len(self.asks)} request{'s' if len(self.asks) != 1 else ''} waiting for your approval"
        keys, servers = len(self.state["keys"]), len(self.state["servers"])
        return OK, f"{keys} key{'s' if keys != 1 else ''}, {servers} other server{'s' if servers != 1 else ''}"

    async def details(self) -> dict[str, Any]:
        ago = lambda t: f"{int((time.time() - t) / 60)} minutes ago"  # noqa: E731
        return {"facts": [fact("Address for AI assistants", f"http://<your Home Assistant address>:{self.core.listener.shown_port}/mcp" if self.cfg["server"] else "Off")],
                "tables": [
                    table("Waiting for you", ["Request", "From", "Asked"], [{"cells": [a["tool"], a["by"], ago(a["made"])], "actions": [
                        {"id": "approve", "label": "Approve", "params": {"id": i}}, {"id": "deny", "label": "Deny", "params": {"id": i}}]} for i, a in self.asks.items()], "Nothing is waiting"),
                    table("Keys", ["Name", "May do", "Last used"], [{"cells": [k["name"], "Read" if k["scope"] == "read" else "Read and ask", when(k.get("last"), "Never")],
                          "actions": [{"id": "remove_key", "label": "Remove", "params": {"id": i}}]} for i, k in sorted(self.state["keys"].items(), key=lambda x: x[1]["name"].lower())], "No keys yet"),
                    table("Other MCP servers", ["Name", "Address"], [{"cells": [n, s["url"]], "actions": [
                        {"id": "list_tools", "label": "Show tools", "params": {"name": n}}, {"id": "remove_server", "label": "Remove", "params": {"name": n}}]} for n, s in sorted(self.state["servers"].items())], "None added")],
                "notes": ["What other MCP servers answer is shown as plain text. HomeLink never follows instructions in it.",
                          "To let an AI control your lights and other devices, use Home Assistant's own MCP Server integration."]}

    async def test(self) -> list[dict[str, Any]]:
        steps = [step("Listening", self.core.listener.running, self.core.listener.error or f"Port {self.core.listener.port}")] if self.cfg["server"] else []
        for name in self.state["servers"]:
            steps.append((await attempt(name, self.tools(name), lambda t: f"{len(t)} tools"))[0])
        return steps or [step("Nothing to test", None, "Turn on the server or add another MCP server")]

    async def preview(self, action: str, params: dict[str, Any], user: str) -> str:
        if action == "remove_key":
            if params["id"] not in self.state["keys"]:
                raise HLError("That key doesn't exist")
            return f"Remove the key “{self.state['keys'][params['id']]['name']}”. The assistant that uses it can't connect any more."
        if action == "remove_server":
            return f"Remove {params['name']} from HomeLink. The server itself isn't changed."
        self._args(params)
        tool = next((t for t in await self.tools(params["server"]) if t["name"] == params["tool"]), None)
        if not tool:
            raise HLError("That server has no such tool")
        return f"Use the tool {params['tool']} on {params['server']} with this input:\n{params['arguments']}\n\nThe server describes it as: {str(tool.get('description', ''))[:300]}"

    @staticmethod
    def _args(params: dict[str, Any]) -> dict[str, Any]:
        try:
            args = json.loads(params.get("arguments") or "{}")
        except ValueError as err:
            raise HLError("The input isn't valid JSON") from err
        if not isinstance(args, dict):
            raise HLError("The input must be a JSON object, such as {}")
        return args

    async def act(self, action: str, params: dict[str, Any], user: str) -> dict[str, Any] | str:
        if action == "add_key":
            name = str(params.get("name", "")).strip()[:60]
            if not name:
                raise HLError("Give the key a name")
            secret = "hlk_" + secrets.token_urlsafe(32)
            self.state["keys"][secrets.token_hex(6)] = {"name": name, "scope": params["scope"], "hash": hashlib.sha256(secret.encode()).hexdigest(), "made": iso()}
            self.save_state()
            return {"message": f"The key for “{name}” is shown only once.", "secret": secret}
        if action == "remove_key":
            self.state["keys"].pop(params["id"], None)
            self.save_state()
            return "The key is removed"
        if action in ("approve", "deny"):
            ask = self.asks.pop(params["id"], None)
            if not ask:
                raise HLError("That request is gone or too old")
            if action == "deny":
                return "Denied"
            if ask["key"] not in self.state["keys"]:
                raise HLError("The key that asked for this has been removed")
            target, what = {"homelink_backup_now": ("backups", "run"), "homelink_restart_tunnel": ("tunnel", "restart")}[ask["tool"]]
            module = self.core.module(target)
            if not module.running:
                raise HLError(f"{module.name} is turned off")
            result = await module.act(what, {}, user)
            return result if isinstance(result, str) else "Done"
        if action == "add_server":
            name = str(params.get("name", "")).strip()
            if not re.fullmatch(r"[A-Za-z0-9 _-]{1,40}", name) or name in self.state["servers"]:
                raise HLError("Give the server a name that isn't used yet, with only letters, numbers and spaces")
            self.state["servers"][name] = {"url": self.core.http.check_url(str(params.get("url", "")).strip(), LOCAL)}
            self.core.store.set_secret(self.id, f"server_{name}", str(params.get("token", "")).strip())
            try:
                count = len(await self.tools(name))
            except HLError:
                del self.state["servers"][name]
                self.core.store.set_secret(self.id, f"server_{name}", "")
                raise
            self.save_state()
            return f"{name} is added, with {count} tools"
        if action == "remove_server":
            self.state["servers"].pop(params["name"], None)
            self.core.store.set_secret(self.id, f"server_{params['name']}", "")
            self.save_state()
            return "The server is removed"
        if action == "list_tools":
            found = await self.tools(params["name"])
            return {"message": f"{len(found)} tools", "table": table(f"Tools of {params['name']}", ["Name", "What it says it does"], [
                {"cells": [t["name"], str(t.get("description", ""))[:300]]} for t in found])}
        result = await self._rpc(params["server"], "tools/call", {"name": params["tool"], "arguments": self._args(params)}) or {}
        text = "\n".join(str(c.get("text", f"[{c.get('type')}]")) for c in result.get("content", []) if isinstance(c, dict))[:8000]
        self.core.audit.log(user, "mcp.use_tool", f"{params['server']}/{params['tool']}", "failed" if result.get("isError") else "ok")
        return {"message": "The tool reported an error" if result.get("isError") else "The tool answered", "text": self.safe(text)}
