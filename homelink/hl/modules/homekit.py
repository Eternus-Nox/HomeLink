"""Apple HomeKit: up to six of Home Assistant's own HomeKit bridges, with the devices shared out between them."""
from __future__ import annotations

import asyncio
import contextlib
import re
import time
from typing import TYPE_CHECKING, Any

from ..util import HLError
from .base import ERROR, OK, SETUP, WARNING, Action, Field, Module, attempt, step, table

if TYPE_CHECKING:
    from ..core import Core

KINDS = ("light", "switch", "climate", "cover", "fan", "lock", "sensor", "binary_sensor", "scene", "script", "input_boolean", "humidifier", "vacuum", "alarm_control_panel")
APART = {"lock"}     # Home Assistant gives each of these a connection of its own, next to the bridges
MOST = 6             # bridges
FULL = 149           # Apple's limit is 150, and the bridge itself is one of them
OPTIONS = "/config/config_entries/options/flow"
ENTRY = "/config/config_entries/entry"
RUNNING = 1          # what Home Assistant calls a bridge that has finished starting
PAUSE = 0.4          # between two looks
PATIENCE = 90        # seconds for a bridge to start


def plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def spread(groups: dict[str, list[str]], count: int, whole: bool) -> list[dict[str, list[str]]]:
    """Share groups out over at most count bridges, evenly. A group stays in one piece where that fits, or always."""
    bridges: list[dict[str, list[str]]] = [{} for _ in range(count)]
    size = lambda b: sum(map(len, b.values()))  # noqa: E731
    for name, items in sorted(groups.items(), key=lambda g: (-len(g[1]), g[0])):
        items = sorted(items)
        while items:
            best = min(bridges, key=size)
            free = FULL - size(best)
            if free <= 0 or (whole and free < len(items)):
                raise HLError("These kinds don't fit on that many bridges. Split by room instead.")
            best.setdefault(name, []).extend(items[:free])
            items = items[free:]
    return [b for b in bridges if b]


