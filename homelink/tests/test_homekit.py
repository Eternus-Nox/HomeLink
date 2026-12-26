"""HomeKit bridges, against a stand-in for Home Assistant's own HomeKit setup."""
from __future__ import annotations

import unittest
import unittest.mock
from typing import Any

from hl.modules.homekit import FULL, spread
from hl.util import HLError

from .helpers import Case


class FakeHomeKit:
    """The setup pages of Home Assistant's HomeKit integration, as far as HomeLink uses them."""

    def __init__(self, world: Any) -> None:
        self.world, self.data, self.flows, self.n = world, {}, {}, 0
        self.fail_at = 0          # the options of this bridge are refused
        self.climate_page = True
        self.log: list[str] = []
        self.starting: dict[str, int] = {}      # how many looks until a bridge has started
        self.no_demo = False
        self.lose = 0                           # the bridge loses a device this many times
        world.entries["homekit"] = []
        world.extra = self.answer

    def add(self, title: str, shares: set[str], mode: str = "bridge", paired: bool = True, state: str = "loaded") -> str:
        self.n += 1
        ident = f"e{self.n}"
        self.world.entries["homekit"].append({"entry_id": ident, "title": title, "state": state, "source": "user"})
        self.data[ident] = {"mode": mode, "filter": {"include_domains": [], "include_entities": sorted(shares), "exclude_entities": []}, "paired": paired}
        return ident

    def shares(self, ident: str) -> set[str]:
        f = self.data[ident]["filter"]
        every = {s["entity_id"] for s in self.world.states}
        return {e for e in every if (e in f["include_entities"] or e.split(".")[0] in f["include_domains"]) and e not in f["exclude_entities"] and not e.startswith("lock.")}

    def entry(self, ident: str) -> dict[str, Any]:
        return next(e for e in self.world.entries["homekit"] if e["entry_id"] == ident)

    def answer(self, method: str, path: str, body: Any) -> Any:
        base = "/config/config_entries"
        if method == "WS":
            if path == "config_entries/update":
                self.entry(body["entry_id"])["title"] = body["title"]
                return {"ok": True}
            if path == "config_entries/disable":
                entry = self.entry(body["entry_id"])
                assert not self.starting.get(entry["entry_id"]), "a bridge that is still starting can't be stopped"
                entry.update(disabled_by=body["disabled_by"], state="not_loaded" if body["disabled_by"] else "loaded")
                self.starting[entry["entry_id"]] = 0 if body["disabled_by"] else 2
                return {"require_restart": False}
            return None
        if path.startswith("/diagnostics/config_entry/"):
            ident = path.rsplit("/", 1)[1]
            if self.data[ident].get("silent"):
                return 500, {}
            if self.starting.get(ident):
                self.starting[ident] -= 1
                return 200, {"data": {"status": 3, "config-entry": {"data": {"port": 1}, "options": {"mode": self.data[ident]["mode"]}}}}
            found = {str(i + 2): {"entity_id": e, "name": e} for i, e in enumerate(sorted(self.shares(ident)))}
            if self.lose and self.data[ident]["mode"] == "bridge":
                self.lose -= 1
                found.pop("2", None)
            what = {"bridge": found} if self.data[ident]["mode"] == "bridge" else {"accessory": found.get("2", {"entity_id": None})}
            return 200, {"data": {"status": 1, "config-entry": {"data": {"port": 1}, "options": {"mode": self.data[ident]["mode"]}}, **what, "client_properties": {"x": {}} if self.data[ident]["paired"] else {}}}
        if path == f"{base}/flow":
            return 200, {"type": "form", "step_id": "user", "flow_id": "f"}
        if path == f"{base}/flow/f":
            if body:
                if "demo" in body["include_domains"] and self.no_demo:
                    return 400, {"message": "User input malformed"}
                self.first = body["include_domains"]
                return 200, {"type": "form", "step_id": "pairing", "flow_id": "f"}
            self.log.append(f"made {','.join(self.first)}")
            ident = self.add(f"HASS Bridge {self.n}:{21064 + self.n}", set(), paired=False)
            self.data[ident]["filter"]["include_domains"] = self.first
            self.starting[ident] = 2
            return 200, {"type": "create_entry", "title": self.entry(ident)["title"], "result": self.entry(ident)}
        if path == f"{base}/options/flow":
            if self.fail_at == self.n:
                return 500, {"message": "boom"}
            self.flows["o"] = {"id": body["handler"]}
            return 200, {"type": "form", "step_id": "init", "flow_id": "o"}
        if path == f"{base}/options/flow/o":
            flow = self.flows["o"]
            assert self.entry(flow["id"]).get("disabled_by"), "changed while it was running"
            if "include_exclude_mode" in body:
                flow.update(body)
                return 200, {"type": "form", "step_id": body["include_exclude_mode"], "flow_id": "o"}
            if "entities" in body:
                kinds = {e.split(".")[0] for e in body["entities"]}
                known = {s["entity_id"] for s in self.world.states}
                assert set(body["entities"]) <= known, "Home Assistant refuses entities that don't exist"
                # the same rule as Home Assistant: a kind without chosen devices is shared as a whole
                flow["filter"] = ({"include_domains": sorted(set(flow["domains"]) - kinds), "include_entities": body["entities"], "exclude_entities": []} if flow["include_exclude_mode"] == "include"
                                  else {"include_domains": flow["domains"], "include_entities": [], "exclude_entities": body["entities"]})
                return 200, {"type": "form", "step_id": "climate" if "climate" in flow["domains"] else "bridged_device_triggers", "flow_id": "o"}
            assert body == {}, body
            self.data[flow["id"]]["filter"] = flow["filter"]
            return 200, {"type": "create_entry"}
        if path.startswith(f"{base}/entry/"):
            ident = path.split("/")[4]
            assert not self.starting.get(ident), "a bridge that is still starting can't be stopped"
            if path.endswith("/reload"):
                self.starting[ident] = 1
            if method == "DELETE":
                self.world.entries["homekit"].remove(self.entry(ident))
                self.log.append(f"deleted {ident}")
            return 200, {}
        return None


