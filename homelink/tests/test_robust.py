"""What happens when things go wrong: crashes, odd answers, damaged data, and people who send rubbish on purpose."""
import asyncio
import io
import json
import os
import random
import re
import tarfile
import time
import unittest
from pathlib import Path
from unittest import mock

import aiohttp
from aiohttp import web

from hl.modules.remote import Unclear
from hl.net import Reply
from hl.server import Dashboard
from hl.util import HLError
from hl.wyoming import Event, read, write

from .helpers import ADMIN, ALLOWED, Case
from .test_backups_webhooks import SEALED
from .test_modules import Cloudflare, Engine, FailoverTests, VoiceTests

APP = Path(__file__).parents[1]


class Rights(Case):
    def test_security_rating_is_8_of_8(self):
        """The same sum as rating_security() in the Supervisor. The lab also runs the real function."""
        text = (APP / "config.yaml").read_text()
        cfg = dict(re.findall(r"^(\w+): *(.+)$", text, re.M))
        self.assertEqual((cfg["hassio_role"], cfg["ingress"], cfg["apparmor"]), ("backup", "true", "true"))
        self.assertTrue((APP / "apparmor.txt").exists())
        for bad in ("privileged", "host_network", "host_pid", "host_uts", "docker_api", "full_access", "kernel_modules", "devices", "map"):
            self.assertNotIn(bad, cfg)
        self.assertEqual(min(8, 5 + 1 + 2), 8)

    async def test_every_module_works_with_the_small_role(self):
        """Turn on everything, open every page and run every test: nothing may ask for more than the role allows."""
        self.world.new_file = SEALED
        self.outside = {"https://": HLError("no internet")}
        await self.core.start()
        secrets = {"backups": {"password": "correct horse"}, "tunnel": {"token": "tok-1234567"}, "domains": {"cf_token": "cf-token-1"}}
        for ident, module in self.core.modules.items():
            if not module.always_on:
                try:
                    await self.setup(ident, {}, secrets.get(ident, {}))
                except HLError:
                    pass
            if module.running:
                await module.refresh()
                try:
                    await module.details()
                except HLError:
                    pass
            await self.core.run_test(module)
        await self.core.module("backups").make("Sam")
        self.assertEqual(self.world.refused, [])
        self.assertTrue(all(ALLOWED.match(path) for _, path, _ in self.world.calls))

    def test_versions_agree(self):
        import hl
        self.assertIn(f'version: "{hl.VERSION}"', (APP / "config.yaml").read_text())
        self.assertIn(f"## {hl.VERSION}", (APP / "CHANGELOG.md").read_text())


class Crashes(Case):
    async def test_a_broken_check_is_shown_and_the_checks_go_on(self):
        module = self.core.module("gpu")
        answers = [KeyError("x"), TypeError("y"), ("ok", "Fine")]

        async def check():
            answer = answers.pop(0) if answers else ("ok", "Fine")
            if isinstance(answer, Exception):
                raise answer
            return answer
        module.check = check
        with mock.patch.object(module, "check_every", 0.02):
            await self.setup("gpu")
            await self.until(lambda: module.health.state == "ok")
        self.assertEqual(answers, [])

    async def test_a_dead_worker_is_visible_and_started_again(self):
        module, runs = self.core.module("gpu"), []

        async def worker():
            runs.append(1)
            if len(runs) == 1:
                raise RuntimeError("surprise")
            await asyncio.sleep(60)

        async def on_start():
            module.spawn(worker(), "worker")
        module.on_start = on_start
        self.core.poll = 0.01
        await self.setup("gpu")
        await self.until(lambda: module.crashed)
        await module.refresh()  # a good check doesn't hide the dead worker
        self.assertEqual(module.health.state, "error")
        await self.until(lambda: len(runs) == 2)
        await self.until(lambda: module.health.state != "error")
        self.assertEqual(module.crashed, "")

    async def test_one_module_that_can_not_start_does_not_stop_the_others(self):
        async def boom():
            raise ZeroDivisionError
        self.core.store.update("gpu", enabled=True, config=self.core.module("gpu").cfg)
        self.core.module("gpu").on_start = boom
        await self.core.start()
        self.assertTrue(self.core.module("diagnostics").running)
        self.assertEqual(self.core.module("gpu").health.state, "error")

    async def test_a_module_starts_when_another_one_brings_what_it_needs(self):
        self.outside = {"https://": HLError("no internet"), "https://api.cloudflare.com": Cloudflare()}
        module = await self.setup("failover", {"mode": "switch", "record": "home.example.com", "routes": ["One | one.cfargotunnel.com | https://one.example.com", "Two | two.example.net | https://two.example.com"]})
        self.assertFalse(module.running)
        await self.setup("domains", {}, {"cf_token": "cf-token-1"})
        self.assertTrue(module.running)

    async def test_stopping_is_quick_even_when_one_module_hangs_for_a_while(self):
        await self.core.start()
        for ident in ("gpu", "diagnostics", "security"):
            async def slow():
                await asyncio.sleep(0.4)
            self.core.module(ident).on_stop = slow
        await self.setup("gpu")
        start = time.monotonic()
        await self.core.stop()
        self.assertLess(time.monotonic() - start, 1.0)


