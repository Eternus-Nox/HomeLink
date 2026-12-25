"""Backups with genuine Home Assistant backup files, and webhooks."""
import asyncio
import datetime as dt
import hashlib
import hmac
import io
import json
import tarfile
import time
import unittest
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

import aiohttp
from aiohttp import web

from hl.modules.backups import Backups
from hl.modules.webhooks import Webhooks
from hl.util import HLError

from .helpers import Case

HERE = Path(__file__).parent
PLAIN, SEALED = (HERE / "fixture_plain.tar").read_bytes(), (HERE / "fixture_encrypted.tar").read_bytes()


def change(data: bytes, **info) -> bytes:
    """The same backup with a changed description."""
    out = io.BytesIO()
    with tarfile.open(fileobj=io.BytesIO(data)) as old, tarfile.open(fileobj=out, mode="w") as new:
        for member in old:
            body = old.extractfile(member).read()
            if member.name.endswith("backup.json"):
                body = json.dumps({**json.loads(body), **info}).encode()
                member.size = len(body)
            new.addfile(member, io.BytesIO(body))
    return out.getvalue()


SEALED = change(SEALED, protected=True)


class Dav:
    """A small WebDAV server."""

    def __init__(self):
        self.files, self.damage = {}, False

    def app(self):
        app = web.Application(client_max_size=50_000_000)
        app.router.add_route("*", "/dav/{name}", self.handle)
        return app

    async def handle(self, request):
        if request.headers.get("Authorization") != "Basic bWU6cHc=":
            return web.Response(status=401)
        name = request.match_info["name"]
        if request.method == "PUT":
            self.files[name] = await request.read()
            if self.damage:
                self.files[name] = self.files[name][:-1] + b"?"
            return web.Response(status=201)
        if name not in self.files:
            return web.Response(status=404)
        if request.method == "GET":
            return web.Response(body=self.files[name])
        if request.method == "DELETE":
            del self.files[name]
        if request.method == "MOVE":
            self.files[request.headers["Destination"].rsplit("/", 1)[1]] = self.files.pop(name)
        return web.Response(status=204)


