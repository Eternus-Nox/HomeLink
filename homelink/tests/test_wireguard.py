"""WireGuard, with the real program from this package. Only the devices' traffic is made up here; the lab uses real devices."""
import asyncio
import base64
import ipaddress
import json
import re
import subprocess
import time
import unittest

from hl.modules import wireguard as wg
from hl.util import HLError

from .helpers import PROGRAM, Case


def read(text):
    out, part = {}, ""
    for line in text.splitlines():
        if line.startswith("["):
            part = line.strip("[]")
        elif line:
            key, _, value = line.partition(" = ")
            out[f"{part}.{key}"] = value
    return out


class WireGuard(Case):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.module = self.core.module("wireguard")

    async def on(self, **values):
        self.world.ports["51820/udp"] = values.get("port", 51820)
        await self.setup("wireguard", {"host": "home.example.com", **values})
        await self.until(lambda: self.module.health.state not in ("starting",))
        return self.module

    async def add(self, name="Phone", access="home"):
        return await self.module.act("add", {"name": name, "access": access}, "Sam")

    def pretend(self, device, endpoint="8.8.4.4:4000", received=500, age=5):
        real = self.module.wg.ask

        async def ask(op, **kw):
            answer = await real(op, **kw)
            if op == "status" and device["public"] in answer["peers"]:
                answer["peers"][device["public"]] = {"handshake": int(time.time()) - age, "received": received if isinstance(received, int) else received(), "sent": 9000, "endpoint": endpoint}
            return answer
        self.module.wg.ask = ask
        return real

    # setting up --------------------------------------------------------------------
    async def test_first_steps(self):
        await self.setup("wireguard")
        self.assertEqual((self.module.health.state, "public address" in self.module.health.message), ("needs_setup", True))
        await self.setup("wireguard", {"host": "https://Home.Example.com/"})
        self.assertEqual(self.module.cfg["host"], "home.example.com")
        await self.until(lambda: "Open port" in self.module.health.message)
        self.assertEqual(self.module.health.state, "needs_setup")
        self.assertIn("51820", await self.module.preview("open_port", {}, "Sam"))
        self.assertIn("restarts", await self.module.act("open_port", {}, "Sam"))
        await self.until(lambda: self.world.restarts == 1)
        self.assertEqual(self.world.ports, {"8098/tcp": 8098, "10220/tcp": None, "3478/udp": None, "3478/tcp": None, "51820/udp": 51820})  # the others stay as they were
        self.module.asked = -1e9
        await self.module.refresh()
        self.assertEqual(self.module.health.state, "ok")
        self.assertIn("Add device", self.module.health.message)
        await self.module.act("close_port", {}, "Sam")
        self.assertIsNone(self.world.ports["51820/udp"])
        self.assertEqual(self.world.refused, [])

    async def test_beside_the_wireguard_app(self):
        self.world.addons["a0d7b954_wireguard"] = {"state": "started", "version": "0.14.0", "network": {"51820/udp": 51820}}
        await self.setup("wireguard")
        self.assertEqual(self.module.cfg["port"], 51821)
        await self.setup("wireguard", {"port": 51820, "host": "me.duckdns.org"})
        await self.until(lambda: self.module.app)
        self.assertTrue(any("can uninstall that app" in n for n in (await self.module.details())["notes"]))
        with self.assertRaisesRegex(HLError, "already uses port 51820"):
            await self.module.preview("open_port", {}, "Sam")
        self.world.addons["a0d7b954_wireguard"]["state"] = "stopped"
        self.assertIn("51820", await self.module.preview("open_port", {}, "Sam"))
        self.module.asked = -1e9
        await self.module.refresh()
        self.assertFalse(any("uninstall" in n for n in (await self.module.details())["notes"]))

    async def test_port_in_settings_differs(self):
        await self.on()
        await self.setup("wireguard", {"port": 40000})
        await self.until(lambda: "51820 is open" in self.module.health.message)
        self.assertEqual(self.module.health.state, "needs_setup")

    async def test_settings(self):
        await self.on()
        for bad in ({"network": "8.8.8.0/24"}, {"network": "10.0.0.0/8"}, {"network": "10.1.0.0/30"}, {"network": "192.168.50.0/24"}, {"network": "172.30.32.0/24"}, {"network": "x"}, {"home_networks": ["8.8.8.0/24"]},
                    {"home_networks": ["127.0.0.0/8"]}, {"home_networks": ["172.30.0.0/16"]}, {"home_networks": ["0.0.0.0/0"]}, {"home_networks": ["10.0.0.0/8"]}, {"dns": "router"}, {"dns": "172.30.32.3"}, {"port": 80}, {"host": "a b"}, {"host": "x\ny"}):
            with self.subTest(bad), self.assertRaises(HLError):
                await self.setup("wireguard", bad)
        self.assertTrue(self.module.running)
        await self.setup("wireguard", {"host": "203.0.113.9:51820", "dns": "192.168.50.1", "home_networks": ["192.168.60.7/24"]})
        self.assertEqual((self.module.cfg["host"], self.module.cfg["home_networks"]), ("203.0.113.9", ["192.168.60.0/24"]))
        await self.setup("wireguard", {"host": "[2001:db8::1]"})
        self.assertEqual(self.module._endpoint(), "[2001:db8::1]:51820")

    # devices ---------------------------------------------------------------------------
    async def test_profile(self):
        await self.on()
        result = await self.add("Sam's iPhone 17 Pro Pro")
        text = result["file"]["text"]
        got = read(text)
        self.assertEqual(result["file"]["name"], "Sam-s-iPhone-17.conf")
        self.assertRegex(result["file"]["name"][:-5], r"^[A-Za-z0-9_=+.-]{1,15}$")
        self.assertEqual((got["Interface.Address"], got["Peer.Endpoint"], got["Peer.AllowedIPs"], got["Peer.PersistentKeepalive"]), ("10.66.0.2/32", "home.example.com:51820", "10.66.0.1/32, 192.168.50.0/24", "25"))
        self.assertNotIn("Interface.DNS", got)
        for key in ("Interface.PrivateKey", "Peer.PublicKey", "Peer.PresharedKey"):
            self.assertEqual(len(base64.b64decode(got[key])), 32)
        self.assertEqual(got["Peer.PublicKey"], self.module.state["public"])
        # The private key is nowhere, and no key is ever shown again.
        everything = "".join(p.read_text() for p in self.core.store.root.rglob("*.json*"))
        self.assertNotIn(got["Interface.PrivateKey"], everything)
        shown = json.dumps(await self.module.details()) + "\n".join(self.core.log_lines)
        for secret in (got["Peer.PresharedKey"], self.module.secret("server_key"), got["Interface.PrivateKey"]):
            self.assertNotIn(secret, shown)
        self.assertEqual({len(r) for r in result["qr"]}, {len(result["qr"])})
        self.assertEqual({c for r in result["qr"] for c in r}, {"0", "1"})

    async def test_access(self):
        await self.on()
        self.assertEqual(read((await self.add("A", "ha"))["file"]["text"])["Peer.AllowedIPs"], "10.66.0.1/32, 192.168.50.10/32")
        got = read((await self.add("B", "all"))["file"]["text"])
        self.assertEqual((got["Peer.AllowedIPs"], got["Interface.DNS"]), ("0.0.0.0/0, ::/0", "10.66.0.1"))
        v4, v6 = got["Interface.Address"].split(", ")
        self.assertEqual(v4, "10.66.0.3/32")
        self.assertTrue(ipaddress.ip_interface(v6).is_private)
        peers = {p["address"]: (p["networks"], p["internet"]) for p in self.module._peers()}
        self.assertEqual(peers, {"10.66.0.2": (["192.168.50.10/32"], False), "10.66.0.3": (["192.168.50.0/24"], True)})
        await self.setup("wireguard", {"dns": "192.168.50.1"})
        self.assertEqual(read((await self.add("C"))["file"]["text"])["Interface.DNS"], "10.66.0.1")

    async def test_names_and_room(self):
        await self.on(network="10.9.0.0/28")
        for bad in ("", "   ", "x" * 33):
            with self.assertRaises(HLError):
                await self.add(bad)
        await self.add("Phone")
        with self.assertRaisesRegex(HLError, "already"):
            await self.add("phone")
        self.assertEqual((await self.add("日本"))["file"]["name"], "homelink.conf")
        for n in range(11):
            await self.add(f"d{n}")
        with self.assertRaisesRegex(HLError, "no room"):
            await self.add("one more")
        numbers = [d["number"] for d in self.module.devices]
        self.assertEqual(numbers, list(range(2, 15)))
        await self.module.act("remove", {"id": self.module.devices[3]["id"]}, "Sam")
        await self.add("again")
        self.assertEqual(self.module.devices[-1]["number"], 5)

    async def test_new_profile_and_remove(self):
        await self.on()
        first = read((await self.add())["file"]["text"])
        await self.add("Laptop")
        device = self.module.devices[0]
        second = read((await self.module.act("profile", {"id": device["id"]}, "Sam"))["file"]["text"])
        self.assertNotEqual(first["Interface.PrivateKey"], second["Interface.PrivateKey"])
        self.assertEqual(first["Interface.Address"], second["Interface.Address"])
        self.assertEqual([d["name"] for d in self.module.devices], ["Phone", "Laptop"])
        self.assertEqual(set((await self.module.wg.ask("status"))["peers"]), {d["public"] for d in self.module.devices})
        self.assertNotIn(device["public"], (await self.module.wg.ask("status"))["peers"])
        self.assertIn("never works again", await self.module.preview("remove", {"id": device["id"]}, "Sam"))
        await self.module.act("remove", {"id": device["id"]}, "Sam")
        self.assertEqual(len((await self.module.wg.ask("status"))["peers"]), 1)
        self.assertEqual(self.module.secret(f"shared_{device['id']}"), "")
        for action in ("remove", "profile"):
            with self.assertRaisesRegex(HLError, "doesn't exist"):
                await self.module.act(action, {"id": device["id"]}, "Sam")

    async def test_failed_add_leaves_nothing(self):
        await self.on()
        await self.add()
        real, module = self.module._apply, self.module

        async def fail():
            raise HLError("no")
        module._apply = fail
        with self.assertRaises(HLError):
            await self.add("Laptop")
        with self.assertRaises(HLError):
            await module.act("profile", {"id": module.devices[0]["id"]}, "Sam")
        module._apply = real
        self.assertEqual([d["name"] for d in module.devices], ["Phone"])
        self.assertEqual(set((await module.wg.ask("status"))["peers"]), {module.devices[0]["public"]})
        self.assertEqual(len([k for k in self.core.store.secrets["wireguard"] if k.startswith("shared_")]), 1)

    async def test_everything_survives_a_restart(self):
        await self.on()
        await self.add()
        public, device = self.module.state["public"], dict(self.module.devices[0])
        await self.core.stop()
        self.core = self.make_core()
        self.module = self.core.module("wireguard")
        await self.core.start()
        self.assertEqual((self.module.state["public"], self.module.devices[0]["public"]), (public, device["public"]))
        self.assertIn(device["public"], (await self.module.wg.ask("status"))["peers"])

    async def test_changed_settings_ask_for_a_new_profile(self):
        await self.on()
        await self.add()
        await self.add("Laptop", "all")
        said = lambda d: next((n for n in d["notes"] if "settings have changed" in n), "")  # noqa: E731
        self.assertEqual(said(await self.module.details()), "")
        await self.setup("wireguard", {"home_networks": ["192.168.50.0/24", "192.168.70.0/24"]})
        self.assertIn("for Phone.", said(await self.module.details()))
        await self.setup("wireguard", {"host": "new.example.com"})
        self.assertIn("Phone, Laptop", said(await self.module.details()))
        await self.module.act("profile", {"id": self.module.devices[0]["id"]}, "Sam")
        self.assertIn("for Laptop.", said(await self.module.details()))

    # green and red ---------------------------------------------------------------------
    async def cells(self, n=0):
        return (await self.module.details())["tables"][0]["rows"][n]["cells"]

    async def test_green_and_red(self):
        await self.on()
        await self.add()
        await self.add("Laptop")
        device = self.module.devices[0]
        row = await self.cells()
        self.assertEqual((row[1], row[2], row[3]), ({"dot": "error", "text": "Not connected"}, "—", "Never"))
        real = self.pretend(device)
        await self.until(lambda: self.module.health.message == "1 of 2 devices connected")
        row = await self.cells()
        self.assertEqual(row[1:5], [{"dot": "ok", "text": "Connected"}, "Away (8.8.4.4)", "Now", "8.8 KB down, 500 B up"])
        self.assertEqual((await self.cells(1))[1]["dot"], "error")
        self.assertTrue(device.get("outside") or self.module.devices[0]["outside"])
        self.assertFalse(any("forward UDP" in n for n in (await self.module.details())["notes"]))
        self.assertEqual(self.module._peers()[0]["endpoint"], "8.8.4.4:4000")
        self.module.mapped, mapped = None, self.module.mapped
        self.assertEqual(self.module._peers()[0]["endpoint"], "")  # closed means closed
        self.module.mapped = mapped
        key = device["public"]
        self.module.seen[key] = (500, time.monotonic() - 71)  # it has been silent for more than a minute
        await self.until(lambda: self.module.health.message == "0 of 2 devices connected")
        row = await self.cells()
        self.assertEqual((row[1]["dot"], row[2], list(row[3])), ("error", "—", ["time"]))
        self.assertEqual(self.module.health.state, "ok")  # a phone that is out isn't a fault
        self.module.wg.ask = real
        self.pretend(device, "192.168.50.77:4000", received=lambda: int(time.monotonic() * 1000))
        await self.until(lambda: self.module.connected(self.module.devices[0]))
        self.assertEqual((await self.cells())[2], "At home (192.168.50.77)")
        self.module.wg.ask = real
        self.pretend(device, received=lambda: int(time.monotonic() * 1000), age=200)  # packets, but no valid keys any more
        await self.until(lambda: not self.module.connected(self.module.devices[0]))

    async def test_program_dies(self):
        await self.on()
        await self.add()
        old = self.module.wg.proc
        old.kill()
        await self.until(lambda: self.module.wg.running and self.module.wg.proc is not old)
        await self.until(lambda: self.module.devices[0]["public"] in self.module.status)

    async def test_program_missing(self):
        await self.on()
        self.module.wg.program = "/nowhere"
        self.module.wg.proc.kill()
        await self.until(lambda: self.module.health.state == "error")
        self.assertIn("missing", self.module.health.message)
        self.module.wg.program = str(PROGRAM)
        await self.until(lambda: self.module.health.state == "ok")

    async def test_supervisor_away(self):
        self.world.cards = []
        await self.on()
        await self.until(lambda: self.module.health.state == "warning")
        with self.assertRaisesRegex(HLError, "home network"):
            await self.add()
        self.assertEqual(self.module.devices, [])
        self.world.cards = [{"interface": "wlan0", "enabled": True, "ipv4": {"address": ["192.168.50.10/24", "bad"]}}, {"interface": "x", "enabled": True, "ipv4": None}]
        self.module.asked = -1e9
        await self.module.refresh()
        self.assertEqual(self.module.health.state, "ok")
        await self.add()

    async def test_overlap_found_later(self):
        self.world.cards = [{"primary": True, "ipv4": {"address": ["10.66.0.9/24"]}}]
        await self.on()
        await self.until(lambda: self.module.health.state == "error")
        self.assertIn("overlaps", self.module.health.message)

    async def test_connection_test(self):
        await self.on()
        steps = {s["name"]: s for s in await self.core.run_test(self.module)}
        self.assertEqual((steps["WireGuard"]["ok"], steps["Port in Home Assistant"]["ok"]), (True, True))
        self.assertIsNot(steps["At home"]["ok"], False)  # can't tell isn't a fault
        self.assertIs(steps["Public address"]["ok"], False)
        await self.setup("wireguard", {"host": "192.168.50.10"})
        steps = {s["name"]: s for s in await self.core.run_test(self.module)}
        self.assertIn("only works at home", steps["Public address"]["detail"])

    async def test_turned_off_means_gone(self):
        await self.on()
        await self.add()
        proc = self.module.wg.proc
        await self.setup("wireguard", on=False)
        self.assertIsNotNone(proc.returncode)
        self.assertEqual(len(self.module.devices), 1)

    async def test_settings_export_has_no_keys(self):
        await self.on()
        await self.add()
        text = json.dumps(await self.core.module("administration").act("export", {}, "Sam"))
        for value in self.core.store.secrets["wireguard"].values():
            self.assertNotIn(value, text)


class Program(unittest.TestCase):
    def test_versions_and_checksums(self):
        folder = PROGRAM.parent
        result = subprocess.run(["sha256sum", "-c", "SHA256SUMS"], cwd=folder, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(len(re.findall(r"^[0-9a-f]{64}  homelink-wireguard-(?:amd64|arm64)$", (folder / "SHA256SUMS").read_text(), re.M)), 2)

    def test_rubbish(self):
        lines = ["", "x", "[]", "{}", '{"id":2,"op":"apply"}', '{"id":3,"op":"status"}', '{"id":4,"op":"probe","endpoint":"127.0.0.1:1"}', '{"id":5,"op":"keys"}']
        result = subprocess.run([str(PROGRAM)], input="\n".join(lines) + "\n", capture_output=True, text=True, timeout=10)
        answers = {a["id"]: a for a in map(json.loads, result.stdout.splitlines())}
        self.assertIn("error", answers[2])
        self.assertEqual(answers[3]["peers"], {})
        self.assertEqual(len(base64.b64decode(answers[5]["private"])), 32)


if __name__ == "__main__":
    asyncio.run(unittest.main())