class DamagedBackups(Case):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.module = await self.setup("backups", {}, {"password": "correct horse"})

    def add(self, slug, data):
        self.world.backups.append({"slug": slug, "name": "HomeLink x", "date": "2026-12-20T00:00:00+00:00", "size_bytes": len(data)})
        self.world.files[slug] = data

    async def test_large_damaged_file_is_refused_quickly(self):
        self.add("damaged1", b"\0" * 1024 + b"rubbish!" * 8_000_000)  # it used to wait half a second for every piece
        with self.assertRaises(HLError):
            await asyncio.wait_for(self.module.verify("damaged1"), 10)

    async def test_connection_that_breaks_halfway_is_a_plain_error(self):
        async def half(request):
            resp = web.StreamResponse(headers={"Content-Length": str(len(SEALED))})
            await resp.prepare(request)
            await resp.write(SEALED[:5000])
            request.transport.abort()
            return resp
        app = web.Application()
        app.router.add_get("/backups/broken01/download", half)
        port = await self.host(app)
        self.add("broken01", SEALED)
        real = self.core.sup.url

        async def download(path):
            self.core.sup.url = f"http://127.0.0.1:{port}"
            try:
                return await type(self.core.sup).download(self.core.sup, path)
            finally:
                self.core.sup.url = real
        with mock.patch.object(self.core.sup, "download", download), self.assertRaises(HLError):
            await self.module.verify("broken01")
        self.assertEqual(self.module.busy(), "")

    async def test_a_failed_copy_leaves_nothing_behind(self):
        deleted = []

        async def dav(request):
            if request.method == "PUT":
                await request.content.read(1000)
                request.transport.abort()
            deleted.append(request.method)
            return web.Response(status=204)
        app = web.Application(client_max_size=50_000_000)
        app.router.add_route("*", "/dav/{name}", dav)
        port = await self.host(app)
        await self.setup("backups", {"offsite_url": f"http://127.0.0.1:{port}/dav", "offsite_user": "me"}, {"offsite_password": "pw"})
        self.add("sealed01", SEALED)
        with self.assertRaises(HLError):
            await self.module.copy("sealed01")
        self.assertEqual(deleted[-1], "DELETE")

    async def test_settings_wait_until_the_backup_is_finished(self):
        self.world.new_file = SEALED
        self.world.jobs = [{"uuid": "job1", "done": False, "progress": 10, "errors": []}]
        work = asyncio.create_task(self.module.make("Sam"))
        await self.until(lambda: self.module.job.get("progress") == 10)
        with self.assertRaisesRegex(HLError, "Wait until"):
            await self.setup("backups", {"keep": 5})
        self.world.jobs = []  # the Supervisor has already cleared the job away
        self.assertIn("is ready", await asyncio.wait_for(work, 10))
        await self.setup("backups", {"keep": 5})

    async def test_the_supervisor_may_be_away_for_a_moment(self):
        self.world.new_file = SEALED
        real, fails = self.core.sup.job, [HLError("Can't reach the Supervisor")] * 5

        async def job(ident):
            if fails:
                raise fails.pop()
            return await real(ident)
        with mock.patch.object(self.core.sup, "job", job):
            self.assertIn("is ready", await self.module.make("Sam"))


