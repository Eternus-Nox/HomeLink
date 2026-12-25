"""Cameras: Vigilume, go2rtc and Frigate, live view over WebRTC, and STUN and TURN servers."""
from __future__ import annotations

import asyncio
import base64
import re
from typing import Any
from urllib.parse import quote, urlsplit

from .. import stun
from ..net import LOCAL, Reply
from ..util import HLError
from .base import OK, WARNING, Action, Field, Module, attempt, table


NAME = re.compile(r"[A-Za-z0-9 _.@+-]{1,80}")
ALL = "all"


def check_port(url: str) -> None:
    """The port that everybody sees in go2rtc's settings is the one for the video itself. It can't answer questions."""
    if (port := urlsplit(url).port) in (8554, 8555):
        raise HLError(f"Port {port} only carries the video. For cameras in Vigilume, leave this field empty and fill in the Vigilume address, usually port 8080. "
                      "For go2rtc itself, use the port of its web page, usually 1984.")


class Cameras(Module):
    id, tab, name = "cameras", "cameras", "Cameras"
    about = "Live view of the cameras you choose, from Vigilume or go2rtc, and checks for watching away from home."
    rollback = "Turn this off. The live view stops, and your cameras and recordings aren't touched."
    check_every = 120
    fields = (
        Field("vigilume", "Vigilume address", "url", help="The address of its web page, such as http://192.168.1.60:8080"),
        Field("vigilume_user", "Vigilume user name", "str", help="Make a user with the role viewer in Vigilume. That one can only watch."),
        Field("vigilume_password", "Vigilume password", "secret"),
        Field("go2rtc", "go2rtc address", "url", help="Only if you run go2rtc yourself, such as http://192.168.1.60:1984. Leave empty for Vigilume."),
        Field("go2rtc_user", "go2rtc user name", "str"),
        Field("go2rtc_password", "go2rtc password", "secret"),
        Field("streams", "Cameras you may watch here", "list", [], help="One name per line, as in the table above, or just the word all. Other cameras stay blocked."),
        Field("frigate", "Frigate address", "url", help="Optional, such as http://192.168.1.60:5000"),
        Field("stun", "STUN server", "str", "stun:stun.l.google.com:19302", help="Helps two devices find each other. Leave empty to use none."),
        Field("turn", "Another TURN server", "str", help="You don't need this with HomeLink's own TURN server. For another one, such as turn:turn.example.com:3478"),
        Field("turn_secret", "Its shared secret", "secret", help="The static-auth-secret of your coturn server. HomeLink makes passwords from it that last an hour."),
    )
    actions = (Action("view", "Watch", (Field("stream", "Camera"),), row=True),)

    def __init__(self, *args: Any, **kw: Any) -> None:
        super().__init__(*args, **kw)
        self._token = self._refused = ""
        self._signing_in = asyncio.Lock()

    async def on_start(self) -> None:
        self._token = self._refused = ""

    def validate(self, cfg: dict[str, Any]) -> dict[str, Any]:
        for key in ("vigilume", "go2rtc", "frigate"):
            if cfg[key]:
                cfg[key] = self.core.http.check_url(cfg[key].rstrip("/"), LOCAL)
                check_port(cfg[key])
        for key in ("stun", "turn"):
            if cfg[key] and stun.parse_url(cfg[key])[0] != key:
                raise HLError(f"The {key.upper()} server must start with {key}:")
        cfg["streams"] = [ALL if s.lower() == ALL else s for s in cfg["streams"]]  # phones like to write All
        for name in cfg["streams"]:
            if not NAME.fullmatch(name):
                raise HLError(f"“{name[:60]}” isn't a stream name. Use the name from the table, not a camera address.")
        return cfg

    def missing(self) -> str:
        if self.cfg["vigilume"] and not (self.cfg["vigilume_user"] and self.secret("vigilume_password")):
            return "Add a Vigilume user name and password"
        return "" if any(self.cfg[k] for k in ("vigilume", "go2rtc", "frigate", "turn")) else "Add your Vigilume, go2rtc or Frigate address"

    async def _sign_in(self) -> None:
        if self._refused:  # never repeat a wrong password by itself: Vigilume locks out whoever does
            raise HLError(self._refused)
        reply = await self.core.http.request("POST", self.cfg["vigilume"] + "/api/auth/login", policy=LOCAL,
                                             json_body={"username": self.cfg["vigilume_user"], "password": self.secret("vigilume_password")})
        if reply.status in (401, 403, 422):
            self._refused = "Vigilume refused the user name or password. Correct them and press Save."
            raise HLError(self._refused)
        if reply.status == 429:
            raise HLError("Vigilume saw too many wrong sign-ins and wants a pause. HomeLink tries again later.")
        if not reply.ok:
            raise HLError(f"Vigilume answered with error {reply.status}")
        self._token = str(reply.json().get("token") or "")
        if not self._token:
            raise HLError("This doesn't look like Vigilume. Use the address of its web page.")

    async def vigilume(self) -> dict[str, dict[str, Any]]:
        """Vigilume's cameras by name. Sign in again when the last sign-in has run out."""
        async def ask() -> Reply:
            async with self._signing_in:  # several cameras at once still need one sign-in
                if not self._token:
                    await self._sign_in()
            return await self.core.http.request("GET", self.cfg["vigilume"] + "/api/cameras", policy=LOCAL, headers={"Authorization": f"Bearer {self._token}"})
        reply, used = await ask(), self._token
        if reply.status == 401:
            if self._token == used:
                self._token = ""
            reply = await ask()
        if not reply.ok:
            raise HLError(f"Vigilume answered with error {reply.status}")
        return {str(c["name"]): c for c in reply.rows() if c.get("name") and NAME.fullmatch(str(c["name"]))}

    def allowed(self, name: str) -> bool:
        return name in self.cfg["streams"] or ALL in self.cfg["streams"]

    async def _get(self, path: str) -> Any:
        if not self.cfg["go2rtc"]:
            raise HLError("Add your go2rtc address first")
        check_port(self.cfg["go2rtc"])
        reply = await self.core.http.request("GET", self.cfg["go2rtc"] + path, policy=LOCAL, headers=self._auth())
        if reply.status == 401:
            raise HLError("go2rtc refused the user name or password")
        if not reply.ok:
            raise HLError(f"go2rtc answered with error {reply.status}")
        return reply.json()

    def _auth(self) -> dict[str, str]:
        if not self.cfg["go2rtc_user"]:
            return {}
        return {"Authorization": "Basic " + base64.b64encode(f"{self.cfg['go2rtc_user']}:{self.secret('go2rtc_password')}".encode()).decode()}

    async def streams(self) -> dict[str, Any]:
        found = await self._get("/api/streams")
        return found if isinstance(found, dict) else {}

    async def frigate(self) -> dict[str, Any]:
        reply = await self.core.http.request("GET", self.cfg["frigate"] + "/api/stats", policy=LOCAL)
        if reply.status in (401, 403):
            raise HLError("Frigate wants a sign-in on this port. Use its internal port 5000.")
        if not reply.ok:
            raise HLError(f"Frigate answered with error {reply.status}")
        return reply.json()

    def _turn(self) -> tuple[str, str]:
        if not self.secret("turn_secret"):
            raise HLError("Add the TURN shared secret")
        return stun.short_lived(self.secret("turn_secret"))

    def ice(self) -> list[dict[str, Any]]:
        servers: list[dict[str, Any]] = [{"urls": self.cfg["stun"]}] if self.cfg["stun"] else []
        if self.cfg["turn"] and self.secret("turn_secret"):
            user, password = self._turn()
            servers.append({"urls": self.cfg["turn"], "username": user, "credential": password})
        return servers + self.core.module("turn").ice()

    async def offer(self, stream: str, sdp: str, user: str) -> str:
        """Pass one browser's WebRTC offer to go2rtc. The camera's own address and password never leave the house."""
        if not self.running:
            raise HLError("Cameras are turned off")
        if not self.allowed(stream) or not NAME.fullmatch(stream):
            self.core.audit.log(user, "camera.refused", stream[:80], "refused")
            raise HLError("You haven't allowed this camera in the settings")
        if not sdp.startswith("v=0") or len(sdp) > 60_000:
            raise HLError("The browser sent a request HomeLink can't read")
        # Only names that exist right now are passed on, because go2rtc would try to open anything else as an address.
        source, base, headers = "", "", {"Content-Type": "application/sdp"}
        if self.cfg["vigilume"] and (camera := (await self.vigilume()).get(stream)):
            if camera.get("private"):
                raise HLError("Privacy mode is on for this camera in Vigilume")
            source, base = "Vigilume", self.cfg["vigilume"] + "/go2rtc"
        elif self.cfg["go2rtc"] and stream in await self.streams():
            source, base, headers = "go2rtc", self.cfg["go2rtc"], {**headers, **self._auth()}
        if not base:
            raise HLError(f"There is no camera named {stream}")
        reply = await self.core.http.request("POST", f"{base}/api/webrtc?src={quote(stream)}", policy=LOCAL, timeout=20, data=sdp.encode(), headers=headers)
        if reply.status not in (200, 201) or not reply.text().startswith("v=0"):
            raise HLError(f"{source} couldn't start this camera (error {reply.status})")
        self.core.audit.log(user, "camera.view", stream)
        return reply.text()

    async def check(self) -> tuple[str, str]:
        parts, state = [], OK
        wanted = [s for s in self.cfg["streams"] if s != ALL]
        if self.cfg["vigilume"]:
            found = await self.vigilume()
            # A camera in privacy mode is off on purpose, so that isn't a problem.
            dead = [str(c.get("friendly_name") or n) for n, c in found.items() if not c.get("online") and not c.get("private")]
            parts.append(f"Vigilume has {len(found)} cameras" + (f", not connected: {', '.join(dead)}" if dead else ""))
            if gone := [s for s in wanted if s not in found] if not self.cfg["go2rtc"] else []:
                parts.append(f"Vigilume has no camera named {', '.join(gone)}")
            state = WARNING if dead or gone else state
        if self.cfg["go2rtc"]:
            found = await self.streams()
            gone = [s for s in wanted if s not in found] if not self.cfg["vigilume"] else []
            parts.append(f"go2rtc has {len(found)} streams" + (f", but not {', '.join(gone)}" if gone else ""))
            state = WARNING if gone else state
        if self.cfg["frigate"]:
            cams = (await self.frigate()).get("cameras") or {}
            dead = [n for n, c in cams.items() if isinstance(c, dict) and not c.get("camera_fps")]
            parts.append(f"Frigate has {len(cams)} cameras" + (f", no picture from {', '.join(dead)}" if dead else ""))
            state = WARNING if dead else state
        if self.cfg["turn"]:
            try:
                await stun.probe(self.core.guard, self.cfg["turn"], LOCAL, *self._turn())
                parts.append("TURN works")
            except HLError as err:
                parts.append(f"TURN: {err}")
                state = WARNING
        return state, ". ".join(parts)

    async def details(self) -> dict[str, Any]:
        tables = []
        watch = lambda n: [{"id": "view", "label": "Watch", "params": {"stream": n}}]  # noqa: E731
        if self.cfg["vigilume"]:
            tables.append(table("Vigilume cameras", ["Camera", "Name", "State", "Allowed here"], [
                {"cells": [c.get("friendly_name") or n, n, "Privacy mode" if c.get("private") else "Connected" if c.get("online") else "Not connected", "Yes" if self.allowed(n) else "No"],
                 "actions": watch(n) if self.allowed(n) and not c.get("private") else []} for n, c in (await self.vigilume()).items()]))
        if self.cfg["go2rtc"]:
            found = await self.streams()
            tables.append(table("go2rtc streams", ["Name", "Watching now", "Allowed here"], [
                {"cells": [n, len((s or {}).get("consumers") or []), "Yes" if self.allowed(n) else "No"], "actions": watch(n) if self.allowed(n) else []}
                for n, s in sorted(found.items())]))
        if self.cfg["frigate"]:
            stats = await self.frigate()
            tables.append(table("Frigate cameras", ["Name", "Pictures per second", "Checked per second"], [
                {"cells": [n, c.get("camera_fps"), c.get("detection_fps")]} for n, c in (stats.get("cameras") or {}).items() if isinstance(c, dict)]))
        away = "Away from home, video comes through HomeLink's own TURN server." if self.core.module("turn").ready else \
            "Away from home, video needs the TURN server below or WireGuard, because a Cloudflare tunnel can't carry it."
        return {"tables": tables, "notes": [away, "Home Assistant's own dashboards use its own go2rtc settings, not these."]}

    async def test(self) -> list[dict[str, Any]]:
        steps = []
        if self.cfg["vigilume"]:
            steps.append((await attempt("Vigilume", self.vigilume(), lambda s: f"{len(s)} cameras"))[0])
        if self.cfg["go2rtc"]:
            steps.append((await attempt("go2rtc", self.streams(), lambda s: f"{len(s)} streams"))[0])
        if self.cfg["frigate"]:
            steps.append((await attempt("Frigate", self.frigate(), lambda s: f"{len(s.get('cameras') or {})} cameras"))[0])
        if self.cfg["stun"]:
            steps.append((await attempt("STUN server", stun.probe(self.core.guard, self.cfg["stun"], LOCAL), str))[0])
        if self.cfg["turn"]:
            async def turn() -> str:
                return await stun.probe(self.core.guard, self.cfg["turn"], LOCAL, *self._turn())
            steps.append((await attempt("TURN server", turn(), str))[0])
        return steps

    async def act(self, action: str, params: dict[str, Any], user: str) -> dict[str, Any]:
        if not self.allowed(params["stream"]):
            raise HLError("You haven't allowed this camera in the settings")
        return {"message": params["stream"], "view": params["stream"], "ice": self.ice()}