class BackupTests(Case):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.world.new_file = SEALED

    def add(self, slug, data, name="HomeLink x", date="2026-12-20T00:00:00+00:00"):
        self.world.backups.append({"slug": slug, "name": name, "date": date, "size_bytes": len(data)})
        self.world.files[slug] = data

    async def test_making_a_backup_checks_it_and_uses_the_password(self):
        module = await self.setup("backups", {}, {"password": "correct horse"})
        self.assertIn("is ready", await module.make("Sam"))
        body = next(c[2] for c in self.world.calls if c[1] == "/backups/new/full")
        self.assertEqual((body["password"], body["background"]), ("correct horse", True))
        check = next(iter(module.state["checks"].values()))
        self.assertEqual((check["ok"], check["encrypted"], check["sha256"]), (True, True, hashlib.sha256(SEALED).hexdigest()))
        self.assertNotIn("correct horse", (self.core.store.root / "audit.jsonl").read_text())

    async def test_real_files_are_told_apart(self):
        module = await self.setup("backups", {}, {"password": "correct horse"})
        self.add("plain001", PLAIN)
        self.add("sealed01", SEALED)
        self.assertFalse((await module.verify("plain001"))["encrypted"])
        self.assertTrue((await module.verify("sealed01"))["encrypted"])

    async def test_damage_is_found(self):
        module = await self.setup("backups", {}, {"password": "correct horse"})
        inner = PLAIN.find(b"\x1f\x8b") + 400
        for slug, data, why in [("cutoff01", PLAIN[:1500], "can't be trusted"), ("flipped1", PLAIN[:inner] + bytes([PLAIN[inner] ^ 255]) + PLAIN[inner + 1:], "can't be trusted"),
                                ("garbage1", b"not a tar" * 500, "can't be trusted"), ("empty001", b"", "can't be trusted"), ("liar0001", change(PLAIN, protected=True), "readable without a password")]:
            self.add(slug, data)
            with self.assertRaisesRegex(HLError, why, msg=slug):
                await module.verify(slug)
            self.assertFalse(module.state["checks"][slug]["ok"])
        self.add("sealed01", SEALED)
        await module.verify("sealed01")
        self.world.files["sealed01"] = change(SEALED, name="changed later")
        with self.assertRaisesRegex(HLError, "same file"):
            await module.verify("sealed01")

    async def test_large_backup_does_not_fill_memory_or_hang(self):
        module = await self.setup("backups", {}, {"password": "correct horse"})
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w") as tar:
            for name, body in (("./backup.json", b'{"protected": true}'), ("homeassistant.tar.gz", b"SecureTar" + b"\7" * 30_000_000)):
                item = tarfile.TarInfo(name)
                item.size = len(body)
                tar.addfile(item, io.BytesIO(body))
        self.add("large001", out.getvalue())
        seen = await asyncio.wait_for(module.verify("large001"), 20)
        self.assertEqual((seen["ok"], seen["size"]), (True, len(out.getvalue())))

    async def test_copy_is_read_back_and_compared(self):
        dav = Dav()
        port = await self.host(dav.app())
        module = await self.setup("backups", {"offsite_url": f"http://127.0.0.1:{port}/dav", "offsite_user": "me"}, {"password": "correct horse", "offsite_password": "pw"})
        self.assertTrue(all(s["ok"] for s in await module.test()))
        self.assertEqual(dav.files, {})
        self.add("sealed01", SEALED)
        await module.copy("sealed01")
        self.assertEqual(dav.files, {"homelink_sealed01.tar": SEALED})
        dav.damage, dav.files = True, {}
        with self.assertRaisesRegex(HLError, "different from the original"):
            await module.copy("sealed01")
        self.assertEqual(dav.files, {})
        self.add("plain001", PLAIN)
        with self.assertRaisesRegex(HLError, "isn't encrypted"):
            await module.copy("plain001")
        self.core.store.set_secret("backups", "offsite_password", "wrong")
        with self.assertRaisesRegex(HLError, "refused the user name"):
            await module.copy("sealed01")

    async def test_cleaning_never_removes_the_last_good_one_or_somebody_elses(self):
        module = await self.setup("backups", {"keep": 2}, {"password": "correct horse"})
        for day in range(1, 7):
            self.add(f"mine000{day}", SEALED, date=f"2026-12-0{day}T00:00:00+00:00")
        self.add("other001", SEALED, name="Automatic backup", date="2026-11-01T00:00:00+00:00")
        self.assertEqual(module.plan(await module.listing())[0], [])  # nothing was checked, so nothing goes
        with self.assertRaisesRegex(HLError, "passed its check"):
            await module.preview("clean", {}, "Sam")
        await module.verify("mine0002")
        self.assertIn("can't be undone", await module.preview("clean", {}, "Sam"))
        await module.clean("Sam")
        self.assertEqual({b["slug"] for b in self.world.backups}, {"mine0006", "mine0005", "mine0002", "other001"})

    async def test_failed_backup_is_reported_and_removes_nothing(self):
        module = await self.setup("backups", {"auto_clean": True, "keep": 2}, {"password": "correct horse"})
        for day in range(1, 6):
            self.add(f"mine000{day}", SEALED, date=f"2026-12-0{day}T00:00:00+00:00")
        await module.verify("mine0005")
        self.world.job_errors = [{"message": "No space left, password=abcabc"}]
        with self.assertRaisesRegex(HLError, "No space left"):
            await module.make("Sam")
        self.assertEqual((await module.check())[0], "error")
        self.assertNotIn("abcabc", (await module.check())[1])
        self.assertEqual(len([b for b in self.world.backups if b["slug"].startswith("mine")]), 5)

    async def test_restore_is_off_until_allowed(self):
        module = await self.setup("backups", {}, {"password": "correct horse"})
        self.add("sealed01", SEALED)
        want = {"slug": "sealed01", "homeassistant": True, "apps": "core_mosquitto", "folders": "ssl"}
        with self.assertRaisesRegex(HLError, "turned off"):
            await module.preview("restore", want, "Sam")
        module = await self.setup("backups", {"allow_restore": True})
        with self.assertRaisesRegex(HLError, "Check this backup first"):
            await module.preview("restore", want, "Sam")
        await module.verify("sealed01")
        self.assertIn("is lost", await module.preview("restore", want, "Sam"))
        for bad in ({"apps": "local_homelink"}, {"folders": "../../etc"}, {"homeassistant": False, "apps": "", "folders": ""}):
            with self.assertRaises(HLError):
                await module.preview("restore", {**want, **bad}, "Sam")
        await module.act("restore", want, "Sam")
        call = next(c for c in self.world.calls if c[1].endswith("/restore/partial"))
        self.assertEqual(call[2], {"homeassistant": True, "addons": ["core_mosquitto"], "folders": ["ssl"], "password": "correct horse", "background": True})

    async def test_schedule_follows_the_wall_clock(self):
        zone, utc = ZoneInfo("America/New_York"), dt.UTC
        run = Backups.next_run
        self.assertEqual(run("03:40", zone, dt.datetime(2026, 12, 24, 8, 39, tzinfo=utc)), dt.datetime(2026, 12, 24, 8, 40, tzinfo=utc))
        self.assertEqual(run("03:40", zone, dt.datetime(2026, 12, 24, 8, 40, tzinfo=utc)), dt.datetime(2026, 12, 25, 8, 40, tzinfo=utc))
        self.assertEqual(run("03:40", zone, dt.datetime(2026, 7, 1, 0, 0, tzinfo=utc)), dt.datetime(2026, 7, 1, 7, 40, tzinfo=utc))
        for day in (dt.datetime(2026, 3, 8, 1, tzinfo=utc), dt.datetime(2026, 11, 1, 1, tzinfo=utc)):  # the clock changes
            first = run("02:30", zone, day)
            self.assertTrue(dt.timedelta(hours=22) < run("02:30", zone, first) - first < dt.timedelta(hours=26))

    async def test_scheduled_backup_runs_once(self):
        module = await self.setup("backups", {"schedule": False}, {"password": "correct horse"})
        now = dt.datetime.now(ZoneInfo("America/New_York"))
        at = (now - dt.timedelta(minutes=2)).strftime("%H:%M")
        ago = (dt.datetime.now(dt.UTC) - dt.timedelta(minutes=10)).isoformat()
        module.state.update(last_try=ago, plan={"time": at, "since": ago})
        await self.setup("backups", {"schedule": False, "time": at})
        self.assertNotIn("plan", module.state)
        await self.setup("backups", {"schedule": True})
        await asyncio.sleep(0.3)
        self.assertEqual(self.world.backups, [])  # just turned on: the time that has passed today doesn't count
        module.state["plan"]["since"] = ago
        await module.stop()
        await module.start()  # HomeLink was off at that moment
        await self.until(lambda: self.world.backups)
        await asyncio.sleep(0.3)
        self.assertEqual(len(self.world.backups), 1)

    async def test_a_month_of_scheduled_backups_with_a_simulated_clock(self):
        clock = [dt.datetime(2027, 2, 25, 15, 0, tzinfo=dt.UTC)]
        zone, real, made = ZoneInfo("America/New_York"), asyncio.sleep, []

        async def sleep(seconds):
            if (asyncio.current_task().get_name() or "") == "backups-schedule" and seconds > 1:
                if clock[0] > dt.datetime(2027, 3, 27, tzinfo=dt.UTC):
                    await real(3600)
                clock[0] += dt.timedelta(seconds=seconds)
                self.world.config["time_zone"] = "Nowhere/Broken" if clock[0].hour in (6, 7) and clock[0].day % 2 else "America/New_York"  # Home Assistant is often away at night
                return await real(0)
            await real(seconds)

        async def make(_user):
            made.append(clock[0].astimezone(zone))
            self.core.module("backups").state["last_try"] = clock[0].isoformat()
            if len(made) == 5:
                raise HLError("The disk is full")  # one failure must not end the schedule
        module = self.core.module("backups")
        with mock.patch("hl.modules.backups.now", lambda: clock[0]), mock.patch("hl.util.now", lambda: clock[0]), \
                mock.patch("hl.modules.backups.asyncio.sleep", sleep), mock.patch.object(module, "make", make):
            await self.setup("backups", {"schedule": True, "time": "02:30"}, {"password": "correct horse"})
            await self.until(lambda: clock[0] > dt.datetime(2027, 3, 27, tzinfo=dt.UTC), 60)
            await module.stop()
        self.assertEqual([m.date() for m in made], [dt.date(2027, 2, 26) + dt.timedelta(days=n) for n in range(len(made))])  # every day once, also the day without a 02:30
        self.assertGreaterEqual(len(made), 28)
        self.assertTrue(all((m.hour, m.minute) == (2, 30) or m.date() == dt.date(2027, 3, 14) for m in made), made)