class OddWebhooks(Case):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.module = await self.setup("webhooks", {"per_minute": 600, "max_kb": 64})
        self.port = self.core.listener.runner.addresses[0][1]
        made = await self.module.act("add", {"name": "Door", "auth": "bearer"}, "Sam")
        self.path, self.auth = "/hook/" + made["link"].rsplit("/", 1)[1], {"Authorization": f"Bearer {made['secret']}"}
        self.client = aiohttp.ClientSession(f"http://127.0.0.1:{self.port}")

    async def asyncTearDown(self):
        await self.client.close()
        await super().asyncTearDown()

    async def test_poison_messages_do_not_block_the_ones_after_them(self):
        bodies = [b"NaN", b'{"x": Infinity}', b'"\\ud800"', b'{"\\udfff": 1}', b"\xff\xfe\x00", b"[" * 60_000, b"1e999", b"9" * 6000, b"", b"null", b'{"last": true}']
        for body in bodies:
            async with self.client.post(self.path, data=body, headers=self.auth) as r:
                self.assertIn(r.status, (202, 400), body[:20])
        await self.until(lambda: self.world.events and self.world.events[-1][1]["payload"] == {"last": True})
        self.assertEqual(self.module.state["queue"], [])
        self.assertTrue(json.loads((self.core.store.root / "state" / "webhooks.json").read_text()) is not None)

    async def test_waiting_for_home_assistant_uses_up_no_tries(self):
        self.world.config["state"] = "STARTING"
        async with self.client.post(self.path, data=b"{}", headers=self.auth) as r:
            self.assertEqual(r.status, 202)
        await asyncio.sleep(0.5)  # hundreds of rounds
        self.assertEqual([(m["tries"]) for m in self.module.state["queue"]], [0])
        self.module.state["queue"][0]["received"] = "2026-01-01T00:00:00+00:00"
        await self.until(lambda: self.module.state["failed"])
        self.assertEqual(self.module.state["queue"], [])

    async def test_messages_survive_a_restart_of_homelink(self):
        self.world.config["state"] = "STARTING"
        async with self.client.post(self.path, data=b'{"n": 1}', headers=self.auth) as r:
            self.assertEqual(r.status, 202)
        await self.core.stop()  # no chance to say goodbye is given to the queue itself
        self.world.config["state"] = "RUNNING"
        self.core = self.make_core()
        await self.core.start()
        await self.until(lambda: self.world.events)
        self.assertEqual(self.world.events[0][1]["payload"], {"n": 1})

    async def test_an_attacker_can_not_flood_the_record(self):
        for _ in range(60):
            async with self.client.post(self.path, data=b"{}", headers={"Authorization": "Bearer wrong"}) as r:
                self.assertIn(r.status, (401, 429))
        self.assertLessEqual(len([e for e in self.core.audit.tail() if e["action"] == "webhook.refused"]), 5)

    async def test_the_sender_behind_the_tunnel_is_named_but_nobody_can_pretend(self):
        async with self.client.post(self.path, data=b"{}", headers={"Authorization": "Bearer x", "Cf-Connecting-Ip": "203.0.113.7"}) as r:
            self.assertEqual(r.status, 401)
        self.assertEqual(self.core.audit.tail()[0]["who"] if "who" in self.core.audit.tail()[0] else self.core.audit.tail()[0]["actor"], "203.0.113.7")
        fake = mock.Mock(remote="192.168.1.9", headers={"Cf-Connecting-Ip": "203.0.113.7"})
        fake.transport.get_extra_info.return_value = ("172.30.33.5", 8098)
        self.assertEqual(self.core.listener.sender(fake), "192.168.1.9")

    async def test_slow_senders_are_cut_off(self):
        with mock.patch("hl.modules.webhooks.asyncio.timeout", lambda _s: asyncio.timeout_at(asyncio.get_running_loop().time() + 0.2)):
            reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
            writer.write(f"POST {self.path} HTTP/1.1\r\nHost: x\r\nContent-Length: 500\r\nAuthorization: {self.auth['Authorization']}\r\n\r\n{{".encode())
            line = await asyncio.wait_for(reader.readline(), 5)
            writer.close()
        self.assertIn(b"408", line)


