"""The small AI, your own server, and both together. The AI itself is a stand-in here, so it can also say wrong things on purpose."""
import asyncio
import dataclasses
import hashlib
import json
import os
import re
import time
import unittest
from pathlib import Path
from unittest import mock

import aiohttp
from aiohttp import web

from hl import engine as engine_file
from hl.net import Guard
from hl.util import HLError

from .helpers import Case

APP = Path(__file__).parents[1]
REAL = dict(engine_file.MODELS)
DATA = os.urandom(3_000_000)
MINI = dataclasses.replace(engine_file.MODELS["small"], size=len(DATA), sha256=hashlib.sha256(DATA).hexdigest(), memory=1)


def plan(intent, *targets, source="builtin", match=True):
    return {"match": match, "source": source, "intent": {"name": intent}, "targets": {t: {"matched": True} for t in targets}}


class Small(Case):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        program = APP / "tests" / "fake_llama.py"
        runner = Path(self.temp.name) / "llama-server"
        import sys
        runner.write_text(f"#!/bin/sh\nexec {sys.executable} {program} \"$@\"\n")
        runner.chmod(0o755)
        self.enterContext(mock.patch.dict(engine_file.MODELS, {"small": MINI, "tiny": MINI, "better": MINI}))
        self.module = self.core.module("assistant")
        self.engine = self.module.engine
        self.engine.program = str(runner)
        self.folder = self.engine.folder
        self.world.areas = [{"area_id": "k", "name": "Kitchen"}, {"area_id": "o", "name": "Office"}]
        self.world.states = [{"entity_id": e, "state": "on", "attributes": {"friendly_name": n}} for e, n in
                             (("light.kitchen", "Kitchen lights"), ("light.lamp", "Office lamp"), ("lock.front", "Front door"), ("switch.siren", "Yard siren"), ("light.hidden", "Secret lamp"))]
        self.world.exposed = {e: {"conversation": True} for e in ("light.kitchen", "light.lamp", "lock.front", "switch.siren")}
        self.world.plans = {"turn on the lights in the kitchen": plan("HassTurnOn", "light.kitchen"), "turn on office lamp": plan("HassTurnOn", "light.lamp"),
                            "unlock front door": plan("HassTurnOff", "lock.front"), "turn off everything": plan("HassTurnOff", *(f"light.l{n}" for n in range(30))),
                            "is the front door locked": plan("HassGetState", "lock.front"), "red alert": plan("x", source="trigger"), "open it": plan("HassTurnOn", "cover.garage"),
                            "run goodnight": plan("HassTurnOn", "script.unlock_car"), "turn on yard siren": plan("HassTurnOn", "switch.siren"), "turn on boiler room": plan("HassTurnOn"),
                            "cancel all timers": plan("HassCancelAllTimers"), "turn on nothing": plan("HassTurnOn", "light.x", match=False)}

    def install(self, say="Paris."):
        self.folder.mkdir(parents=True, exist_ok=True)
        (self.folder / MINI.file).write_bytes(DATA)
        self.say(say)

    def say(self, text):
        (self.folder / "say.txt").write_text(text if isinstance(text, str) else json.dumps(text))

    def asked(self):
        path = self.folder / "asked.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    async def on(self, **values):
        return await self.setup("assistant", values)

    async def ask(self, text):
        return await self.module.reply([{"role": "user", "content": text}], "Sam")

    @property
    def url(self):
        return f"http://127.0.0.1:{self.module.runner.addresses[0][1]}"

    async def chat(self, body, key=None):
        async with aiohttp.ClientSession(headers={"Authorization": f"Bearer {key or self.module.secret('serve_key')}"}) as client, client.post(self.url + "/api/chat", json=body) as r:
            return r.status, [json.loads(line) for line in (await r.text()).splitlines() if line]