class SpreadTests(unittest.TestCase):
    def test_even_and_whole(self) -> None:
        groups = {"kitchen": [f"light.k{i}" for i in range(60)], "hall": [f"light.h{i}" for i in range(50)], "attic": [f"light.a{i}" for i in range(40)], "shed": ["light.s"]}
        parts = spread(groups, 2, False)
        self.assertEqual(sorted(sum(map(len, p.values())) for p in parts), [61, 90])
        self.assertEqual(sorted(g for p in parts for g in p), ["attic", "hall", "kitchen", "shed"])

    def test_a_room_that_is_too_big_is_cut_and_a_kind_never(self) -> None:
        groups = {"hall": [f"light.h{i:03}" for i in range(200)], "attic": ["light.a"]}
        parts = spread(groups, 2, False)
        self.assertTrue(all(sum(map(len, p.values())) <= FULL for p in parts))
        self.assertEqual(sorted(e for p in parts for items in p.values() for e in items), sorted(e for items in groups.values() for e in items))
        with self.assertRaises(HLError):
            spread(groups, 2, True)
        for count in range(1, 7):       # always all of them, once, and never too many
            many = {f"r{r}": [f"light.r{r}_{i}" for i in range((r * 37) % 61 + 1)] for r in range(5 * count)}
            total = sum(map(len, many.values()))
            if total <= count * FULL:
                parts = spread(many, count, False)
                items = [e for p in parts for group in p.values() for e in group]
                self.assertEqual((len(items), len(set(items))), (total, total))
                self.assertLessEqual(max(sum(map(len, p.values())) for p in parts), FULL)