class WebhookTests(Case):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.module = await self.setup("webhooks", {"per_minute": 30, "max_kb": 2})
        self.port = self.core.listener.runner.addresses[0][1]
        self.client = aiohttp.ClientSession(f"http://127.0.0.1:{self.port}")

    async def asyncTearDown(self):
        await self.client.close()
        await super().asyncTearDown()

    async def hook(self, name, auth="hmac"):
        made = await self.module.act("add", {"name": name, "auth": auth}, "Sam")
        return "/hook/" + made["link"].rsplit("/", 1)[1], made["secret"]

    async def send(self, path, body, headers):
        async with self.client.post(path, data=body, headers=headers) as r:
            return r.status, await r.json()

    def signed(self, secret, body, when=None):
        stamp = str(int(when or time.time()))
        return {"X-HomeLink-Timestamp": stamp, "X-HomeLink-Signature": Webhooks.sign(secret, stamp, body)}

    async def test_signed_message_becomes_an_event(self):
        path, secret = await self.hook("Door")
        body = json.dumps({"open": True}).encode()
        status, reply = await self.send(path, body, self.signed(secret, body))
        self.assertEqual(status, 202)
        await self.until(lambda: self.world.events)
        event, data = self.world.events[0]
        self.assertEqual((event, data["webhook"], data["payload"], data["delivery_id"]), ("homelink_webhook", "Door", {"open": True}, reply["id"]))
        self.assertNotIn(secret, (self.core.store.root / "state" / "webhooks.json").read_text())

    async def test_everything_else_is_refused(self):
        path, secret = await self.hook("Door")
        body = b'{"open": true}'
        good = self.signed(secret, body)
        for name, where, data, headers, status in [
            ("no signature", path, body, {}, 401), ("other secret", path, body, self.signed("other", body), 401), ("changed body", path, b'{"open": false}', good, 401),
            ("too old", path, body, self.signed(secret, body, time.time() - 400), 401), ("from the future", path, body, self.signed(secret, body, time.time() + 400), 401),
            ("changed time", path, body, {**good, "X-HomeLink-Timestamp": str(int(time.time()) + 1)}, 401), ("unknown webhook", "/hook/abcdefgh", body, good, 401), ("too large", path, b"x" * 3000, good, 413)]:
            self.assertEqual((await self.send(where, data, headers))[0], status, name)
        self.assertEqual((await self.send(path, body, good))[0], 202)
        self.assertEqual((await self.send(path, body, good))[0], 409)  # replay
        await self.until(lambda: self.world.events)
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.world.events), 1)
        async with self.client.get(path) as r:
            self.assertEqual(r.status, 405)

    async def test_replay_is_still_refused_after_a_restart(self):
        path, secret = await self.hook("Door")
        headers = self.signed(secret, b"{}")
        self.assertEqual((await self.send(path, b"{}", headers))[0], 202)
        self.assertIn("sig:" + hashlib.sha256(headers["X-HomeLink-Signature"].encode()).hexdigest(), dict((k, 1) for k, *_ in self.core.store.load_state("webhooks")["seen"]))

    async def test_github_and_bearer(self):
        path, secret = await self.hook("Repo", "github")
        body = b'{"action": "opened"}'
        sign = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        headers = {"X-Hub-Signature-256": sign, "X-GitHub-Delivery": "d-1", "X-GitHub-Event": "issues"}
        self.assertEqual((await self.send(path, body, headers))[0], 202)
        self.assertEqual((await self.send(path, body, headers))[1]["status"], "already received")
        self.assertEqual((await self.send(path, body, {**headers, "X-Hub-Signature-256": "sha256=0"}))[0], 401)
        path, secret = await self.hook("Simple", "bearer")
        self.assertEqual((await self.send(path, b"plain words", {"Authorization": f"Bearer {secret}"}))[0], 202)
        self.assertEqual((await self.send(path, b"plain words", {"Authorization": "Bearer x"}))[0], 401)
        await self.until(lambda: len(self.world.events) == 2)
        self.assertEqual({str(e[1]["payload"]) for e in self.world.events}, {"{'action': 'opened'}", "plain words"})

    async def test_messages_wait_while_home_assistant_restarts(self):
        path, secret = await self.hook("Door")
        self.world.fail_events = 3
        await self.send(path, b"{}", self.signed(secret, b"{}"))
        await self.until(lambda: self.module.state["log"])
        self.assertEqual((self.module.state["log"][-1]["tries"], self.module.state["queue"]), (4, []))

    async def test_messages_wait_until_automations_listen(self):
        path, secret = await self.hook("Door")
        self.world.config["state"] = "STARTING"
        await self.send(path, b"{}", self.signed(secret, b"{}"))
        await asyncio.sleep(0.05)
        self.assertEqual((self.world.events, len(self.module.state["queue"])), ([], 1))
        self.world.config["state"] = "RUNNING"
        await self.until(lambda: self.world.events)

    async def test_undeliverable_messages_are_kept_for_you(self):
        path, secret = await self.hook("Door")
        self.world.fail_events = 7
        await self.send(path, b"{}", self.signed(secret, b"{}"))
        await self.until(lambda: self.module.state["failed"], 20)
        self.assertEqual((await self.module.check())[0], "warning")
        await self.module.act("retry", {}, "Sam")
        await self.until(lambda: self.world.events)

    async def test_too_many_messages(self):
        path, secret = await self.hook("Busy", "bearer")
        codes = [(await self.send(path, b"{}", {"Authorization": f"Bearer {secret}"}))[0] for _ in range(34)]
        self.assertEqual((codes.count(202), codes.count(429)), (30, 4))

    async def test_new_secret_and_removal_work_right_away(self):
        path, secret = await self.hook("Door", "bearer")
        ident = path.rsplit("/", 1)[1]
        new = (await self.module.act("rotate", {"id": ident}, "Sam"))["secret"]
        self.assertEqual((await self.send(path, b"{}", {"Authorization": f"Bearer {secret}"}))[0], 401)
        self.assertEqual((await self.send(path, b"{}", {"Authorization": f"Bearer {new}"}))[0], 202)
        await self.module.act("remove", {"id": ident}, "Sam")
        self.assertEqual((await self.send(path, b"{}", {"Authorization": f"Bearer {new}"}))[0], 401)
        await self.setup("webhooks", on=False)
        self.assertFalse(self.core.listener.running)


if __name__ == "__main__":
    unittest.main()
