"""Settings, secrets, redaction, address rules and the record."""
import asyncio
import json
import socket
import stat
import unittest
from pathlib import Path
from unittest import mock

from aiohttp import web

from hl.net import LOCAL, PUBLIC, Blocked, Guard, Http
from hl.store import SCHEMA, Store, migrate
from hl.util import HLError, read_json, redact, redact_text, split_host_port, valid_hostname, write_json

from .helpers import Case


class Redaction(unittest.TestCase):
    def test_secrets_disappear_from_text(self):
        for text, bad in [("Authorization: Bearer abcdef123456", "abcdef123456"), ("token=supersecret&x=1", "supersecret"), ("http://me:pa55@host/x", "pa55"),
                          ('{"password": "hunter22"}', "hunter22"), ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIi.abc", "eyJzdWIi"), ("Setup code 123-45-678", "123-45-678")]:
            self.assertNotIn(bad, redact_text(text))

    def test_known_secrets_and_nested_keys(self):
        out = json.dumps(redact({"a": {"api_key": "k1k1k1"}, "b": ["the value zebra-9 here"], "saved": {"token": True}}, ("zebra-9",)))
        self.assertNotIn("k1k1k1", out)
        self.assertNotIn("zebra-9", out)
        self.assertIn("true", out)


class Names(unittest.TestCase):
    def test_hostnames(self):
        self.assertEqual(valid_hostname("HA.Example.com."), "ha.example.com")
        self.assertEqual(valid_hostname("bücher.example"), "xn--bcher-kva.example")
        for bad in ("", "localhost", "-a.com", "a..com", "a b.com", "http://a.com", "1.2.3.4", "a.com/x", "x" * 64 + ".com", "a.com\nb"):
            with self.assertRaises(HLError, msg=bad):
                valid_hostname(bad)

    def test_host_and_port(self):
        self.assertEqual(split_host_port("core-piper:10200"), ("core-piper", 10200))
        self.assertEqual(split_host_port("[fd00::1]:80"), ("fd00::1", 80))
        for bad in ("host", "host:0", "host:99999", "host:x", ":80"):
            with self.assertRaises(HLError, msg=bad):
                split_host_port(bad)


class AddressRules(unittest.TestCase):
    def test_what_may_be_contacted(self):
        guard = Guard()
        for address, public, local in [
            ("8.8.8.8", True, True), ("192.168.1.5", False, True), ("10.0.0.1", False, True), ("100.100.1.1", False, True), ("172.30.33.5", False, True), ("fd12::1", False, True),
            ("127.0.0.1", False, False), ("::1", False, False), ("169.254.169.254", False, False), ("172.30.32.2", False, False), ("172.30.32.1", False, False), ("0.0.0.0", False, False),
            ("::ffff:127.0.0.1", False, False), ("::ffff:169.254.169.254", False, False), ("64:ff9b::a9fe:a9fe", False, False), ("2002:7f00:1::", False, False), ("fe80::1%eth0", False, False),
            ("224.0.0.1", False, False), ("fd00:ec2::254", False, False), ("::ffff:192.168.1.5", False, True)]:
            self.assertEqual((guard.allowed(address, PUBLIC), guard.allowed(address, LOCAL)), (public, local), address)

    def test_urls_that_are_refused(self):
        http = Http(Guard())
        for url in ("http://supervisor/core/api", "http://localhost:8123", "http://127.0.0.1", "http://169.254.169.254/latest", "http://[::1]/", "file:///etc/passwd", "ftp://a.com",
                    "http://user:pw@192.168.1.2/", "http://hassio/", "http://metadata.google.internal/"):
            with self.assertRaises(HLError, msg=url):
                http.check_url(url, LOCAL)
        with self.assertRaises(Blocked):
            http.check_url("http://192.168.1.2", PUBLIC)


class Connections(Case):
    async def test_name_that_points_inside_is_blocked_at_connection_time(self):
        """DNS rebinding: the address that is checked is the address that is used."""
        http = Http(Guard())
        loop = asyncio.get_running_loop()
        inside = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 80))]
        with mock.patch.object(loop, "getaddrinfo", mock.AsyncMock(return_value=inside)):
            with self.assertRaisesRegex(HLError, "not allowed"):
                await http.request("GET", "http://innocent.example.com/", policy=LOCAL)
            with self.assertRaisesRegex(HLError, "not allowed"):
                await http.connect("innocent.example.com", 80)
        await http.close()

    async def test_redirects_are_checked_again_and_lose_the_password(self):
        seen = []

        async def go(request):
            return web.Response(status=302, headers={"Location": request.query["to"]})

        async def end(request):
            seen.append(request.headers.get("Authorization"))
            return web.Response(text="end")
        app = web.Application()
        app.router.add_get("/go", go)
        app.router.add_get("/end", end)
        one, two = await self.host(app), await self.host(self._copy(end))
        http = Http(Guard(["127.0.0.0/8"]))
        auth = {"Authorization": "Bearer abc"}
        await http.request("GET", f"http://127.0.0.1:{one}/go?to=/end", redirects=1, headers=auth)
        await http.request("GET", f"http://127.0.0.1:{one}/go?to=http://127.0.0.1:{two}/end", redirects=1, headers=auth)
        self.assertEqual(seen, ["Bearer abc", None])
        with self.assertRaises(Blocked):
            await http.request("GET", f"http://127.0.0.1:{one}/go?to=http://169.254.169.254/", redirects=1)
        self.assertEqual((await http.request("GET", f"http://127.0.0.1:{one}/go?to=/end")).status, 302)
        with self.assertRaisesRegex(HLError, "too many"):
            await http.request("GET", f"http://127.0.0.1:{one}/go?to=/go?to=/go", redirects=1)
        await http.close()

    @staticmethod
    def _copy(handler):
        app = web.Application()
        app.router.add_get("/end", handler)
        return app

    async def test_size_and_time_limits(self):
        async def big(_request):
            return web.Response(body=b"x" * 50_000)

        async def slow(_request):
            await asyncio.sleep(3)
        app = web.Application()
        app.router.add_get("/big", big)
        app.router.add_get("/slow", slow)
        port, http = await self.host(app), Http(Guard(["127.0.0.0/8"]))
        with self.assertRaisesRegex(HLError, "more data"):
            await http.request("GET", f"http://127.0.0.1:{port}/big", max_bytes=1000)
        with self.assertRaisesRegex(HLError, "didn't answer"):
            await http.request("GET", f"http://127.0.0.1:{port}/slow", timeout=0.2)
        await http.close()