class Tasks(Small):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.install()
        await self.on()

    async def test_plain_commands_never_need_the_ai(self):
        self.assertEqual(await self.ask("Turn on office lamp"), "Did: Turn on office lamp")
        self.assertEqual((self.world.spoken, self.asked(), self.module.last["who"]), (["Turn on office lamp"], [], "ha"))

    async def test_loose_words_become_a_command(self):
        self.say({"kind": "command", "text": "turn on the lights in the kitchen."})
        self.assertEqual(await self.ask("it is so dark in the kitchen"), "Did: turn on the lights in the kitchen")
        prompt = self.asked()[0]["messages"][0]["content"]
        self.assertIn("Rooms: Kitchen, Office.", prompt)
        self.assertIn("Kitchen lights", prompt)
        for secret in ("Secret lamp", "Front door", "Yard siren"):  # not exposed, or not for the AI
            self.assertNotIn(secret, prompt)
        self.assertEqual(self.asked()[0]["response_format"]["json_schema"]["schema"]["properties"]["kind"]["enum"], ["command", "answer"])

    async def test_a_question_gets_an_answer_and_nothing_happens(self):
        self.say({"kind": "answer", "text": "Paris."})
        self.assertEqual(await self.ask("capital of France?"), "Paris.")
        self.assertEqual((self.world.spoken, self.module.last["who"]), ([], "builtin"))

    async def test_whatever_the_ai_says_dangerous_things_never_happen(self):
        for bad in ("unlock front door", "open it", "run goodnight", "turn on yard siren", "red alert", "turn off everything", "cancel all timers", "turn on nothing",
                    "turn on boiler room", "something else", "", "x" * 400, "disarm the alarm"):
            self.say({"kind": "command", "text": bad})
            answer = await self.ask("please do the thing")
            self.assertTrue(answer, bad)
        self.assertEqual(self.world.spoken, [])
        self.assertEqual([c for c in self.world.calls if "/services/" in c[1]], [])

    async def test_dangerous_words_are_also_refused_when_you_type_them_yourself(self):
        self.assertIn("safety", await self.ask("unlock front door"))
        self.assertEqual((self.world.spoken, self.asked()), ([], []))
        self.assertEqual(await self.ask("is the front door locked"), "Did: is the front door locked")  # looking is fine

    async def test_nonsense_from_the_ai(self):
        for bad in ("", "{", '{"kind": 5}', '{"kind": "command"}', "[1]", "null", '"x"', '{"kind": "answer", "text": ""}', "<think>hmm"):
            self.say(bad)
            self.assertTrue(await self.ask("hello there"))
        self.assertEqual(self.world.spoken, [])

    async def test_without_tasks_it_only_talks(self):
        await self.on(tasks=False)
        self.say("Turn it on yourself.")
        self.assertEqual(await self.ask("turn on office lamp"), "Turn it on yourself.")
        self.assertEqual(self.world.spoken, [])
        self.assertNotIn("response_format", self.asked()[0])

    async def test_one_at_a_time_and_a_short_line(self):
        self.say({"kind": "answer", "text": "ok"})
        real = self.module._reply

        async def slow(*a):
            await asyncio.sleep(0.2)
            return await real(*a)
        self.module._reply = slow
        got = await asyncio.gather(*(self.ask("hello there") for _ in range(6)), return_exceptions=True)
        self.assertEqual((got.count("ok"), sum(isinstance(g, HLError) for g in got)), (3, 3))
        self.assertEqual(await self.ask("hello there"), "ok")
        self.assertEqual(self.module._waiting, 0)

    async def test_home_assistant_away_still_answers_questions(self):
        self.say("Blue.")
        with mock.patch.object(self.core.ha, "ws1", side_effect=HLError("away")):
            self.assertEqual(await self.ask("colour of the sky"), "Blue.")

    async def test_long_talks_are_shortened(self):
        self.say({"kind": "answer", "text": "ok"})
        talk = [{"role": "system", "content": "s" * 90_000}] + [{"role": r, "content": "word " * 2000} for r in ("user", "assistant") * 20] + [{"role": "tool", "content": "x"}, {"role": "user", "content": "hi there"}]
        await self.module.reply(talk, "Sam")
        self.assertLess(len(json.dumps(self.asked()[0]["messages"])), 12_000)