class Unsure(FailoverTests):
    """A checking service with problems of its own must never cause a switch."""

    async def test_busy_checking_service_changes_nothing(self):
        module = await self.ready(outside_check=True)

        async def busy(*_a):
            raise Unclear("The outside checking service is busy")
        async def good(*_a):
            return True, "3 of 3"
        with mock.patch("hl.modules.remote.outside_check", good):
            await self.rounds(module, 3)
        marks = json.loads(json.dumps(module.state["marks"]))
        with mock.patch("hl.modules.remote.outside_check", busy):
            await self.rounds(module, 20)
        self.assertEqual(self.target(), "one.cfargotunnel.com")
        self.assertEqual([m["bad"] for m in module.state["marks"].values()], [0, 0])
        self.assertEqual([m["good"] for m in module.state["marks"].values()], [m["good"] for m in marks.values()])

    async def test_your_own_record_settings_stay(self):
        module = await self.ready()
        self.cf.records["r1"].update(proxied=False, comment="mine", content="old.example.net")
        await module.switch(module.routes()[1], "Sam", "test")
        self.assertEqual((self.cf.records["r1"]["proxied"], self.cf.records["r1"]["comment"]), (False, "mine"))
        await module.switch(module.routes()[0], "Sam", "test")
        self.assertEqual((self.cf.records["r1"]["proxied"], self.cf.records["r1"]["comment"]), (True, "mine"))


for name in [n for n in dir(FailoverTests) if n.startswith("test_")]:
    if name not in vars(Unsure):
        setattr(Unsure, name, None)  # only the new ones run here


class LongSpeech(VoiceTests):
    async def test_a_long_answer_with_a_slow_engine_is_not_cut_off(self):
        async def client(reader, writer):
            await read(reader)
            fmt = {"rate": 22050, "width": 2, "channels": 1}
            await write(writer, Event("audio-start", fmt))
            for _ in range(8):
                await asyncio.sleep(0.4)  # longer than the time limit all together, never too long in between
                await write(writer, Event("audio-chunk", fmt, b"\1\2" * 100))
            await write(writer, Event("audio-stop"))
        server = await asyncio.start_server(client, "127.0.0.1", 0)
        module = await self.setup("voice", {"stt_main": "", "tts_main": f"tcp://127.0.0.1:{server.sockets[0].getsockname()[1]}", "timeout": 2})
        start, reader_writer = time.monotonic(), await asyncio.open_connection("127.0.0.1", module.server.sockets[0].getsockname()[1])
        reader, writer = reader_writer
        await write(writer, Event("synthesize", {"text": "A long story"}))
        first = None
        size = 0
        while (event := await asyncio.wait_for(read(reader), 5)).type != "audio-stop":
            self.assertNotEqual(event.type, "error")
            if event.payload and first is None:
                first = time.monotonic() - start
            size += len(event.payload)
        writer.close()
        server.close()
        self.assertEqual(size, 1600)
        self.assertLess(first, 1.5)  # it starts to speak long before the engine is done

    async def test_a_break_in_the_middle_never_says_the_beginning_twice(self):
        async def client(reader, writer):
            await read(reader)
            fmt = {"rate": 22050, "width": 2, "channels": 1}
            await write(writer, Event("audio-start", fmt))
            await write(writer, Event("audio-chunk", fmt, b"\1\2" * 100))
            writer.close()
        server = await asyncio.start_server(client, "127.0.0.1", 0)
        good = Engine()
        module = await self.setup("voice", {"stt_main": "", "tts_main": f"tcp://127.0.0.1:{server.sockets[0].getsockname()[1]}", "tts_backup": await good.start(), "timeout": 2})
        got = await self.ask(module, Event("synthesize", {"text": "Hello"}))
        self.assertEqual((got[-1].type, good.voices), ("error", []))
        server.close()

    async def test_text_is_cut_after_a_sentence_and_not_in_a_word(self):
        engine = Engine()
        said = []
        module = await self.setup("voice", {"stt_main": "", "tts_main": await engine.start()})
        real = module._say_wyoming

        def spy(address, text, voice):
            said.append(text)
            return real(address, text, voice)
        module._say_wyoming = spy
        text = "This is one sentence. " * 100
        await module.speak(text)
        await module.speak(text * 10)
        self.assertEqual(said[0], text.strip())
        self.assertTrue(5000 < len(said[1]) <= 6000 and said[1].rstrip().endswith("."))

    async def test_strange_sound_formats_are_refused(self):
        module = await self.setup("voice", {"stt_main": await Engine().start(), "tts_main": ""})
        for fmt in ({"rate": 10**9, "width": 2, "channels": 1}, {"rate": 16000, "width": 400, "channels": 1}, {"rate": 16000, "width": 2, "channels": 0}, {"rate": -1, "width": 2, "channels": 1}):
            got = await self.ask(module, Event("transcribe", {}), Event("audio-start", fmt))
            self.assertEqual(got[0].type, "error", fmt)
        self.assertEqual((await self.ask(module, Event("describe")))[0].type, "info")