class HomeKitTests(Case):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        quick = unittest.mock.patch("hl.modules.homekit.PAUSE", 0.01)
        quick.start()
        self.addCleanup(quick.stop)

    async def home(self, rooms: dict[str, int], kind: str = "light") -> Any:
        self.kit = FakeHomeKit(self.world)
        self.world.areas = [{"area_id": r, "name": r.title()} for r in rooms if r]
        self.world.registry["config/device_registry/list"] = [{"id": f"d-{r}", "area_id": r} for r in rooms if r]
        self.world.states, entities = [], self.world.registry["config/entity_registry/list"]
        for room, count in rooms.items():
            for i in range(count):
                ident = f"{kind}.{room or 'none'}_{i}"
                self.world.states.append({"entity_id": ident, "state": "on"})
                # half of them have a room of their own, the others through their device
                entities.append({"entity_id": ident, "area_id": room if i % 2 and room else None, "device_id": f"d-{room}" if room else None, "hidden_by": None, "entity_category": None})
        return await self.setup("homekit")

    def ask(self, **more: Any) -> dict[str, Any]:
        return {"count": 1, "domains": "light", "split": "rooms", "skip": True, **more}

    def bridges(self) -> dict[str, set[str]]:
        return {e["title"]: self.kit.shares(e["entry_id"]) for e in self.world.entries["homekit"]}

    async def test_six_bridges_by_room(self) -> None:
        module = await self.home({f"room{i}": 60 for i in range(12)})
        self.assertEqual((await module.check())[0], "needs_setup")
        text = await module.preview("create", self.ask(count=6), "Sam")
        self.assertIn("Add 6 bridges", text)
        self.assertEqual(text.count("120 devices"), 6)
        self.assertIn("6 bridges added", await module.act("create", self.ask(count=6), "Sam"))
        made = self.bridges()
        self.assertEqual([len(x) for x in made.values()], [120] * 6)
        self.assertEqual(len(set().union(*made.values())), 720)       # everything, and nothing twice
        for title, items in made.items():                              # rooms stay whole, and the name says which
            rooms = {e.split(".")[1].rsplit("_", 1)[0] for e in items}
            self.assertEqual(len(rooms), 2)
            self.assertTrue(all(r.title() in title for r in rooms), title)
        self.assertEqual(await module.check(), ("ok", "6 bridges running"))
        with self.assertRaisesRegex(HLError, "already have 6"):
            await module.preview("create", self.ask(), "Sam")

    async def test_the_most_counts_what_is_there(self) -> None:
        module = await self.home({"hall": 5, "attic": 5})
        self.kit.add("HASS Bridge:21064", {"light.hall_0"})
        self.kit.add("HASS Bridge KN:21067", {"light.hall_1"})
        self.kit.add("TV:21070", {"media_player.tv"}, "accessory")     # doesn't count
        with self.assertRaisesRegex(HLError, "add 4 more"):
            await module.preview("create", self.ask(count=5), "Sam")
        text = await module.preview("create", self.ask(count=4), "Sam")
        self.assertIn("only 2 rooms", text)
        self.assertIn("2 devices in Apple Home already stay", text)
        await module.act("create", self.ask(count=4), "Sam")
        new = {t: s for t, s in self.bridges().items() if t.startswith("HASS Bridge 3") or t.startswith("HASS Bridge 4")}
        self.assertEqual(sorted(map(len, new.values())), [3, 5])
        self.assertNotIn("light.hall_0", set().union(*new.values()))
        self.assertEqual(await module.check(), ("ok", "4 bridges running, and 1 device with a connection of its own"))
        details = await module.details()
        self.assertEqual(details["tables"][0]["title"], "Bridges (4 of 6)")
        self.assertEqual(details["tables"][1]["rows"][0]["cells"], ["TV:21070", "Yes", "Running"])
        self.assertTrue(any("Every bridge has its own code" in n for n in details["notes"]))

    async def test_one_bridge_picks_up_new_devices(self) -> None:
        module = await self.home({"hall": 3})
        self.kit.add("Old", {"light.hall_1"})
        self.assertIn("by themselves", await module.preview("create", self.ask(), "Sam"))
        await module.act("create", self.ask(), "Sam")
        self.world.states.append({"entity_id": "light.later", "state": "on"})
        self.assertEqual(self.bridges()["HASS Bridge 1: light"], {"light.hall_0", "light.hall_2", "light.later"})
        with self.assertRaisesRegex(HLError, "by themselves"):
            await module.preview("add_new", {}, "Sam")

    async def test_split_by_kind(self) -> None:
        module = await self.home({"hall": 100})
        self.world.states += [{"entity_id": f"switch.s{i}", "state": "on"} for i in range(70)] + [{"entity_id": f"climate.c{i}", "state": "heat"} for i in range(5)] + [{"entity_id": "lock.front", "state": "locked"}]
        ask = self.ask(count=2, domains="light, switch climate, lock", split="kinds")
        text = await module.preview("create", ask, "Sam")
        for words in ("1 lock gets a connection of its own", "anyone in your Apple Home", "75 devices: switch, climate"):
            self.assertIn(words, text)
        await module.act("create", ask, "Sam")
        self.assertEqual(sorted(map(len, self.bridges().values())), [75, 100])
        self.assertEqual(self.kit.log, ["made demo,lock", "made demo"])      # starts empty, and asks for the lock once
        self.kit.no_demo = True
        self.world.states.append({"entity_id": "fan.a", "state": "on"})
        await module.act("create", self.ask(domains="fan"), "Sam")
        self.assertEqual(self.kit.log[-1], "made fan")
        self.world.states += [{"entity_id": f"light.more{i}", "state": "on"} for i in range(80)]
        with self.assertRaisesRegex(HLError, "Split by room"):
            await module.preview("create", self.ask(count=2, split="kinds", skip=False), "Sam")

    async def test_too_many_devices(self) -> None:
        module = await self.home({f"room{i}": 50 for i in range(10)})
        with self.assertRaisesRegex(HLError, "500 devices, and a bridge holds 149. Choose 4 bridges"):
            await module.act("create", self.ask(count=2), "Sam")
        self.assertEqual(self.world.entries["homekit"], [])
        module = self.core.module("homekit")
        self.world.areas = []       # one huge place without rooms is cut up
        for e in self.world.registry["config/entity_registry/list"]:
            e.update(area_id=None, device_id=None)
        await module.act("create", self.ask(count=4), "Sam")
        self.assertEqual(sum(map(len, self.bridges().values())), 500)
        self.assertLessEqual(max(map(len, self.bridges().values())), FULL)

    async def test_hidden_and_diagnostic_things_stay_out(self) -> None:
        module = await self.home({"hall": 4})
        self.world.registry["config/entity_registry/list"][0]["hidden_by"] = "user"
        self.world.registry["config/entity_registry/list"][1]["entity_category"] = "diagnostic"
        self.assertIn("2 devices: light", await module.preview("create", self.ask(), "Sam"))

    async def test_new_devices_go_to_their_room(self) -> None:
        module = await self.home({"hall": 4, "attic": 3})
        await module.act("create", self.ask(count=2), "Sam")
        for ident, area in (("light.new_hall", "hall"), ("light.new_attic", "attic"), ("light.nowhere", None), ("switch.other", "hall")):
            self.world.states.append({"entity_id": ident, "state": "on"})
            self.world.registry["config/entity_registry/list"].append({"entity_id": ident, "area_id": area, "device_id": None, "hidden_by": None, "entity_category": None})
        self.assertTrue(any("3 new devices aren't" in n for n in (await module.details())["notes"]))
        self.assertIn("light.new_attic", await module.preview("add_new", {}, "Sam"))
        self.world.states = [s for s in self.world.states if s["entity_id"] != "light.hall_0"]      # gone since
        self.assertIn("Added 3 devices", await module.act("add_new", {}, "Sam"))
        by_room = {t.split(": ")[1]: s for t, s in self.bridges().items()}
        self.assertIn("light.new_hall", by_room["Hall"])
        self.assertIn("light.new_attic", by_room["Attic"])
        self.assertEqual(sum("light.nowhere" in s for s in by_room.values()), 1)
        self.assertFalse(any("switch.other" in s for s in by_room.values()))

    async def test_a_failure_halfway_leaves_no_half_bridge(self) -> None:
        module = await self.home({"hall": 4, "attic": 3, "shed": 2})
        self.kit.fail_at = 2
        with self.assertRaisesRegex(HLError, "1 of 3 bridges are ready"):
            await module.act("create", self.ask(count=3), "Sam")
        self.assertEqual((len(self.bridges()), self.kit.log[-1], list(module.state["rooms"])), (1, "deleted e2", ["e1"]))
        self.kit.fail_at = 0            # pressing it again makes the rest
        await module.act("create", self.ask(count=2), "Sam")
        self.assertEqual(sorted(map(len, self.bridges().values())), [2, 3, 4])

    async def test_a_bridge_with_the_wrong_devices_is_noticed(self) -> None:
        module = await self.home({"hall": 4})
        self.kit.lose = 1               # right after a restart
        await module.act("create", self.ask(), "Sam")
        self.assertEqual(len(self.bridges()), 1)
        self.kit.lose = 99              # and when it stays wrong
        self.world.states += [{"entity_id": f"switch.s{i}", "state": "on"} for i in range(4)]
        with self.assertRaisesRegex(HLError, "has 3 devices and should have 4"):
            await module.act("create", self.ask(domains="switch"), "Sam")
        self.assertEqual(len(self.bridges()), 1)

    async def test_waits_for_a_bridge_that_starts_and_not_forever(self) -> None:
        module = await self.home({"hall": 4})
        ident = self.kit.add("Slow", {"light.hall_0"})
        self.kit.starting[ident] = 3
        self.assertEqual((await module.details())["tables"][0]["rows"][0]["cells"][3], "Starting")
        self.assertIn("3 devices: light", await module.preview("create", self.ask(), "Sam"))
        self.kit.starting[ident] = 10**6
        with unittest.mock.patch("hl.modules.homekit.PATIENCE", 0.3), self.assertRaisesRegex(HLError, "“Slow” doesn't start"):
            await module.act("delete", {"id": ident}, "Sam")
        self.world.config["state"], self.core.ha._ran = "STARTING", -1e9
        with self.assertRaisesRegex(HLError, "still starting"):
            await module.act("reload", {"id": ident}, "Sam")

    async def test_delete_and_restart(self) -> None:
        module = await self.home({"hall": 4, "attic": 3})
        await module.act("create", self.ask(count=2), "Sam")
        self.assertIn("Apple Home loses its 4 devices", await module.preview("delete", {"id": "e1"}, "Sam"))
        self.assertIn("can't be undone", await module.preview("delete", {"id": "e1"}, "Sam"))
        await module.act("delete", {"id": "e1"}, "Sam")
        self.assertEqual((list(self.bridges()), list(module.state["rooms"])), (["HASS Bridge 1: Attic"], ["e2"]))
        await module.act("reload", {"id": "e2"}, "Sam")
        for action in ("delete", "reload"):
            with self.assertRaisesRegex(HLError, "doesn't exist"):
                await module.act(action, {"id": "../../x"}, "Sam")
        self.assertTrue(next(a for a in module.actions if a.id == "delete").danger)

    async def test_wrong_input_and_blind_spots(self) -> None:
        module = await self.home({"hall": 2})
        for bad in ("", "camera", "light; rm"):
            with self.assertRaises(HLError):
                await module.preview("create", self.ask(domains=bad), "Sam")
        with self.assertRaisesRegex(HLError, "no devices of these kinds"):
            await module.preview("create", self.ask(domains="fan"), "Sam")
        ident = self.kit.add("Quiet", {"light.hall_0", "light.hall_1"})
        with self.assertRaisesRegex(HLError, "all in Apple Home already"):
            await module.preview("create", self.ask(), "Sam")
        self.kit.data[ident]["silent"] = True      # can't look inside: say so, and never double things silently
        with self.assertRaisesRegex(HLError, "can't see what “Quiet” shares"):
            await module.preview("create", self.ask(), "Sam")
        self.assertIn("2 devices: light", await module.preview("create", self.ask(skip=False), "Sam"))
        self.assertEqual((await module.details())["tables"][0]["rows"][0]["cells"][1:3], ["Can't tell", "Can't tell"])

    async def test_a_full_bridge_and_a_broken_one_are_shown(self) -> None:
        module = await self.home({"hall": 200})
        self.kit.add("Big", {f"light.hall_{i}" for i in range(FULL)})
        self.assertEqual((await module.check())[0], "warning")
        self.kit.add("Broken", set(), state="setup_error")
        self.assertEqual(await module.check(), ("error", "Not running: Broken"))
        steps = {s["name"]: s["ok"] for s in await module.test()}
        self.assertEqual((steps["Big"], steps["Broken"], steps["Big in Apple Home"]), (True, False, True))