class Engine(Small):
    async def test_it_waits_for_the_download_and_says_so(self):
        await self.on()
        await self.module.refresh()
        self.assertEqual((self.module.health.state, "Download small AI" in self.module.health.message), ("needs_setup", True))
        with self.assertRaisesRegex(HLError, "isn't downloaded"):
            await self.ask("hello there")

    async def test_ready_means_started_and_a_crash_is_repaired(self):
        self.install()
        await self.on()
        await self.until(lambda: self.engine.running)
        args = json.loads((self.folder / "args.json").read_text())
        self.assertTrue(args[args.index("--host") + 1].endswith(".sock"))  # nothing on the network
        self.assertIn("--offline", args)
        self.say("CRASH")
        with self.assertRaises(HLError):
            await self.ask("hello there")
        self.say({"kind": "answer", "text": "back"})
        self.assertEqual(await self.ask("hello there"), "back")
        home = self.engine._home.name
        self.assertEqual(os.stat(home).st_mode & 0o777, 0o700)
        proc = self.engine.proc
        await self.core.stop()
        self.assertIsNotNone(proc.returncode)
        self.assertFalse(Path(home).exists())

    async def test_not_ready_starts_on_demand_and_frees_the_memory(self):
        self.install('{"kind": "answer", "text": "ok"}')
        await self.on(ready=False)
        await asyncio.sleep(0.1)
        self.assertFalse(self.engine.running)
        self.assertEqual((await self.module.check())[0], "ok")
        self.assertEqual(await self.ask("hello there"), "ok")
        self.engine.used -= 700
        await self.until(lambda: not self.engine.running)

    async def test_broken_model_and_too_little_memory(self):
        self.install()
        (self.folder / "broken").touch()
        await self.on(ready=False)
        with self.assertRaisesRegex(HLError, "can't be loaded"):
            await self.ask("hello there")
        with mock.patch.object(engine_file, "free_memory", return_value=0), self.assertRaisesRegex(HLError, "Choose a smaller"):
            await self.ask("hello there")
        await self.on(ready=True)
        await self.until(lambda: self.module.trouble)
        self.assertEqual((await self.module.check())[0], "error")

    async def test_models_are_pinned(self):
        for model in REAL.values():
            self.assertRegex(model.sha256, r"^[0-9a-f]{64}$")
            self.assertRegex(model.revision, r"^[0-9a-f]{40}$")
        text = (APP / "config.yaml").read_text()
        self.assertIn('"*.gguf"', text)  # never in a backup
        self.assertIn('"*.part"', text)