for name in [n for n in dir(VoiceTests) if n.startswith("test_")]:
    if name not in vars(LongSpeech):
        setattr(LongSpeech, name, None)


class Fuzz(Case):
    """Random rubbish. The seed is fixed so a failure can be repeated; HL_FUZZ makes it longer."""

    rounds = int(os.environ.get("HL_FUZZ", "400"))

    def value(self, rng, depth=0):
        kinds = [None, True, -1, 10**30, 1.5, "", "x" * 5000, "../../etc/passwd", "\0\n\r", "<img src=x onerror=alert(1)>", "${jndi:ldap://x}", "ü🙂", "http://169.254.169.254/", "tcp://[::1]:1", "{{ 1/0 }}"]
        pick = rng.random()
        if depth < 3 and pick < 0.15:
            return [self.value(rng, depth + 1) for _ in range(rng.randrange(4))]
        if depth < 3 and pick < 0.3:
            return {rng.choice(["a", "url", "name", "enabled"]): self.value(rng, depth + 1) for _ in range(rng.randrange(4))}
        return rng.choice(kinds)

    async def test_the_dashboard_never_breaks(self):
        rng = random.Random(1)
        self.outside = {"http": HLError("nothing outside")}
        dash = Dashboard(self.core)
        port = await self.host(dash.app())
        await self.core.start()
        head = {**ADMIN, "X-HomeLink-CSRF": dash._csrf("u-admin")}
        async with aiohttp.ClientSession(f"http://127.0.0.1:{port}", headers=head) as client:
            for turn in range(self.rounds):
                module = rng.choice(list(self.core.modules.values()))
                keys = [f.key for f in module.fields]
                if module.actions and rng.random() < 0.6:
                    action = rng.choice(module.actions)
                    path, body = f"/api/modules/{module.id}/actions/{action.id}", {"params": {f.key: self.value(rng) for f in action.fields}, "confirm": self.value(rng)}
                else:
                    path, body = f"/api/modules/{module.id}/settings", {"values": {k: self.value(rng) for k in rng.sample(keys, min(len(keys), 2))}, "secrets": self.value(rng), "enabled": rng.choice([True, False, "x", None])}
                if rng.random() < 0.1:
                    body = self.value(rng)
                async with client.post(path, json=body) as r:
                    text = await r.text()
                    self.assertLess(r.status, 500, (turn, path, body, text))
                    self.assertNotIn("Traceback", text)
            async with client.get("/api/overview") as r:
                self.assertEqual(r.status, 200)
        self.assertEqual(self.make_core().store.settings.get("schema"), self.core.store.settings.get("schema"))

    async def test_the_public_port_never_breaks(self):
        rng = random.Random(2)
        await self.setup("webhooks", {"per_minute": 600})
        await self.setup("mcp")
        port = self.core.listener.runner.addresses[0][1]
        words = [b"GET ", b"POST ", b"/hook/abcdefgh", b"/mcp", b" HTTP/1.1\r\n", b"Host: x\r\n", b"Content-Length: 5\r\n", b"Content-Length: -1\r\n", b"Transfer-Encoding: chunked\r\n", b"\r\n", b"ZZ\r\n", b"\0", b"\xff" * 50, b"A" * 9000, b"Authorization: Bearer x\r\n", b"{\"jsonrpc\":\"2.0\"}"]

        async def one(data):
            try:
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.write(data)
                writer.write_eof()
                got = await asyncio.wait_for(reader.read(), 25)
                writer.close()
                return got
            except (ConnectionError, OSError):
                return b""
        for _ in range(self.rounds // 20):
            for got in await asyncio.gather(*(one(b"".join(rng.choice(words) for _ in range(rng.randrange(1, 12)))) for _ in range(20))):
                self.assertNotIn(b"Traceback", got)
                self.assertNotRegex(got, rb"^HTTP/1\.1 2\d\d")
                self.assertNotRegex(got, rb"^HTTP/1\.1 5\d\d")
        async with aiohttp.ClientSession() as client, client.post(f"http://127.0.0.1:{port}/hook/abcdefgh", data=b"{}") as r:
            self.assertEqual(r.status, 401)

    async def test_the_voice_port_never_breaks(self):
        rng = random.Random(3)
        address = await Engine().start()
        module = await self.setup("voice", {"stt_main": address, "tts_main": address, "timeout": 2})
        port = module.server.sockets[0].getsockname()[1]
        kinds = ["describe", "synthesize", "transcribe", "audio-start", "audio-chunk", "audio-stop", "x", "", 5, None]

        async def one():
            try:
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                for _ in range(rng.randrange(1, 6)):
                    data = json.dumps({"type": rng.choice(kinds), "data": self.value(rng), "payload_length": rng.choice([None, 0, 3, -1, "x"])})
                    writer.write(data.encode() + b"\nabc")
                writer.write_eof()
                await asyncio.wait_for(reader.read(), 15)
                writer.close()
            except (ConnectionError, OSError):
                pass
        for _ in range(self.rounds // 20):
            await asyncio.gather(*(one() for _ in range(10)))
        self.assertEqual((await VoiceTests.ask(self, module, Event("describe")))[0].type, "info")
        self.assertEqual(module.crashed, "")

    async def test_odd_answers_from_services_never_end_the_checks(self):
        """Every address a module asks gives a random wrong answer. Checks and pages must still work."""
        rng = random.Random(4)
        await self.core.start()
        secrets = {"backups": {"password": "correct horse"}, "tunnel": {"token": "tok-1234567"}, "domains": {"cf_token": "cf-token-1"}}
        values = {"ollama": {"url": "http://127.0.0.1:9"}, "domains": {"names": ["ha.example.com"]}, "failover": {"record": "home.example.com", "routes": ["One | one.cfargotunnel.com | https://one.example.com", "Two | two.example.net | https://two.example.com"]}}
        for ident, module in self.core.modules.items():
            if not module.always_on:
                try:
                    await self.setup(ident, values.get(ident, {}), secrets.get(ident, {}))
                except HLError:
                    pass

        async def request(_m, url, **_kw):
            return Reply(rng.choice([200, 200, 200, 204, 404, 500]), {"Content-Type": "application/json"}, rng.choice([json.dumps(self.value(rng)).encode(), b"<html>", b""]), url)
        self.core.http.request = request
        for _ in range(self.rounds // 10):
            for module in self.core.modules.values():
                if module.running:
                    await module.refresh()
                    self.assertIn(module.health.state, ("ok", "warning", "error", "starting", "needs_setup"))
                steps = await self.core.run_test(module)
                self.assertFalse([s for s in steps if "doesn't understand" in str(s.get("detail"))], (module.id, steps))


class Overload(Case):
    async def test_many_at_once(self):
        """200 webhooks and 100 dashboard requests at the same time: all are answered and nothing gets lost."""
        module = await self.setup("webhooks", {"per_minute": 600})
        made = await module.act("add", {"name": "Door", "auth": "bearer"}, "Sam")
        port, dash = self.core.listener.runner.addresses[0][1], await self.host(Dashboard(self.core).app())

        async def hook(client, n):
            async with client.post(f"http://127.0.0.1:{port}/hook/{made['link'].rsplit('/', 1)[1]}", json={"n": n}, headers={"Authorization": f"Bearer {made['secret']}"}) as r:
                return r.status

        async def page(client):
            async with client.get(f"http://127.0.0.1:{dash}/api/overview", headers=ADMIN) as r:
                return r.status
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=0)) as client:
            codes = await asyncio.wait_for(asyncio.gather(*(hook(client, n) for n in range(200)), *(page(client) for _ in range(100))), 30)
        sent = codes[:200].count(202)
        self.assertEqual(set(codes[200:]), {200})
        self.assertTrue(set(codes[:200]) <= {202, 429, 503}, set(codes))
        await self.until(lambda: len(self.world.events) == sent, 30)
        self.assertEqual(len({e[1]["payload"]["n"] for e in self.world.events}), sent)

    async def test_a_large_tar_with_many_parts(self):
        module = await self.setup("backups", {}, {"password": "correct horse"})
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w") as tar:
            for n in range(3000):
                tar.addfile(tarfile.TarInfo(f"x{n}"), io.BytesIO(b""))
        self.world.backups.append({"slug": "many0001", "name": "HomeLink x", "date": "2026-12-20T00:00:00+00:00", "size_bytes": out.tell()})
        self.world.files["many0001"] = out.getvalue()
        with self.assertRaises(HLError):
            await asyncio.wait_for(module.verify("many0001"), 20)


if __name__ == "__main__":
    unittest.main()