class Storage(Case):
    async def test_settings_survive_a_restart_and_files_are_private(self):
        await self.setup("ollama", {"url": "http://192.168.1.50:11434/"}, {"api_key": "sk-very-secret"}, on=False)
        again = Store(self.core.store.root)
        self.assertEqual(again.config("ollama")["url"], "http://192.168.1.50:11434")
        self.assertEqual(again.secret("ollama", "api_key"), "sk-very-secret")
        for path in Path(self.core.store.root).rglob("*.json"):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, path)
        self.assertNotIn("sk-very-secret", (again.root / "settings.json").read_text())
        self.assertNotIn("sk-very-secret", (again.root / "audit.jsonl").read_text())

    async def test_damaged_file_is_kept_and_does_not_stop_homelink(self):
        path = self.core.store.root / "settings.json"
        path.write_text("{half")
        self.assertEqual(Store(self.core.store.root).settings, {"schema": SCHEMA, "modules": {}})
        self.assertEqual(path.with_suffix(".json.damaged").read_text(), "{half")

    async def test_a_failed_write_keeps_the_old_file(self):
        path = Path(self.temp.name) / "x.json"
        write_json(path, {"a": 1})
        with mock.patch("os.fsync", side_effect=OSError("disk full")), self.assertRaises(OSError):
            write_json(path, {"a": 2})
        self.assertEqual(read_json(path, None), {"a": 1})
        self.assertEqual([p.name for p in path.parent.glob(".x*")], [])

    async def test_settings_of_parts_that_are_gone(self):
        old = {"schema": 3, "modules": {"homekit": {"enabled": True, "config": {}}, "gpu": {"enabled": True, "config": {"expect": True}}, "companion": {"enabled": True, "config": {"outside_check": True}}, "webhooks": {"enabled": True, "config": {"max_kb": 32}}}}
        self.assertEqual(migrate(old)["modules"], {"webhooks": old["modules"]["webhooks"]})
        self.assertIn("homekit", old["modules"])
        await self.core.module("administration").act("import", {"text": json.dumps({"kind": "homelink-settings", "settings": old})}, "Sam")
        self.assertTrue(self.core.module("webhooks").running)
        self.assertEqual({"homekit", "gpu", "companion"} & set(self.core.modules), set())

    async def test_old_format_is_upgraded_and_newer_is_refused(self):
        root = Path(self.temp.name) / "old"
        write_json(root / "settings.json", {"modules": {"ollama": {"enabled": True, "url": "http://192.168.1.9:11434"}}})
        store = Store(root)
        self.assertTrue(store.enabled("ollama"))
        self.assertEqual(store.config("ollama"), {"url": "http://192.168.1.9:11434"})
        self.assertEqual(len(list((root / "history").glob("before-upgrade*"))), 1)
        # Before 0.10 the Tailscale card also watched the WireGuard app. Only what still means something is kept.
        for use, on in (("wireguard", False), ("tailscale", True), ("both", True)):
            write_json(root / "settings.json", {"schema": 2, "modules": {"vpn": {"enabled": True, "config": {"use": use, "home_networks": ["192.168.1.0/24"], "peers": ["NAS | 100.64.0.2:80"]}}, "voice": {"enabled": True, "config": {"language": "en"}}}})
            store = Store(root)
            self.assertEqual((store.enabled("vpn"), store.config("vpn"), store.enabled("voice")), (on, {"peers": ["NAS | 100.64.0.2:80"]}, True))
        write_json(root / "settings.json", {"schema": 99})
        with self.assertRaisesRegex(HLError, "newer"):
            Store(root)

    async def test_bad_settings_are_never_stored(self):
        for ident, values in [("ollama", {"url": "http://localhost:11434"}), ("ollama", {"nonsense": 1}), ("ollama", {"timeout": 1}), ("ollama", {"timeout": True}),
                              ("tunnel", {"hostname": "not a host"}), ("tunnel", {"protocol": "carrier pigeon"}), ("backups", {"time": "25:00"}), ("backups", {"location": "../etc"}),
                              ("backups", {"offsite_url": "http://cloud.example.com/dav"}), ("cameras", {"streams": ["rtsp://u:p@cam"]}), ("cameras", {"turn": "stun:x:1"}),
                              ("voice", {"stt_main": "http://x"}), ("voice", {"language": "../"}), ("vpn", {"peers": ["potato"]}), ("wireguard", {"home_networks": ["potato"]}), ("security", {"phone": "x; y"})]:
            with self.assertRaises(HLError, msg=(ident, values)):
                await self.core.configure(ident, values, {}, None, "Sam")
        self.assertEqual(self.core.store.settings["modules"], {})

    async def test_modules_that_are_off_start_nothing(self):
        await self.core.start()
        optional = [m for m in self.core.modules.values() if not m.always_on]
        self.assertEqual(len(optional), 13)
        for module in optional:
            self.assertEqual((module.running, len(module.tasks), module.health.state), (False, 0, "disabled"), module.id)
        self.assertFalse(self.core.listener.running)

    async def test_the_record_is_append_only_and_rotates(self):
        with mock.patch("hl.audit.MAX_BYTES", 2000):
            for number in range(40):
                self.core.audit.log("Sam", "test", f"n{number}", password="hidden-thing")
        self.assertTrue((self.core.store.root / "audit.jsonl.1").exists())
        self.assertNotIn("hidden-thing", json.dumps(self.core.audit.tail(100)))
        from hl.audit import Audit
        self.assertEqual(Audit(self.core.store.root, tuple).tail(1)[0]["target"], "n39")


class Alerts(Case):
    async def test_the_same_alert_comes_once_and_recovery_is_told(self):
        await self.core.start()
        module = self.core.module("vpn")
        module.health.state = "ok"
        for _ in range(5):  # hiccups that pass by themselves
            module.set_health("error", "Short hiccup")
            module.set_health("ok", "Fine")
        for _ in range(5):
            module.set_health("error", "It broke, token=abc123abc")
            module.set_health("starting", "Trying")
        module.set_health("error", "It broke, token=abc123abc")
        await self.until(lambda: any(s[1]["title"].startswith("Tailscale") for s in self.world.services))
        module.set_health("ok", "Fine")
        await self.until(lambda: len([s for s in self.world.services if s[1]["title"].startswith("Tailscale")]) >= 2)
        await asyncio.sleep(0.05)
        sent = [s[1] for s in self.world.services if s[1]["title"].startswith("Tailscale")]
        self.assertEqual([s["title"] for s in sent], ["Tailscale needs attention", "Tailscale works again"])
        self.assertNotIn("abc123abc", json.dumps(sent))


if __name__ == "__main__":
    unittest.main()