class Download(Small):
    """The download goes to a small server that behaves badly."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.core.http.guard = Guard(["127.0.0.0/8"])
        self.wants, self.data, self.cut, self.ranges = [], DATA, 0, True

        async def file(request):
            self.wants.append(request.headers.get("Range"))
            start = int(re.match(r"bytes=(\d+)-", request.headers["Range"])[1]) if self.ranges else 0
            body = self.data[start:]
            reply = web.StreamResponse(status=206 if self.ranges else 200, headers={"Content-Length": str(len(body))})
            await reply.prepare(request)
            if self.cut:
                self.cut -= 1
                await reply.write(body[:700_000])
                await asyncio.sleep(0.05)
                request.transport.abort()
                return reply
            await reply.write(body)
            return reply

        async def away(_request):
            raise web.HTTPFound("/file")
        app = web.Application()
        app.router.add_get("/start", away)
        app.router.add_get("/file", file)
        self.port = await self.host(app)
        self.enterContext(mock.patch.object(type(MINI), "url", property(lambda _s: f"http://127.0.0.1:{self.port}/start")))
        self.enterContext(mock.patch.object(engine_file, "PUBLIC", "local"))
        self.folder.mkdir(parents=True, exist_ok=True)
        self.say({"kind": "answer", "text": "ok"})

    async def fetch(self):
        await self.on()
        self.assertIn("Hugging Face", await self.module.preview("download", {}, "Sam"))
        await self.module.act("download", {}, "Sam")
        await self.until(lambda: not self.module.loading, 20)

    async def test_goes_on_after_every_break(self):
        self.cut = 3
        await self.fetch()
        self.assertTrue(self.engine.have(MINI))
        self.assertEqual(self.wants, ["bytes=0-", "bytes=700000-", "bytes=1400000-", "bytes=2100000-"])
        self.assertEqual((self.folder / MINI.file).read_bytes(), DATA)
        self.assertEqual(await self.ask("hello there"), "ok")
        await self.module.act("remove", {}, "Sam")
        self.assertFalse(self.engine.have(MINI))
        self.assertFalse(self.engine.running)

    async def test_a_server_that_starts_over(self):
        self.ranges, self.cut = False, 1
        await self.fetch()
        self.assertEqual((self.folder / MINI.file).read_bytes(), DATA)

    async def test_a_changed_file_is_never_used(self):
        self.data = DATA[:-1] + b"!"
        await self.fetch()
        self.assertFalse(self.engine.have(MINI))
        self.assertEqual(list(self.folder.glob("*.part")) + list(self.folder.glob("*.gguf")), [])

    async def test_turning_it_off_pauses_the_download(self):
        self.cut = 1000
        self.core.poll = 1.0
        await self.on()
        await self.module.act("download", {}, "Sam")
        await self.until(lambda: len(self.wants) > 0)
        await self.until(lambda: list(self.folder.glob("*.part")))
        await asyncio.sleep(0.2)
        await self.setup("assistant", {}, on=False)
        self.assertEqual(self.module.loading, {})
        self.cut, self.core.poll = 0, 0.001
        await self.fetch()
        self.assertNotEqual(self.wants[-1], "bytes=0-")
        self.assertTrue(self.engine.have(MINI))


class Server(Small):
    """Your own Ollama server first, and what happens when it fails."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.mode, self.got = "ok", []
        self.words = ['{"kind": "answer", ', '"text": "From the server."}']

        async def chat(request):
            body = await request.json()
            self.got.append(body)
            if self.mode == "500":
                return web.json_response({"error": "model requires more system memory"}, status=500)
            if self.mode == "hang":
                await asyncio.sleep(30)
            reply = web.StreamResponse()
            await reply.prepare(request)
            for number, word in enumerate(self.words):
                if self.mode == "half" and number:
                    request.transport.abort()
                    return reply
                await reply.write(json.dumps({"model": body["model"], "message": {"role": "assistant", "content": word}, "done": False}).encode() + b"\n")
            if self.mode == "tool":
                await reply.write(json.dumps({"message": {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "HassTurnOn", "arguments": {"name": "lamp"}}}]}, "done": False}).encode() + b"\n")
            await reply.write(json.dumps({"message": {"role": "assistant", "content": ""}, "done": True, "done_reason": "stop", "eval_count": 5}).encode() + b"\n")
            return reply
        app = web.Application()
        app.router.add_post("/api/chat", chat)
        app.router.add_get("/api/version", lambda _r: self.answer({"version": "0.40.0"}))
        app.router.add_get("/api/tags", lambda _r: self.answer({"models": [{"name": "nomic-embed-text"}, {"name": "llama3.1:latest"}]}))
        self.port = await self.host(app)
        await self.setup("ollama", {"url": f"http://127.0.0.1:{self.port}"}, on=False)  # the card itself may stay off

    async def answer(self, data):
        if self.mode == "down":
            raise web.HTTPServiceUnavailable
        return web.json_response(data)

    async def test_needs_the_address(self):
        await self.setup("ollama", {"url": ""}, on=False)
        await self.on(source="both")
        self.assertEqual((self.module.running, "Ollama card" in self.module.missing()), (False, True))
        await self.setup("ollama", {"url": f"http://127.0.0.1:{self.port}"}, on=False)
        self.assertTrue(self.module.running)  # starts by itself as soon as the address is there

    async def test_only_the_server(self):
        await self.on(source="server")
        self.assertEqual(await self.ask("hello there"), "From the server.")
        self.assertEqual((self.got[0]["model"], self.got[0]["format"]["required"]), ("llama3.1:latest", ["kind", "text"]))
        self.assertEqual((await self.module.check()), ("ok", "Your server answers with llama3.1:latest"))
        self.mode = "500"
        with self.assertRaisesRegex(HLError, "more system memory"):
            await self.ask("hello there")
        self.assertFalse(self.engine.running)
        self.assertIn("more system memory", (await self.module.check())[1])

    async def test_the_small_ai_takes_over_and_gives_back(self):
        self.install({"kind": "answer", "text": "From the small one."})
        await self.on(source="both")
        self.assertEqual(await self.ask("hello there"), "From the server.")
        self.mode = "500"
        self.assertEqual(await self.ask("hello there"), "From the small one.")
        await self.until(lambda: self.module.health.state == "warning" and "more system memory" in self.module.health.message)  # shown at once
        self.assertNotIn("{", self.module.health.message)
        count = len(self.got)
        self.assertEqual(await self.ask("hello there"), "From the small one.")
        self.assertEqual(len(self.got), count)  # for a minute it doesn't even try, so answers stay quick
        self.mode = "down"
        state, text = await self.module.check()
        self.assertEqual(state, "warning")
        self.assertIn("small AI", text)
        self.mode = "ok"
        self.assertEqual((await self.module.check())[0], "warning")  # it's there, but the last question went wrong
        self.module.server_down -= 61
        self.assertEqual((await self.module.check())[0], "ok")
        self.assertEqual(await self.ask("hello there"), "From the server.")

    async def test_a_server_that_hangs(self):
        self.install({"kind": "answer", "text": "From the small one."})
        await self.on(source="both")
        self.mode = "hang"
        real = self.module._ask_server
        with mock.patch.object(self.module, "_ask_server", lambda body, _patience: real(body, 0.3)):
            start = time.monotonic()
            self.assertEqual(await self.ask("hello there"), "From the small one.")
        self.assertLess(time.monotonic() - start, 5)

    async def test_home_assistants_own_tools_reach_the_server(self):
        self.install({"kind": "command", "text": "turn on office lamp"})
        await self.on(source="both")
        self.mode, self.words = "tool", ["One moment."]
        body = {"model": "homelink:latest", "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "lamp please"}], "tools": [{"type": "function", "function": {"name": "HassTurnOn"}}],
                "options": {"num_ctx": 8192}, "keep_alive": -1, "think": False, "stream": True}
        status, lines = await self.chat(body)
        self.assertEqual(status, 200)
        self.assertEqual((self.got[0]["tools"], self.got[0]["keep_alive"], self.got[0]["model"]), (body["tools"], -1, "llama3.1:latest"))
        self.assertTrue(any(line["message"].get("tool_calls") for line in lines))
        self.assertTrue(all(line["model"] == "homelink:latest" and line["created_at"].endswith("Z") for line in lines))
        self.mode = "500"  # now the small AI has to do it, in its own careful way
        status, lines = await self.chat(body)
        self.assertEqual((status, lines[0]["message"]["content"], self.world.spoken), (200, "Did: turn on office lamp", ["turn on office lamp"]))

    async def test_a_break_halfway_is_an_error_and_never_two_answers(self):
        self.install({"kind": "answer", "text": "small"})
        await self.on(source="both")
        self.mode, self.words = "half", ["First half", "second half"]
        status, lines = await self.chat({"model": "homelink:latest", "messages": [{"role": "user", "content": "x"}], "tools": [{"a": 1}]})
        self.assertEqual((status, lines[0]["message"]["content"], "error" in lines[-1], len(lines)), (200, "First half", True, 2))


