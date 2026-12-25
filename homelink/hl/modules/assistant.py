"""A small assistant: answers from your own Ollama server or from the small AI inside HomeLink, and simple tasks through Home Assistant."""
from __future__ import annotations

import asyncio
import datetime as dt
import hmac
import json
import os
import re
import secrets
import time
from contextlib import aclosing, suppress
from typing import Any, AsyncGenerator
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiohttp
from aiohttp import web

from ..engine import MODELS, Engine, Model, fast_processor
from ..net import LOCAL, plain_errors
from ..util import HLError, human_size
from .base import ERROR, OK, SETUP, STARTING, WARNING, Action, Field, Module, attempt, fact, step

NAME = "homelink:latest"
SAY = "Answer in one or two short, plain sentences, because the answer is read aloud. If you don't know, say so."
# What the assistant may change. Locks, doors, covers, alarms, scripts, automations and buttons are left out on purpose.
CHANGE = {"HassTurnOn", "HassTurnOff", "HassLightSet", "HassClimateSetTemperature", "HassFanSetSpeed", "HassSetVolume", "HassSetVolumeRelative",
          "HassMediaPause", "HassMediaUnpause", "HassMediaNext", "HassMediaPrevious", "HassMediaPlayerMute", "HassMediaPlayerUnmute"}
LOOK = {"HassGetState", "HassClimateGetTemperature", "HassGetWeather", "HassGetCurrentTime", "HassGetCurrentDate"}
DOMAINS = {"light", "switch", "fan", "media_player", "climate", "scene", "humidifier"}
RISKY = re.compile(r"\b(un)?lock(s|ed)?\b|\bdoors?\b|\bgates?\b|\bgarages?\b|\balarms?\b|\bpanic\b|\bsirens?\b|\b(dis)?arm(ed)?\b|\bopeners?\b|\bstoves?\b|\bovens?\b|\bheaters?\b|\bemergency\b", re.I)
MOST = 12
WHO = {"builtin": "the small AI", "server": "your server", "ha": "Home Assistant"}
DECIDE = {"type": "object", "properties": {"kind": {"type": "string", "enum": ["command", "answer"]}, "text": {"type": "string", "maxLength": 400}},
          "required": ["kind", "text"], "additionalProperties": False}