class HomeKit(Module):
    id, tab, name = "homekit", "homekit", "Apple HomeKit"
    about = "Sets up Home Assistant's own HomeKit bridges, up to 6, so your devices show up in the Apple Home app."
    rollback = "Delete the bridges in the list on this card. Their devices then leave the Apple Home app."
    check_every = 600
    actions = (
        Action("create", "Add bridges", (
            Field("count", "How many bridges", "int", 1, min=1, max=MOST, help=f"A bridge holds {FULL} devices. You can have {MOST} bridges."),
            Field("domains", "Kinds of devices to share", default="light, switch, climate", help=f"Choose from: {', '.join(KINDS)}"),
            Field("split", "With more than one bridge, split by", "select", "rooms", options=(("rooms", "Room"), ("kinds", "Kind of device"))),
            Field("skip", "Leave out devices that are in Apple Home already", "bool", True)), confirm=True),
        Action("add_new", "Add new devices", confirm=True, help="Puts devices you got later on the bridge of their room"),
        Action("reload", "Restart bridge", (Field("id", "Bridge"),), confirm=True, row=True),
        Action("delete", "Delete bridge", (Field("id", "Bridge"),), confirm=True, danger=True, row=True),
    )

    def __init__(self, core: Core) -> None:
        super().__init__(core)
        self._seen: tuple[float, list[dict[str, Any]]] = (-1e9, [])
        self._work = asyncio.Lock()

    def busy(self) -> str:
        return "HomeLink is still working on the bridges" if self._work.locked() else ""

    # what is there ------------------------------------------------------------------
    async def _bridges(self, fresh: bool = False) -> list[dict[str, Any]]:
        """Every HomeKit connection, with what it shares. Pairing codes are never read."""
        at, known = self._seen
        if not fresh and time.monotonic() - at < 30:
            return known
        entries = [e for e in await self.core.ha.entries("homekit") if e.get("source") != "ignore"]
        known = await asyncio.gather(*(self._one(e) for e in entries))
        self._seen = (time.monotonic(), known)
        return known

    async def _one(self, entry: dict[str, Any]) -> dict[str, Any]:
        found = {"id": entry["entry_id"], "title": str(entry["title"]), "state": entry.get("state"), "off": bool(entry.get("disabled_by")),
                 "reason": entry.get("reason"), "single": False, "starting": False, "shares": None, "paired": None}
        if entry.get("state") == "loaded":
            try:
                data = (await self.core.ha.rest("GET", f"/diagnostics/config_entry/{entry['entry_id']}"))["data"]
                options = {**data["config-entry"]["data"], **data["config-entry"]["options"]}
                found["single"] = options.get("mode") == "accessory"
                found["starting"] = data.get("status", RUNNING) != RUNNING
                if found["starting"]:
                    pass        # it doesn't know its devices yet
                elif "bridge" in data:
                    found["shares"] = {a["entity_id"] for a in data["bridge"].values() if a.get("entity_id")}
                elif "accessory" in data:
                    found["shares"] = {data["accessory"].get("entity_id")} - {None}
                if "client_properties" in data:
                    found["paired"] = bool(data["client_properties"])
            except (HLError, KeyError, TypeError, AttributeError) as err:
                self.log.info("Can't see what a HomeKit bridge shares (%s)", type(err).__name__)
        return found

    async def _settled(self, ident: str) -> dict[str, Any]:
        """Wait until a bridge has started. Home Assistant can't stop one that is still starting: the old one then keeps running."""
        end = time.monotonic() + PATIENCE
        while True:
            entry = next((e for e in await self.core.ha.entries("homekit") if e["entry_id"] == ident), None)
            if not entry:
                raise HLError("That bridge doesn't exist")
            bridge = await self._one(entry)
            if bridge["off"] or (bridge["state"] == "loaded" and not bridge["starting"]) or bridge["state"] in ("setup_error", "migration_error", "failed_unload"):
                return bridge
            if time.monotonic() > end:
                raise HLError(f"“{bridge['title']}” doesn't start. Look in Home Assistant's log.")
            await asyncio.sleep(PAUSE)

    async def _calm(self) -> list[dict[str, Any]]:
        """All bridges, after the ones that are starting have finished."""
        there = await self._bridges(True)
        if any(b["starting"] or b["state"] == "setup_in_progress" for b in there):
            for bridge in there:
                await self._settled(bridge["id"])
            there = await self._bridges(True)
        return there

    async def _devices(self, kinds: set[str]) -> tuple[dict[str, str], dict[str, str]]:
        """The entities a bridge would take, with their room, and the names of the rooms."""
        states = await self.core.ha.rest("GET", "/states")
        entities, devices, areas = await self.core.ha.ws(*({"type": f"config/{what}_registry/list"} for what in ("entity", "device", "area")))
        for answer in (entities, devices, areas):
            if isinstance(answer, HLError):
                raise answer
        home = {d["id"]: d.get("area_id") for d in devices}
        known = {e["entity_id"]: e for e in entities}
        out = {}
        for ident in (s["entity_id"] for s in states):
            entry = known.get(ident, {})
            if ident.split(".")[0] in kinds and not entry.get("hidden_by") and not entry.get("entity_category"):
                out[ident] = entry.get("area_id") or home.get(entry.get("device_id")) or ""
        return out, {a["area_id"]: a["name"] for a in areas}

    # the plan -----------------------------------------------------------------------
    def _kinds(self, text: Any) -> list[str]:
        chosen = list(dict.fromkeys(d for d in re.split(r"[,\s]+", str(text or "").lower()) if d))
        if not chosen:
            raise HLError(f"Choose from: {', '.join(KINDS)}")
        if bad := [d for d in chosen if d not in KINDS]:
            raise HLError(f"“{bad[0]}” can't be shared here")
        return chosen

    async def _plan(self, params: dict[str, Any]) -> dict[str, Any]:
        kinds, count, there = self._kinds(params["domains"]), params["count"], await self._calm()
        room_for = MOST - sum(not b["single"] for b in there)
        if room_for <= 0:
            raise HLError(f"You already have {MOST} bridges. Delete one first.")
        if count > room_for:
            raise HLError(f"You have {plural(MOST - room_for, 'bridge')} now, so you can add {room_for} more. {MOST} is the most.")
        unseen = [b["title"] for b in there if b["shares"] is None and not b["off"]]
        if params["skip"] and unseen:
            raise HLError(f"HomeLink can't see what “{unseen[0]}” shares, so it can't leave those devices out. Restart that bridge, or untick “Leave out devices”.")
        shared = {e for b in there for e in b["shares"] or ()} if params["skip"] else set()
        everything, rooms = await self._devices(set(kinds))
        apart = [e for e in everything if e.split(".")[0] in APART]
        wanted = {e: room for e, room in everything.items() if e not in shared and e not in apart}
        if not wanted:
            raise HLError("Those devices are all in Apple Home already" if everything and shared else "There are no devices of these kinds")
        if len(wanted) > count * FULL:
            need = -(-len(wanted) // FULL)
            raise HLError(f"That is {len(wanted)} devices, and a bridge holds {FULL}. " + (f"Choose {need} bridges." if need <= room_for else "Choose fewer kinds."))
        by_kind = count == 1 or params["split"] == "kinds"
        groups: dict[str, list[str]] = {}
        for ident, room in wanted.items():
            groups.setdefault(ident.split(".")[0] if by_kind else room, []).append(ident)
        if by_kind and (big := [k for k, items in groups.items() if len(items) > FULL]):
            raise HLError(f"There are {len(groups[big[0]])} devices of the kind “{big[0]}”, too many for one bridge. Split by room instead.")
        # A room bigger than a bridge is cut up, so even one room can need more bridges
        parts = spread(groups, max(min(count, len(groups)), -(-len(wanted) // FULL)), by_kind)
        names = {k: k.replace("_", " ") for k in kinds} if by_kind else {**rooms, "": "No room"}
        bridges = []
        for part in parts:
            labels = [names.get(g, "No room") for g in sorted(part, key=lambda g: -len(part[g]))]
            bridges.append({"items": sorted(e for items in part.values() for e in items), "groups": list(part),
                            "label": ", ".join(labels[:3]) + (f" and {len(labels) - 3} more" if len(labels) > 3 else "")})
        return {"bridges": bridges, "by_kind": by_kind, "kinds": [k for k in kinds if k not in APART], "count": count, "shared": len(shared & set(everything)), "left_out": sorted(shared & set(everything)),
                "apart": len(apart), "risky": bool({"lock", "alarm_control_panel"} & {e.split(".")[0] for e in everything}), "totals": self._totals(everything)}

    @staticmethod
    def _totals(everything: dict[str, str]) -> dict[str, int]:
        totals: dict[str, int] = {}
        for ident in everything:
            totals[ident.split(".")[0]] = totals.get(ident.split(".")[0], 0) + 1
        return totals

    async def _new(self) -> dict[str, list[str]]:
        """Devices that came after the bridges, by the bridge they belong on."""
        plans: dict[str, dict[str, Any]] = self.state.get("rooms", {})
        there = await self._bridges()
        mine = {b["id"]: b for b in there if b["id"] in plans and b["shares"] is not None}
        if not mine:
            return {}
        shared = {e for b in there for e in b["shares"] or ()}
        everything, _ = await self._devices({k for i in mine for k in plans[i]["kinds"]} - APART)
        size, out = {i: len(b["shares"]) for i, b in mine.items()}, {}
        for ident, room in sorted(everything.items()):
            fits = [i for i in mine if size[i] < FULL and ident.split(".")[0] in plans[i]["kinds"]]
            if ident in shared or not fits:
                continue
            best = min(fits, key=lambda i: (room not in plans[i]["rooms"], size[i]))
            out.setdefault(best, []).append(ident)
            size[best] += 1
        return out

    # what the dashboard shows ---------------------------------------------------------
    async def check(self) -> tuple[str, str]:
        there = await self._bridges(True)
        bridges, single = [b for b in there if not b["single"]], [b for b in there if b["single"]]
        if not there:
            return SETUP, "There is no HomeKit bridge yet"
        if bad := [b["title"] for b in there if b["state"] != "loaded" and not b["off"]]:
            return ERROR, f"Not running: {', '.join(bad)}"
        if full := [b["title"] for b in bridges if len(b["shares"] or ()) >= FULL]:
            return WARNING, f"{full[0]} is full, so devices may be missing in Apple Home"
        extra = f", and {plural(len(single), 'device')} with a connection of {'its' if len(single) == 1 else 'their'} own" if single else ""
        return OK, f"{plural(len(bridges), 'bridge')} running{extra}"

    @staticmethod
    def _state(bridge: dict[str, Any]) -> str:
        return "Turned off" if bridge["off"] else "Starting" if bridge["starting"] else "Running" if bridge["state"] == "loaded" else str(bridge["state"])

    async def details(self) -> dict[str, Any]:
        there = await self._bridges()
        controlled = await self.core.ha.entries("homekit_controller")
        paired = {True: "Yes", False: "Not yet", None: "Can't tell"}

        def buttons(bridge: dict[str, Any]) -> list[dict[str, Any]]:
            return [{"id": "reload", "label": "Restart", "params": {"id": bridge["id"]}}, {"id": "delete", "label": "Delete", "params": {"id": bridge["id"]}}]

        def holds(bridge: dict[str, Any]) -> str:
            return "Can't tell" if bridge["shares"] is None else f"{len(bridge['shares'])} of {FULL}"
        bridges, single = [b for b in there if not b["single"]], [b for b in there if b["single"]]
        tables = [table(f"Bridges ({len(bridges)} of {MOST})", ["Name", "Devices", "In Apple Home", "State"],
                        [{"cells": [b["title"], holds(b), paired[b["paired"]], self._state(b)], "actions": buttons(b)} for b in bridges], "No bridge yet")]
        if single:
            tables.append(table("Devices with a connection of their own", ["Name", "In Apple Home", "State"],
                                [{"cells": [b["title"], paired[b["paired"]], self._state(b)], "actions": buttons(b)} for b in single]))
        tables.append(table("HomeKit devices in Home Assistant", ["Name", "State"], [{"cells": [d["title"], "Running" if d.get("state") == "loaded" else str(d.get("state"))]} for d in controlled], "None"))
        notes = []
        if fresh := sum(map(len, (await self._new()).values())):
            notes.append(f"{plural(fresh, 'new device')} {'is' if fresh == 1 else 'are'}n't in Apple Home yet. Press “Add new devices”.")
        if any(b["paired"] is False for b in there):
            notes.append("To pair: open Notifications in Home Assistant. Every bridge has its own code there. Scan them one by one with the Apple Home app. HomeLink never shows or stores those codes.")
        notes += ["To choose single devices: Settings → Devices & services → HomeKit Bridge → Configure.",
                  "TVs, cameras and locks get a connection of their own, because Apple wants that. They don't count as bridges.",
                  "Your iPhone and Home Assistant must be on the same network, and the network must pass on mDNS (Bonjour). Guest networks and separate VLANs often block it.",
                  "Away from home, Apple needs a HomePod or Apple TV as a home hub. HomeLink can't replace that."]
        return {"tables": tables, "notes": notes}

    async def test(self) -> list[dict[str, Any]]:
        first, there = await attempt("HomeKit in Home Assistant", self._bridges(True), lambda b: f"{plural(sum(not x['single'] for x in b), 'bridge')} found")
        zeroconf, _ = await attempt("Bonjour in Home Assistant", self._zeroconf(), str)
        steps = [first, zeroconf]
        for b in there or []:
            steps.append(step(b["title"], None if b["off"] else b["state"] == "loaded", self._state(b) if not b["reason"] else str(b["reason"])))
            if b["paired"] is not None:
                steps.append(step(f"{b['title']} in Apple Home", b["paired"] or None, "Paired" if b["paired"] else "Not paired yet"))
        return steps

    async def _zeroconf(self) -> str:
        if "zeroconf" not in (await self.core.ha.rest("GET", "/config")).get("components", []):
            raise HLError("Home Assistant's zeroconf isn't running, so iPhones can't find the bridge")
        return "Running"

    # actions ----------------------------------------------------------------------------
    async def _find(self, ident: str) -> dict[str, Any]:
        for bridge in await self._bridges(True):
            if bridge["id"] == ident:
                return bridge
        raise HLError("That bridge doesn't exist")

    async def preview(self, action: str, params: dict[str, Any], user: str) -> str:
        if action == "reload":
            await self._find(params["id"])
            return "Restart this bridge. Its devices are gone from Apple Home for a moment."
        if action == "delete":
            bridge = await self._find(params["id"])
            many = f"its {plural(len(bridge['shares']), 'device')}" if bridge["shares"] else "its devices"
            return f"Delete “{bridge['title']}”. Apple Home loses {many}, with the rooms, names and automations they have there. This can't be undone. The devices stay in Home Assistant."
        if action == "add_new":
            new = await self._new()
            if not new:
                raise HLError("There are no new devices for the bridges that HomeLink split by room. Other bridges pick up new devices by themselves.")
            names = {b["id"]: b["title"] for b in await self._bridges()}
            return "Add these to Apple Home:\n" + "\n".join(f"• {names[i]}: {', '.join(items[:8])}{f' and {len(items) - 8} more' if len(items) > 8 else ''}" for i, items in new.items())
        plan = await self._plan(params)
        made = plan["bridges"]
        lines = [f"Add {plural(len(made), 'bridge')} to Home Assistant:"] + [f"• {plural(len(b['items']), 'device')}: {b['label']}" for b in made]
        if len(made) < plan["count"]:
            lines.append(f"There are only {len(made)} {'kinds' if plan['by_kind'] else 'rooms'} to split, so it's {len(made)} and not {plan['count']}.")
        if plan["shared"]:
            lines.append(f"{plural(plan['shared'], 'device')} in Apple Home already stay{'s' if plan['shared'] == 1 else ''} where {'it is' if plan['shared'] == 1 else 'they are'}.")
        if plan["apart"]:
            lines.append(f"{plural(plan['apart'], 'lock')} get{'s' if plan['apart'] == 1 else ''} a connection of {'its' if plan['apart'] == 1 else 'their'} own, because Apple wants that.")
        if plan["risky"]:
            lines.append("This includes locks or the alarm, which anyone in your Apple Home can then use.")
        lines.append("New devices come along by themselves." if plan["by_kind"] else "For devices you get later, press “Add new devices”.")
        return "\n".join(lines)

    async def act(self, action: str, params: dict[str, Any], user: str) -> str:
        if self._work.locked():
            raise HLError("HomeLink is still working on the bridges. Wait a moment.")
        if not await self.core.ha.running():
            raise HLError("Home Assistant is still starting. Try again in a minute.")
        async with self._work:
            try:
                return await self._act(action, params)
            finally:
                self._seen = (-1e9, [])

    async def _act(self, action: str, params: dict[str, Any]) -> str:
        if action == "reload":
            bridge = await self._settled(params["id"])
            await self.core.ha.rest("POST", f"{ENTRY}/{bridge['id']}/reload", {}, timeout=60)
            await self._settled(bridge["id"])
            return "Restarted"
        if action == "delete":
            bridge = await self._settled(params["id"])
            await self.core.ha.rest("DELETE", f"{ENTRY}/{bridge['id']}", timeout=60)
            if self.state.get("rooms", {}).pop(bridge["id"], None):
                self.save_state()
            return f"Deleted {bridge['title']}"
        if action == "add_new":
            there = {b["id"]: b for b in await self._calm()}
            new = await self._new()
            exist = {s["entity_id"] for s in await self.core.ha.rest("GET", "/states")}     # Home Assistant refuses devices that are gone
            for ident, items in new.items():
                await self._setup(ident, "include", sorted((there[ident]["shares"] | set(items)) & exist))
            return f"Added {plural(sum(map(len, new.values())), 'device')}. They show up in Apple Home in the room of the bridge."
        plan, made = await self._plan(params), 0
        for number, bridge in enumerate(plan["bridges"]):
            try:
                await self._make(plan, bridge, with_apart=not number and bool(plan["apart"]))
            except HLError as err:
                raise HLError(f"{made} of {len(plan['bridges'])} bridges are ready, then it stopped: {err}") from err
            made += 1
        return f"{plural(made, 'bridge')} added. Open Notifications in Home Assistant and scan {'the code' if made == 1 else 'every code'} there with the Apple Home app."

    async def _make(self, plan: dict[str, Any], bridge: dict[str, Any], with_apart: bool) -> None:
        # Home Assistant starts a bridge before it can be told which devices to take. So it starts with a kind that
        # nobody has, or else with the smallest one.
        kinds, apart = {e.split(".")[0] for e in bridge["items"]}, sorted(APART) if with_apart else []
        try:
            made = await self.core.ha.flow("homekit", {"include_domains": ["demo", *apart]}, {})
        except HLError as err:
            if "error 400" not in str(err):
                raise
            made = await self.core.ha.flow("homekit", {"include_domains": [min(kinds, key=lambda k: plan["totals"][k]), *apart]}, {})
        entry = made["result"]
        try:
            if not plan["by_kind"]:
                self.state.setdefault("rooms", {})[entry["entry_id"]] = {"rooms": bridge["groups"], "kinds": plan["kinds"]}
                self.save_state()
            title = f"{re.sub(r':\d+$', '', str(entry['title']))}: {bridge['label']}"[:120]
            if plan["by_kind"]:
                await self._setup(entry["entry_id"], "exclude", [e for e in plan["left_out"] if e.split(".")[0] in kinds], sorted(kinds), title, set(bridge["items"]))
            else:
                await self._setup(entry["entry_id"], "include", bridge["items"], title=title)
        except HLError:
            # Half a bridge would share the wrong devices. It was made a second ago, and nobody has paired it.
            with contextlib.suppress(HLError):
                await self._settled(entry["entry_id"])
            await self.core.ha.rest("DELETE", f"{ENTRY}/{entry['entry_id']}", timeout=60)
            if self.state.get("rooms", {}).pop(entry["entry_id"], None):
                self.save_state()
            raise

    async def _setup(self, entry: str, way: str, items: list[str], kinds: list[str] | None = None, title: str = "", want: set[str] | None = None) -> None:
        """Give a bridge its devices. It is paused meanwhile, so it starts once, with the right ones, and that is checked."""
        kinds, want = kinds or sorted({e.split(".")[0] for e in items}), want or set(items)
        await self._settled(entry)
        await self.core.ha.ws1({"type": "config_entries/disable", "entry_id": entry, "disabled_by": "user"})
        try:
            await self._options(entry, way, kinds, items)
            if title:
                await self.core.ha.ws1({"type": "config_entries/update", "entry_id": entry, "title": title})
        finally:
            await self.core.ha.ws1({"type": "config_entries/disable", "entry_id": entry, "disabled_by": None})
        for again in (True, False):
            has = (await self._settled(entry))["shares"]
            if has is None or want <= has and (way == "exclude" or not has - want):
                return
            if again:
                await self.core.ha.rest("POST", f"{ENTRY}/{entry}/reload", {}, timeout=60)
        raise HLError(f"The bridge has {len(has or ())} devices and should have {len(want)}. Restart Home Assistant and look again.")

    async def _options(self, entry: str, way: str, kinds: list[str], items: list[str]) -> None:
        """Walk through the bridge's own settings in Home Assistant. Pages about other things keep what they show."""
        answers = {"init": {"mode": "bridge", "include_exclude_mode": way, "domains": kinds}, way: {"entities": items}}
        result = await self.core.ha.rest("POST", OPTIONS, {"handler": entry}, timeout=60)
        for _ in range(8):
            if result.get("type") != "form":
                break
            if result.get("errors"):
                raise HLError(f"Home Assistant said: {', '.join(map(str, result['errors'].values()))}")
            result = await self.core.ha.rest("POST", f"{OPTIONS}/{result['flow_id']}", answers.get(result["step_id"], {}), timeout=60)
        if result.get("type") != "create_entry":
            raise HLError("Home Assistant didn't accept the devices for this bridge")
