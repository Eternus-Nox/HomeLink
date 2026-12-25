"""The TURN server, with the real program from this package. The lab adds real browsers and cameras."""
import json
import os
import re
import subprocess
import unittest

from hl import stun
from hl.net import LOCAL
from hl.util import HLError

from .helpers import TURN, Case


class TurnTests(Case):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.module, self.cameras = self.core.module("turn"), self.core.module("cameras")
        self.port = int(os.environ["HL_TURN_PORT"])

    async def on(self, **values):
        self.world.ports.update({"3478/udp": self.port, "3478/tcp": self.port})
        await self.setup("turn", {"host": "home.example.com", "port": self.port, **values})
        await self.until(lambda: self.module.health.state != "starting" and self.module.status)
        return self.module

    async def ask(self, user, password):
        return await stun.probe(self.core.guard, f"turn:127.0.0.1:{self.port}", LOCAL, user, password)

    async def test_first_steps(self):
        await self.setup("turn")
        self.assertEqual((self.module.health.state, "public address" in self.module.health.message), ("needs_setup", True))
        await self.setup("wireguard", {"host": "me.duckdns.org"}, on=False)
        await self.setup("turn", {"port": self.port})  # the address of the WireGuard card is good enough
        await self.until(lambda: "Open port" in self.module.health.message)
        self.assertEqual((self.module.host, self.module.ice()), ("me.duckdns.org", []))
        self.assertIn("UDP and TCP", await self.module.preview("open_port", {}, "Sam"))
        await self.module.act("open_port", {}, "Sam")
        await self.until(lambda: self.world.restarts == 1)
        self.assertEqual(self.world.ports, {"8098/tcp": 8098, "10220/tcp": None, "51820/udp": None, "3478/udp": self.port, "3478/tcp": self.port})
        self.module.asked = -1e9
        await self.module.refresh()
        self.assertEqual((self.module.health.state, self.module.health.message, self.module.ready), ("ok", "Ready", True))
        self.world.ports["3478/tcp"] = None  # half open isn't open
        self.module.asked = -1e9
        await self.module.refresh()
        self.assertEqual((self.module.health.state, self.module.ready), ("needs_setup", False))
        await self.module.act("close_port", {}, "Sam")
        self.assertEqual((self.world.ports["3478/udp"], self.world.ports["8098/tcp"], self.world.refused), (None, 8098, []))

    async def test_passwords(self):
        await self.on()
        entry = self.module.ice()[0]
        self.assertIn("reserved a relay", await self.ask(entry["username"], entry["credential"]))
        self.assertIn("reserved a relay", await self.ask("homeassistant", self.module.secret("fixed")))
        until = int(entry["username"].split(":")[0])
        for user, password in ((entry["username"], "wrong"), (f"{until + 1}:homelink", entry["credential"]), ("homeassistant", "x"), ("root", self.module.secret("fixed")),
                               stun.short_lived("another secret"), stun.short_lived(self.module.secret("secret"), seconds=-10), stun.short_lived(self.module.secret("secret"), seconds=10**8)):
            with self.subTest(user), self.assertRaisesRegex(HLError, "refused the password"):
                await self.ask(user, password)
        with self.assertRaisesRegex(HLError, "wants a password"):
            await self.ask("", "")
        old = self.module.secret("fixed")
        await self.module.act("password", {}, "Sam")
        self.assertNotEqual(old, self.module.secret("fixed"))
        for user, password in (("homeassistant", old), (entry["username"], entry["credential"])):
            with self.assertRaisesRegex(HLError, "refused the password"):
                await self.ask(user, password)
        self.assertIn("reserved a relay", await self.ask("homeassistant", self.module.secret("fixed")))

    async def test_leads_only_to_cameras(self):
        await self.on(reach=["192.168.50.70"])
        self.assertEqual(self.module.peers, ["192.168.50.10", "192.168.50.70"])
        self.core.store.update("cameras", config={"vigilume": "http://192.168.50.60:8080", "go2rtc": "http://127.0.0.1:1984"})
        await self.until(lambda: "192.168.50.60" in self.module.peers)  # it follows your camera address by itself
        for bad in ("8.8.8.8", "172.30.32.2", "127.0.0.1.5", "nas", "::1", "0.0.0.0", "224.0.0.1", "169.254.1.1"):
            with self.subTest(bad), self.assertRaises(HLError):
                await self.setup("turn", {"reach": [bad]})
        self.assertTrue(self.module.running)

    async def test_cameras_use_it(self):
        await self.setup("cameras", {"go2rtc": "http://127.0.0.1:1", "streams": ["all"], "stun": ""})
        self.assertEqual(self.cameras.ice(), [])
        await self.on()
        servers = (await self.cameras.act("view", {"stream": "door"}, "Sam"))["ice"]
        self.assertEqual(servers[0]["urls"], [f"turn:home.example.com:{self.port}?transport=udp", f"turn:home.example.com:{self.port}?transport=tcp"])
        self.assertNotIn(self.module.secret("secret"), json.dumps(servers))
        self.module.program.proc.kill()
        await self.setup("turn", on=False)
        self.assertEqual(self.cameras.ice(), [])

    async def test_home_assistant(self):
        await self.on()
        self.assertIs(self.module.in_ha, False)
        got = await self.module.act("ha", {}, "Sam")
        self.assertEqual(got["text"], f'''web_rtc:
  ice_servers:
    - url: stun:home.example.com:{self.port}
    - url:
        - "turn:home.example.com:{self.port}?transport=udp"
        - "turn:home.example.com:{self.port}?transport=tcp"
      username: homeassistant
      credential: "{self.module.secret("fixed")}"''')
        self.world.ice = [{"urls": "stun:x"}, {"urls": [f"turn:home.example.com:{self.port}?transport=udp"], "username": "homeassistant", "credential": "y"}]
        await self.module.refresh()
        self.assertIs(self.module.in_ha, True)
        details = await self.module.details()
        self.assertIn(["Home Assistant's dashboards", "Use it"], details["facts"])
        shown = json.dumps(details) + "\n".join(self.core.log_lines) + json.dumps((await self.core.module("administration").act("export", {}, "Sam")))
        for key in ("secret", "fixed"):
            self.assertNotIn(self.module.secret(key), shown)

    async def test_connection_test(self):
        await self.on()
        self.module.machine = "127.0.0.1"
        self.module._look = self.nothing
        steps = {s["name"]: s for s in await self.core.run_test(self.module)}
        self.assertEqual({n: steps[n]["ok"] for n in ("TURN server", "Port in Home Assistant", "At home", "Strangers", "Public address")},
                         {"TURN server": True, "Port in Home Assistant": True, "At home": True, "Strangers": True, "Public address": False})

    async def nothing(self):
        return None

    async def test_program_dies(self):
        await self.on()
        old = self.module.program.proc
        old.kill()
        await self.until(lambda: self.module.program.running and self.module.program.proc is not old and self.module.status)
        self.assertIn("reserved a relay", await self.ask("homeassistant", self.module.secret("fixed")))
        proc = self.module.program.proc
        await self.setup("turn", on=False)
        self.assertIsNotNone(proc.returncode)

    async def test_port_taken(self):
        import socket
        with socket.socket() as other:
            other.bind(("0.0.0.0", self.port))
            other.listen()
            await self.setup("turn", {"host": "x.example.com"})
            self.assertEqual(self.module.health.state, "error")
            self.assertIn("already in use", self.module.health.message)

    async def test_ipv6_address_is_explained(self):
        await self.on(host="2001:db8::1")
        self.assertEqual(self.module.health.state, "error")
        self.assertIn("IPv4", self.module.health.message)


class Program(unittest.TestCase):
    def test_versions_and_checksums(self):
        result = subprocess.run(["sha256sum", "-c", "SHA256SUMS"], cwd=TURN.parent, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(len(re.findall(r"^[0-9a-f]{64}  homelink-turn-(?:amd64|arm64)$", (TURN.parent / "SHA256SUMS").read_text(), re.M)), 2)

    def test_rubbish(self):
        lines = ["", "x", "[]", "{}", '{"id":2,"op":"apply"}', '{"id":3,"op":"apply","port":99999,"secret":"x"}', '{"id":4,"op":"status"}']
        result = subprocess.run([str(TURN)], input="\n".join(lines) + "\n", capture_output=True, text=True, timeout=10)
        answers = {a["id"]: a for a in map(json.loads, result.stdout.splitlines())}
        self.assertTrue("error" in answers[2] and "error" in answers[3])
        self.assertEqual(answers[4]["open"], 0)


if __name__ == "__main__":
    unittest.main()