class Assistant(Module):
    id, tab, name = "assistant", "ai", "Assistant"
    about = "Short answers and simple tasks, from a small AI inside HomeLink, from your own Ollama server, or from both."
    rollback = ("In Settings → Voice assistants, choose your earlier conversation agent. Then turn this off. "
                "“Remove small AI” frees the disk space first, and you can delete the HomeLink entry under Settings → Devices & services → Ollama.")
    check_every = 60
    fields = (
        Field("source", "Who answers", "select", "builtin", help="Your server's address comes from the Ollama card.",
              options=(("builtin", "Small AI inside HomeLink"), ("both", "My Ollama server, small AI as backup"), ("server", "Only my Ollama server"))),
        Field("size", "Small AI", "select", "small", help="Runs on this device's processor. Larger means better answers, but slower.",
              options=(("tiny", "Tiny (0.6 GB, uses 1.3 GB memory)"), ("small", "Small (1.1 GB, uses 2 GB memory)"), ("better", "Better (2.5 GB, uses 4 GB memory)"))),
        Field("server_model", "Model on your server", "str", help="Such as llama3.1:latest. Leave empty for the one on the Ollama card."),
        Field("tasks", "Let it do simple tasks", "bool", True,
              help="Lights, switches, fans, media, thermostats and scenes that Assist may already use. Never locks, doors, alarms or scripts."),
        Field("ready", "Keep the small AI ready", "bool", True, help="Answers start faster. Turn it off to free the memory ten minutes after the last question."),
        Field("style", "How it should answer", "str", SAY),
    )
    actions = (
        Action("ask", "Ask", (Field("text", "Question or task", default="What can you do?"),)),
        Action("download", "Download small AI", confirm=True, needs_enabled=False),
        Action("connect", "Add to Home Assistant", confirm=True),
        Action("remove", "Remove small AI", confirm=True, danger=True),
    )

    def __init__(self, core: Any) -> None:
        super().__init__(core)
        self.engine = Engine(core.store.root / "ai", self.log, self.safe)
        self.port = int(os.environ.get("HL_AI_PORT", "11435"))
        self.runner: web.AppRunner | None = None
        self.loading: dict[str, Any] = {}
        self.last: dict[str, Any] = {}
        self.server_down = -1e9
        self.server_error = ""   # why the last question to your server failed
        self.trouble = ""        # why the small AI doesn't start
        self._turn = asyncio.Lock()
        self._waiting = 0
        self._names: tuple[float, list[str], list[str]] = (-1e9, [], [])

    # settings ------------------------------------------------------------------
    @property
    def model(self) -> Model:
        return MODELS[self.cfg["size"]]

    @property
    def local(self) -> bool:
        return self.cfg["source"] != "server"

    @property
    def remote(self) -> bool:
        return self.cfg["source"] != "builtin"

    @property
    def ollama(self) -> Any:
        return self.core.module("ollama")

    def missing(self) -> str:
        if self.remote and not self.ollama.cfg["url"]:
            return "Add the address of your Ollama server on the Ollama card and save it"
        return ""

    def validate(self, cfg: dict[str, Any]) -> dict[str, Any]:
        if cfg["server_model"]:
            self.ollama._model(cfg["server_model"])
        cfg["style"] = cfg["style"][:1000] or SAY
        return cfg

    async def on_start(self) -> None:
        if not self.secret("serve_key"):
            self.core.store.set_secret(self.id, "serve_key", secrets.token_urlsafe(32))
        app = web.Application(client_max_size=4_000_000, middlewares=[self._guard])
        app.router.add_get("/", self._hello)
        app.router.add_get("/api/version", self._version)
        app.router.add_get("/api/tags", self._tags)
        app.router.add_get("/api/ps", self._tags)
        app.router.add_post("/api/show", self._show)
        app.router.add_post("/api/chat", self._chat)
        self.runner = web.AppRunner(app, access_log=None, handle_signals=False, shutdown_timeout=2)
        await self.runner.setup()
        try:
            await web.TCPSite(self.runner, os.environ.get("HL_LISTENER_HOST", "0.0.0.0"), self.port).start()
        except OSError as err:
            raise HLError(f"Port {self.port} is already in use") from err
        self.server_down, self.server_error, self.trouble = -1e9, "", ""
        self.spawn(self._care(), "care")

    async def on_stop(self) -> None:
        self.loading = {}
        if self.runner:
            await self.runner.cleanup()
            self.runner = None
        await self.engine.stop()

    async def _care(self) -> None:
        """Start the small AI when it should be ready, and stop it when nobody uses it."""
        delay = 5.0
        while True:
            if self.local and self.cfg["ready"] and self.engine.have(self.model) and not self.engine.running:
                try:
                    await self.engine.start(self.model)
                    delay, self.trouble = 5.0, ""
                    await self.refresh()
                except HLError as err:
                    self.trouble = self.safe(err)
                    self.log.warning("%s", self.trouble)
                    delay = min(delay * 2, 900)
            elif not self.cfg["ready"] and self.engine.running and time.monotonic() - self.engine.used > 600 and not self._turn.locked():
                await self.engine.stop()
            await asyncio.sleep(delay * self.core.poll)

    # the two brains --------------------------------------------------------------
    async def _server_model(self) -> str:
        if name := self.cfg["server_model"] or self.ollama.cfg["model"]:
            return name
        found = [m["name"] for m in await self.ollama.models() if "embed" not in m["name"]]
        if not found:
            raise HLError("Your Ollama server has no models yet")
        return found[0]

    async def _ask_server(self, body: dict[str, Any], patience: float) -> AsyncGenerator[dict[str, Any], None]:
        """Pass a question on to your server and give back its lines. The first one has to come in time."""
        key = self.ollama.secret("api_key")
        body = {**body, "model": await asyncio.wait_for(self._server_model(), 8), "stream": True}
        with plain_errors("Your Ollama server"):
            resp = await asyncio.wait_for(self.core.http.stream("POST", self.ollama.cfg["url"] + "/api/chat", policy=LOCAL, idle=self.ollama.cfg["timeout"], json=body,
                                                                headers={"Authorization": f"Bearer {key}"} if key else {}), patience)
            try:
                if resp.status != 200:
                    text = (await resp.content.read(2000)).decode("utf-8", "replace")
                    with suppress(ValueError, KeyError, TypeError):
                        text = str(json.loads(text)["error"])
                    raise HLError(f"Your Ollama server said: {self.safe(text)[:200] or f'error {resp.status}'}")
                first = True
                while raw := await asyncio.wait_for(resp.content.readline(), patience if first else self.ollama.cfg["timeout"]):
                    line = json.loads(raw)
                    if not isinstance(line, dict):
                        raise HLError("Your Ollama server sent an answer HomeLink can't read")
                    if line.get("error"):
                        raise HLError(f"Your Ollama server said: {self.safe(line['error'])[:200]}")
                    first = False
                    yield line
                    if line.get("done"):
                        return
            finally:
                resp.close()
        raise HLError("Your Ollama server stopped halfway")

    def _server_failed(self, message: str) -> None:
        self.server_down, self.server_error = time.monotonic(), message
        self.log.warning("%s", self.safe(message))
        self.spawn(self.refresh(), "status")  # show it now, not at the next check

    async def _ask_local(self, messages: list[dict[str, Any]], schema: dict[str, Any] | None, limit: int) -> AsyncGenerator[dict[str, Any], None]:
        await self.engine.start(self.model)
        async with aclosing(self.engine.chat(self._short(messages), limit, schema)) as pieces:
            async for piece in pieces:
                yield {"message": {"role": "assistant", "content": piece}, "done": False}
        yield {"message": {"role": "assistant", "content": ""}, "done": True, "done_reason": "stop"}

    @staticmethod
    def _short(messages: list[dict[str, Any]]) -> list[dict[str, str]]:
        """What fits into a small AI: the instructions, and the end of the conversation."""
        plain = [{"role": m["role"], "content": str(m.get("content") or "")} for m in messages if m.get("role") in ("system", "user", "assistant") and m.get("content")]
        first = [{"role": "system", "content": m["content"][:7000]} for m in plain if m["role"] == "system"][:1]
        rest = [{"role": m["role"], "content": m["content"][-1500:]} for m in plain if m["role"] != "system"][-5:]
        while rest and rest[0]["role"] != "user":
            rest.pop(0)
        return first + rest

    async def brain(self, messages: list[dict[str, Any]], *, schema: dict[str, Any] | None = None, extra: dict[str, Any] | None = None,
                    limit: int = 220, backup_messages: list[dict[str, Any]] | None = None) -> AsyncGenerator[dict[str, Any], None]:
        """Lines in Ollama's format, from your server or the small AI. The backup only takes over before the first line."""
        backup = self.local and self.engine.have(self.model)
        errors = []
        if self.remote and not (backup and time.monotonic() - self.server_down < 60):
            body = {**(extra or {}), "messages": messages, **({"format": schema} if schema else {})}
            started = False
            try:
                async with aclosing(self._ask_server(body, 20 if backup else self.ollama.cfg["timeout"])) as lines:
                    async for line in lines:
                        if not started:
                            started, self.last["who"], self.server_error = True, "server", ""
                        yield line
                return
            except (HLError, TimeoutError) as err:
                message = str(err) if isinstance(err, HLError) else "Your Ollama server didn't answer in time"
                self._server_failed(message)
                if started:
                    raise HLError(message) from err
                errors.append(message)
        if self.local:
            try:
                async with aclosing(self._ask_local(backup_messages or messages, schema, limit)) as lines:
                    async for line in lines:
                        self.last["who"] = "builtin"
                        yield line
                return
            except HLError as err:
                errors.append(str(err))
        raise HLError(". ".join(e.rstrip(".") for e in errors) or "Nobody can answer right now")

    async def _whole(self, lines: AsyncGenerator[dict[str, Any], None]) -> str:
        async with aclosing(lines):
            text = "".join([str((line.get("message") or {}).get("content") or "") async for line in lines])
        return re.sub(r"<think>.*?(</think>|$)", "", text, flags=re.S).strip()

    # tasks -----------------------------------------------------------------------
    async def names(self) -> tuple[list[str], list[str]]:
        """Rooms, and the names of the things Assist may use and this assistant may change."""
        moment, rooms, things = self._names
        if time.monotonic() - moment < 300:
            return rooms, things
        areas, exposed = await self.core.ha.ws({"type": "config/area_registry/list"}, {"type": "homeassistant/expose_entity/list"})
        allowed = {} if isinstance(exposed, HLError) or not exposed else exposed.get("exposed_entities") or {}
        states = await self.core.ha.rest("GET", "/states")
        rooms = [] if isinstance(areas, HLError) or not areas else [str(a["name"]) for a in areas][:40]
        things = sorted({str((s.get("attributes") or {}).get("friendly_name") or "")[:60] for s in states
                         if (allowed.get(s["entity_id"]) or {}).get("conversation") and s["entity_id"].split(".")[0] in DOMAINS | {"sensor", "binary_sensor"}} - {""})
        things = [t for t in things if not RISKY.search(t)]
        self._names = (time.monotonic(), rooms, things)
        return rooms, things

    @staticmethod
    def _likely(text: str, things: list[str]) -> list[str]:
        """The names that share words with the question. A small AI can't cope with a list of hundreds."""
        words = {w.rstrip("s") for w in re.findall(r"[a-z0-9]{3,}", text.lower())} - {"the", "turn", "off", "please", "can", "you", "and"}
        scored = [(len(words & {w.rstrip("s") for w in re.findall(r"[a-z0-9]{3,}", t.lower())}), t) for t in things]
        return [t for score, t in sorted(scored, key=lambda x: (-x[0], x[1])) if score][:20]

    async def look(self, sentence: str) -> tuple[bool, str]:
        """What Home Assistant would do with this sentence, without doing it. Returns whether that is allowed, and why not."""
        found = ((await self.core.ha.ws1({"type": "conversation/agent/homeassistant/debug", "sentences": [sentence]})) or {}).get("results") or [None]
        plan = found[0]
        if not plan or not plan.get("match"):
            return False, "" if plan is None or not plan.get("intent") else "Home Assistant doesn't know that device or room."
        intent, targets = (plan.get("intent") or {}).get("name", ""), [t for t, i in (plan.get("targets") or {}).items() if i.get("matched")]
        if plan.get("source") != "builtin":
            return False, "That is a sentence of your own. Say it to Home Assistant directly."
        if intent in LOOK:
            return True, ""
        if intent not in CHANGE:
            return False, "I can't do that one."
        if RISKY.search(sentence) or any(t.split(".")[0] not in DOMAINS or RISKY.search(t.replace("_", " ")) for t in targets):
            return False, "For safety I don't touch locks, doors, heaters or the alarm. Do that yourself in Home Assistant."
        if not targets:
            return False, "I need the name of the device or room for that."
        if len(targets) > MOST:
            return False, f"That would change {len(targets)} things at once. Name one room or device."
        return True, ""

    async def do(self, sentence: str, who: str) -> str:
        reply = await self.core.ha.rest("POST", "/conversation/process", {"text": sentence, "agent_id": "conversation.home_assistant"})
        response = reply.get("response") or {}
        said = str((((response.get("speech") or {}).get("plain")) or {}).get("speech") or "").strip()
        failed = response.get("response_type") == "error"
        self.core.audit.log(who, "assistant.task", sentence[:120], "failed" if failed else "ok")
        return said or ("That didn't work" if failed else "Done")

    async def _now(self) -> str:
        try:
            zone = ZoneInfo((await self.core.ha.rest("GET", "/config", timeout=5))["time_zone"])
        except (HLError, KeyError, TypeError, ValueError, ZoneInfoNotFoundError):
            return ""
        return f" It is {dt.datetime.now(zone):%A %d %B %Y, %H:%M}."

    async def reply(self, messages: list[dict[str, Any]], who: str) -> str:
        """One answer. Home Assistant's own commands come first, because they are instant and never guess."""
        text = next((str(m.get("content") or "").strip() for m in reversed(messages) if m.get("role") == "user"), "")[:1000]
        if not text:
            raise HLError("Enter a question")
        began, self.last = time.monotonic(), {}
        try:
            async with self._my_turn():
                answer = await self._reply(text, messages, who)
        finally:
            self.last["seconds"] = time.monotonic() - began
        return answer

    async def _reply(self, text: str, messages: list[dict[str, Any]], who: str) -> str:
        style = f"You are a voice assistant in a home. {self.cfg['style']}{await self._now()}"
        talk = [m for m in messages if m.get("role") in ("user", "assistant")]
        if not self.cfg["tasks"]:
            return await self._whole(self.brain([{"role": "system", "content": style}, *talk])) or "I have no answer to that"
        try:
            allowed, why = await self.look(text)
            if allowed:
                self.last["who"] = "ha"
                return await self.do(text, who)
            if why.startswith("For safety"):
                self.last["who"] = "ha"
                return why
            rooms, things = await self.names()
        except HLError as err:
            self.log.info("Tasks don't work right now: %s", self.safe(err))
            return await self._whole(self.brain([{"role": "system", "content": style}, *talk])) or "I have no answer to that"
        near = self._likely(text, things)
        system = (f"{style}\nReply with JSON. If the user wants to change or check something in this home, use kind \"command\" and write one short command as text, "
                  "in exactly one of these forms: turn on NAME; turn off NAME; turn on the lights in the ROOM; turn off the lights in the ROOM; set NAME brightness to NUMBER percent; "
                  "set NAME to COLOR; set the temperature to NUMBER degrees in the ROOM; pause NAME; what is the state of NAME; what is the temperature in the ROOM. "
                  "Use only names from the lists. For everything else use kind \"answer\" and put your answer in text.\n"
                  f"Rooms: {', '.join(rooms) or 'unknown'}.\nDevices: {', '.join(near) or 'none that fit'}.\n"
                  'Example: "it is too dark in the kitchen" gives {"kind": "command", "text": "turn on the lights in the kitchen"}. '
                  '"how many days are in a year" gives {"kind": "answer", "text": "A year has 365 days, and a leap year 366."}')
        raw = await self._whole(self.brain([{"role": "system", "content": system}, *talk], schema=DECIDE))
        try:
            plan = json.loads(raw)
            kind, said = str(plan["kind"]), str(plan["text"]).strip()
        except (ValueError, KeyError, TypeError):
            return raw[:400] if raw and not raw.startswith("{") else "I didn't get that. Please say it another way."
        if kind != "command" or not said:
            return said or "I have no answer to that"
        said = said.rstrip(".!")[:200]
        allowed, why = await self.look(said)
        if not allowed:
            return why or "I'm not sure what to do. Name the device or room, and what should happen."
        return await self.do(said, who)

    def _my_turn(self) -> Any:
        """One question at a time. Two more may wait."""
        owner = self

        class Turn:
            async def __aenter__(self) -> None:
                if owner._waiting >= 3:
                    raise HLError("I'm still busy with other questions. Try again in a moment.")
                owner._waiting += 1
                try:
                    await asyncio.wait_for(owner._turn.acquire(), 60)
                except BaseException as err:
                    owner._waiting -= 1
                    if isinstance(err, TimeoutError):
                        raise HLError("I'm still busy with another question") from err
                    raise

            async def __aexit__(self, *_: Any) -> None:
                owner._turn.release()
                owner._waiting -= 1
        return Turn()

    # for Home Assistant: it looks like an Ollama server ---------------------------------
    @web.middleware
    async def _guard(self, request: web.Request, handler: Any) -> web.StreamResponse:
        given, key = request.headers.get("Authorization", "")[7:], self.secret("serve_key")
        if not key or not hmac.compare_digest(given.encode(), key.encode()):
            return web.json_response({"error": "unauthorized"}, status=401)
        try:
            return await handler(request)
        except HLError as err:
            return web.json_response({"error": self.safe(err)}, status=503)

    async def _hello(self, _request: web.Request) -> web.Response:
        return web.Response(text="Ollama is running")

    async def _version(self, _request: web.Request) -> web.Response:
        return web.json_response({"version": "0.40.0"})

    async def _tags(self, _request: web.Request) -> web.Response:
        details = {"format": "gguf", "family": "homelink", "families": ["homelink"], "parameter_size": "", "quantization_level": ""}
        return web.json_response({"models": [{"name": NAME, "model": NAME, "modified_at": "2026-12-25T00:00:00Z", "size": 0, "digest": "0" * 64, "details": details}]})

    async def _show(self, _request: web.Request) -> web.Response:
        return web.json_response({"details": {"family": "homelink"}, "capabilities": ["completion", "tools"], "model_info": {}})

    async def _chat(self, request: web.Request) -> web.StreamResponse:
        try:
            body = json.loads(await request.read())
            messages = body["messages"]
            assert isinstance(messages, list) and messages and all(isinstance(m, dict) for m in messages)
        except (ValueError, KeyError, TypeError, AssertionError, RecursionError):
            return web.json_response({"error": "invalid request"}, status=400)
        stream = body.get("stream", True) is not False
        server = self.remote and not (self.engine.have(self.model) and self.local and time.monotonic() - self.server_down < 60)
        schema = body.get("format") if isinstance(body.get("format"), dict) else None
        if schema or (server and body.get("tools")):
            # Structured jobs, and jobs with Home Assistant's own tools, go to the AI as they are. The small AI does its part of the second kind below.
            extra = {k: body[k] for k in ("tools", "options", "keep_alive", "think") if k in body and body[k] is not None}
            try:
                return await self._pass(request, self._once(messages, schema, extra, wants_tools=bool(body.get("tools")) and not schema), stream)
            except _Fallback:
                pass
        text = await self.reply(messages, "Voice assistant")
        return await self._pass(request, self._lines(text), stream)

    async def _once(self, messages: list[dict[str, Any]], schema: dict[str, Any] | None, extra: dict[str, Any], wants_tools: bool) -> AsyncGenerator[dict[str, Any], None]:
        began, self.last = time.monotonic(), {}
        async with self._my_turn():
            try:
                if wants_tools:
                    backup, started = self.local and self.engine.have(self.model), False
                    try:
                        async with aclosing(self._ask_server({**extra, "messages": messages}, 25 if backup else self.ollama.cfg["timeout"])) as lines:
                            async for line in lines:
                                started, self.last["who"], self.server_error = True, "server", ""
                                yield line
                    except (HLError, TimeoutError) as err:
                        self._server_failed(str(err) or "Your Ollama server didn't answer in time")
                        if started or not backup:
                            raise HLError(self.server_error) from err
                        raise _Fallback from err
                else:
                    async with aclosing(self.brain(messages, schema=schema, extra=extra, limit=900)) as lines:
                        async for line in lines:
                            yield line
            finally:
                self.last["seconds"] = time.monotonic() - began

    @staticmethod
    async def _lines(text: str) -> AsyncGenerator[dict[str, Any], None]:
        yield {"message": {"role": "assistant", "content": text}, "done": False}
        yield {"message": {"role": "assistant", "content": ""}, "done": True, "done_reason": "stop"}

    async def _pass(self, request: web.Request, lines: AsyncGenerator[dict[str, Any], None], stream: bool) -> web.StreamResponse:
        stamp = lambda line: {**line, "model": NAME, "created_at": dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z")}  # noqa: E731
        async with aclosing(lines):
            if not stream:
                text, final, calls = "", {}, []
                async for line in lines:
                    message = line.get("message") or {}
                    text, final, calls = text + str(message.get("content") or ""), line, [*calls, *(message.get("tool_calls") or [])]
                return web.json_response(stamp({**final, "message": {"role": "assistant", "content": text, **({"tool_calls": calls} if calls else {})}, "done": True}))
            first = await anext(lines)  # a problem before this point still becomes a proper error
            reply = web.StreamResponse(headers={"Content-Type": "application/x-ndjson"})
            await reply.prepare(request)
            try:
                await reply.write(json.dumps(stamp(first)).encode() + b"\n")
                async for line in lines:
                    await reply.write(json.dumps(stamp(line)).encode() + b"\n")
            except HLError as err:
                await reply.write(json.dumps({"error": self.safe(err)}).encode() + b"\n")
            except (ConnectionError, aiohttp.ClientError):
                pass  # whoever asked has gone
            return reply

    # dashboard ----------------------------------------------------------------------
    async def check(self) -> tuple[str, str]:
        parts, good = [], 0
        if self.remote:
            try:
                await self.ollama.call("GET", "/api/version", timeout=8)
                model = await self._server_model()
                names = [m["name"] for m in await self.ollama.models()]
                if model not in names and f"{model}:latest" not in names:
                    raise HLError(f"it has no model named {model}")
                if self.server_error and time.monotonic() - self.server_down < 60:  # it's there, but the last question went wrong
                    parts.append(self.server_error)
                else:
                    self.server_down, self.server_error = -1e9, ""
                    good += 1
                    parts.append(f"Your server answers with {model}")
            except HLError as err:
                self.server_down = time.monotonic()
                parts.append(f"Your server doesn't work: {err}")
        if self.local:
            if self.loading:
                parts.append("The small AI is being downloaded")
            elif not self.engine.have(self.model):
                if not self.remote:
                    return SETUP, f"Press “Download small AI” once ({self.model.size / 1e9:.1f} GB)"
                parts.append("The small AI isn't downloaded yet")
            elif self.engine.running or not self.cfg["ready"]:
                good += 1
                parts.append(f"The small AI ({self.model.name}) is ready" if self.engine.running else "The small AI starts when you ask something")
            elif self.trouble:
                parts.append(self.trouble)
            else:
                return STARTING, ". ".join([*parts, "The small AI is starting"])
        text = ". ".join(p.rstrip(".") for p in parts)
        return OK if good == self.remote + self.local or self.loading else WARNING if good else ERROR, text

    async def details(self) -> dict[str, Any]:
        facts = [fact("Address for Home Assistant", f"http://{self.core.hostname}:{self.port}")]
        if self.local:
            facts.append(fact("Small AI", f"{self.model.name}, {'running' if self.engine.running else 'downloaded' if self.engine.have(self.model) else 'not downloaded'}"
                              + (f", about {max(1, self.engine.speed * 0.7):.0f} words a second" if self.engine.speed else "")))
        if self.last.get("seconds"):
            facts.append(fact("Last answer", f"From {WHO.get(self.last.get('who', ''), 'nobody')} in {self.last['seconds']:.1f} s"))
        notes = ["Small AIs make mistakes. Don't rely on this one for health, safety or money.",
                 "Tasks run through Home Assistant's own commands. HomeLink first checks what a command would change."]
        if self.remote and self.cfg["tasks"]:
            notes.append("When you talk to your own server through Home Assistant, Home Assistant decides what it may use: everything you exposed to Assist, locks included.")
        return {"progress": self.loading or None, "facts": facts, "notes": notes}

    async def test(self) -> list[dict[str, Any]]:
        steps = []
        if self.local:
            if self.engine.have(self.model):
                steps.append((await attempt("Small AI", self._try(), str))[0])
            else:
                steps.append(step("Small AI", False, "Not downloaded yet"))
            if (fast := fast_processor()) is not None:
                steps.append(step("Processor", fast, "Fast enough instructions (AVX2)" if fast else
                                  "It hides AVX2, so answers are slow. If Home Assistant runs in a virtual machine, set its processor type to “host”."))
        if self.remote:
            steps.append((await attempt("Your Ollama server", self.ollama.call("GET", "/api/version"), lambda v: f"Version {v.get('version')}"))[0])
        if self.cfg["tasks"]:
            async def tasks() -> str:
                rooms, things = await self.names()
                return f"{len(rooms)} rooms and {len(things)} devices it may use"
            steps.append((await attempt("Tasks", tasks(), str))[0])
        try:
            there = any(self._mine(e) for e in await self.core.ha.entries("ollama"))
            steps.append(step("Home Assistant", there or None, "Added" if there else "Not added yet"))
        except HLError as err:
            steps.append(step("Home Assistant", False, str(err)))
        return steps

    async def _try(self) -> str:
        began = time.monotonic()
        async with self._my_turn():
            text = await self._whole(self._ask_local([{"role": "user", "content": "Reply with the word ready."}], None, 20))
        if not text:
            raise HLError("It gave an empty answer")
        return f"“{text[:60]}” in {time.monotonic() - began:.1f} s"

    def _mine(self, entry: dict[str, Any]) -> bool:
        return str(entry.get("title", "")).rstrip("/") == f"http://{self.core.hostname}:{self.port}"

    async def preview(self, action: str, params: dict[str, Any], user: str) -> str:
        if action == "download":
            if not self.running:
                raise HLError("Turn on the assistant first")
            if not self.local:
                raise HLError("You chose “Only my Ollama server”. Choose the small AI in the settings first.")
            if self.engine.have(self.model):
                raise HLError(f"{self.model.name} is already downloaded")
            return f"Download {self.model.name} from Hugging Face ({self.model.size / 1e9:.1f} GB). It stays on this device and isn't part of your backups."
        if action == "remove":
            return "Delete the small AI from this device. You can download it again later."
        return ("Add this assistant to Home Assistant, as its own Ollama connection with a conversation agent named “HomeLink assistant”. "
                "Your voice assistants keep using what they use now, until you choose it there.")

    async def _load(self, model: Model) -> None:
        self.loading = {"label": f"Downloading {model.name}", "progress": 0, "stage": ""}

        def tell(have: int) -> None:
            self.loading = {"label": f"Downloading {model.name}", "progress": round(100 * have / model.size, 1), "stage": "Checking the file" if have == model.size else human_size(have)}
        try:
            await self.engine.download(self.core.http, model, tell, self.core.poll)
            self.core.notify("assistant_download", "The small AI is ready", f"{model.name} is downloaded and checked.")
        except HLError as err:
            self.core.notify("assistant_download", "The small AI couldn't be downloaded", self.safe(err))
        except OSError as err:
            self.core.notify("assistant_download", "The small AI couldn't be downloaded", f"The file couldn't be written ({err.strerror})")
        finally:
            self.loading = {}
        if self.local and self.cfg["ready"] and self.engine.have(self.model):
            try:
                await self.engine.start(self.model)
            except HLError as err:
                self.log.warning("%s", self.safe(err))
        await self.refresh()

    async def act(self, action: str, params: dict[str, Any], user: str) -> dict[str, Any] | str:
        if action == "ask":
            answer = await self.reply([{"role": "user", "content": str(params["text"])}], user)
            return {"message": f"{answer}\n\n({WHO.get(self.last.get('who', ''), 'HomeLink')}, {self.last['seconds']:.1f} s)", "stay": True}
        if action == "download":
            if self.loading or not self.running:
                raise HLError("It's already being downloaded, or the assistant is off")
            if self.engine.have(self.model):
                raise HLError(f"{self.model.name} is already downloaded")
            self.loading = {"label": f"Downloading {self.model.name}", "progress": 0, "stage": ""}
            self.spawn(self._load(self.model), "download")
            return "The download has started"
        if action == "remove":
            if self.loading:
                raise HLError("Wait until the download is finished")
            await self.engine.stop()
            for model in MODELS.values():
                self.engine.remove(model)
            return "The small AI is removed"
        ha, url = self.core.ha, f"http://{self.core.hostname}:{self.port}"
        entry = next((e["entry_id"] for e in await ha.entries("ollama") if self._mine(e)), None)
        if not entry:
            made = await ha.flow("ollama", {"url": url, "api_key": self.secret("serve_key")})
            entry = (made.get("result") or {}).get("entry_id") if isinstance(made.get("result"), dict) else made.get("result")
            entry = entry or next((e["entry_id"] for e in await ha.entries("ollama") if self._mine(e)), None)
        if not entry:
            raise HLError("Home Assistant didn't add it. Try again in a minute.")
        kids = await ha.ws1({"type": "config_entries/subentries/list", "entry_id": entry})
        if any(k.get("subentry_type") == "conversation" for k in kids or []):
            return "It's already in Home Assistant. Choose “HomeLink assistant” under Settings → Voice assistants."
        await ha.subflow(entry, "conversation", {"name": "HomeLink assistant", "model": NAME, "prompt": self.cfg["style"], "num_ctx": 8192, "max_history": 6, "keep_alive": -1, "think": False,
                                                 **({"llm_hass_api": ["assist"]} if self.remote and self.cfg["tasks"] else {})})
        return "Added. To use it for voice, open Settings → Voice assistants, choose your assistant, and pick “HomeLink assistant” as the conversation agent."


class _Fallback(Exception):
    """Your server failed before its first word, so the small AI may try."""