class ForHomeAssistant(Small):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.install({"kind": "answer", "text": "Paris."})
        await self.on()

    async def test_nobody_gets_in_without_the_key(self):
        async with aiohttp.ClientSession() as client:
            for path in ("/", "/api/tags", "/api/version"):
                for head in ({}, {"Authorization": "Bearer x"}, {"Authorization": "Bearer "}, {"Authorization": "Bearer é"}):
                    async with client.get(self.url + path, headers=head) as r:
                        self.assertEqual(r.status, 401)
        self.assertEqual((await self.chat({"messages": []}, key="wrong"))[0], 401)
        self.assertNotIn(self.module.secret("serve_key"), json.dumps(await self.module.details()) + "".join(self.core.log_lines))

    async def test_streamed_and_whole(self):
        status, lines = await self.chat({"model": "homelink:latest", "messages": [{"role": "user", "content": "capital of France"}]})
        self.assertEqual((status, lines[0]["message"]["content"], lines[-1]["done"]), (200, "Paris.", True))
        status, lines = await self.chat({"model": "homelink:latest", "messages": [{"role": "user", "content": "capital of France"}], "stream": False})
        self.assertEqual((len(lines), lines[0]["message"]["content"], lines[0]["done"]), (1, "Paris.", True))

    async def test_structured_answers(self):
        self.say({"room": "Kitchen"})
        shape = {"type": "object", "properties": {"room": {"type": "string"}}}
        _, lines = await self.chat({"messages": [{"role": "user", "content": "which room"}], "format": shape})
        self.assertEqual(json.loads("".join(x["message"]["content"] for x in lines)), {"room": "Kitchen"})
        self.assertEqual(self.asked()[0]["response_format"]["json_schema"]["schema"], shape)

    async def test_rubbish(self):
        for bad in ({}, {"messages": 5}, {"messages": []}, {"messages": ["x"]}, {"messages": [{"role": "user"}]}, {"messages": [{"role": 5, "content": 6}]}, [], None, {"messages": [{"role": "user", "content": None}]}):
            status, _ = await self.chat(bad)
            self.assertIn(status, (400, 503), bad)

    async def test_who_goes_away_halfway_leaves_nothing_locked(self):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.module.runner.addresses[0][1])
        body = json.dumps({"messages": [{"role": "user", "content": "hello there"}]}).encode()
        writer.write(b"POST /api/chat HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer " + self.module.secret("serve_key").encode() + f"\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)
        await writer.drain()
        writer.transport.abort()
        await asyncio.sleep(0.3)
        self.assertEqual(await self.ask("hello there"), "Paris.")
        self.assertEqual((self.module._waiting, self.module._turn.locked()), (0, False))

    async def test_the_test_button(self):
        self.say("ready")
        steps = {s["name"]: s for s in await self.core.run_test(self.module)}
        self.assertTrue(steps["Small AI"]["ok"])
        self.assertIn("2 rooms", steps["Tasks"]["detail"])


if __name__ == "__main__":
    unittest.main()
