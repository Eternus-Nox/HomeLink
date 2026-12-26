"""Backups: make, schedule, check, copy elsewhere, clean up and restore."""
from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import queue
import re
import tarfile
import threading
import zlib
from typing import Any, AsyncIterator
from urllib.parse import quote, urljoin
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..net import LOCAL, plain_errors
from ..util import HLError, human_size, iso, now
from .base import ERROR, OK, WARNING, Action, Field, Module, attempt, fact, step, table, when

PREFIX = "HomeLink "
SLUG = re.compile(r"[a-z0-9_]{4,64}")


class _Pipe:
    """Lets tarfile, in its own thread, read what the event loop downloads."""

    def __init__(self) -> None:
        self.chunks: queue.Queue[bytes | None] = queue.Queue(maxsize=8)
        self.rest = b""
        self.closed = threading.Event()

    def read(self, size: int = -1) -> bytes:
        out = bytearray()
        while len(out) < size:
            if not self.rest:
                chunk = self.chunks.get()
                if chunk is None:
                    self.chunks.put(None)
                    break
                self.rest = chunk
            take = self.rest[: size - len(out)]
            self.rest = self.rest[len(take):]
            out += take
        return bytes(out)


def inspect(pipe: _Pipe) -> dict[str, Any]:
    """Read a whole backup: is it complete, is it really encrypted, and is the unencrypted part undamaged?"""
    result: dict[str, Any] = {"ok": False, "parts": 0, "encrypted": 0, "plain": 0, "error": "", "info": {}}
    try:
        with tarfile.open(fileobj=pipe, mode="r|", bufsize=65536) as tar:  # type: ignore[arg-type]
            for member in tar:
                if not member.isfile():
                    continue
                handle = tar.extractfile(member)
                if handle is None:
                    continue
                name = member.name.removeprefix("./")
                if name in ("backup.json", "snapshot.json"):
                    if member.size > 8_000_000:
                        raise ValueError("its description is far too large")
                    found = json.loads(handle.read())
                    result["info"] = found if isinstance(found, dict) else {}
                    continue
                if ".tar" not in name:
                    continue
                result["parts"] += 1
                head = handle.read(64)
                if head[:2] == b"\x1f\x8b":
                    result["plain"] += 1
                    unzip = zlib.decompressobj(31)
                    unzip.decompress(head, 1)
                    data = unzip.unconsumed_tail
                    while True:
                        while data:  # bounded output, so a crafted file can't fill the memory
                            unzip.decompress(data, 1 << 20)
                            data = unzip.unconsumed_tail
                        data = handle.read(65536)
                        if not data:
                            break
                    if not unzip.eof:
                        raise ValueError(f"{name} is cut off")
                elif name.endswith(".gz") or head[:9] == b"SecureTar":
                    result["encrypted"] += 1
                    while handle.read(1 << 20):
                        pass
                else:
                    result["plain"] += 1
        if not result["info"]:
            raise ValueError("its description is missing")
        result["ok"] = True
    except Exception as err:  # noqa: BLE001 - whatever a damaged file causes, the answer is the same: don't trust it
        result["error"] = str(err)[:200] or type(err).__name__
    finally:
        pipe.closed.set()
    return result


class Backups(Module):
    id, tab, name = "backups", "backups", "Backups"
    about = "Makes backups on a schedule, checks that they are complete and encrypted, and copies them to another place."
    rollback = "Turning this off stops the schedule. Existing backups stay where they are."
    check_every = 900
    fields = (
        Field("schedule", "Make a backup every day", "bool", False),
        Field("time", "At", "time", "03:40", help="In your Home Assistant's time zone"),
        Field("password", "Backup password", "secret", help="Every HomeLink backup is encrypted with it. Write it down somewhere outside your home: without it, nobody can open the backups."),
        Field("location", "Where to keep them", "str", "", help="Leave empty for this device, or enter the name of a network storage from Settings → System → Storage"),
        Field("skip_database", "Leave out the history database", "bool", False),
        Field("verify", "Check every new backup", "bool", True, help="Reads the whole backup again and remembers its fingerprint"),
        Field("offsite_url", "Copy to (WebDAV folder)", "url", help="Optional, such as https://cloud.example.com/remote.php/dav/files/me/ha"),
        Field("offsite_user", "WebDAV user name", "str"),
        Field("offsite_password", "WebDAV password", "secret"),
        Field("keep", "HomeLink backups to keep", "int", 7, min=2, max=365),
        Field("auto_clean", "Remove older ones after each backup", "bool", False, help="Only touches backups made by HomeLink, and never the newest one that passed its check"),
        Field("allow_restore", "Allow restoring from HomeLink", "bool", False, help="Off for safety. You can always restore from Home Assistant's own backup page."),
    )
    actions = (
        Action("run", "Back up now"),
        Action("verify", "Check", (Field("slug", "Backup"),), row=True),
        Action("copy", "Copy offsite", (Field("slug", "Backup"),), row=True),
        Action("clean", "Remove old backups", confirm=True, danger=True),
        Action("restore", "Restore", (
            Field("slug", "Backup"), Field("homeassistant", "Home Assistant settings", "bool", True),
            Field("apps", "Apps, separated by commas", help="Leave empty for none"),
            Field("folders", "Folders, separated by commas", help="ssl, share or media")), confirm=True, danger=True, row=True),
    )

    def __init__(self, core: Any) -> None:
        super().__init__(core)
        self.job: dict[str, Any] = {}
        self._busy = asyncio.Lock()

    def validate(self, cfg: dict[str, Any]) -> dict[str, Any]:
        if cfg["offsite_url"]:
            cfg["offsite_url"] = cfg["offsite_url"].rstrip("/") + "/"
            self.core.http.check_url(cfg["offsite_url"], LOCAL)
            if cfg["offsite_url"].startswith("http://"):
                host = cfg["offsite_url"].split("/")[2].split(":")[0]
                if "." in host and not re.fullmatch(r"[\d.]+|.*\.(local|lan|home|internal)", host):
                    raise HLError("Use https:// for a WebDAV server on the internet, or your password travels unprotected")
        if cfg["location"] and not re.fullmatch(r"[A-Za-z0-9_]+", cfg["location"]):
            raise HLError("The storage name may only have letters, numbers and underscores")
        return cfg

    def missing(self) -> str:
        return "" if len(self.secret("password")) >= 8 else "Set a backup password of at least 8 characters"

    # schedule --------------------------------------------------------------
    async def on_start(self) -> None:
        if self.cfg["schedule"]:
            self.spawn(self._schedule(), "schedule")
        else:
            self.state.pop("plan", None)  # turning it on again later starts afresh

    async def _zone(self) -> dt.tzinfo | None:
        """Home Assistant's time zone. While Home Assistant is away the last known one counts, never a guess."""
        try:
            name = str((await self.core.ha.rest("GET", "/config"))["time_zone"])
            zone = ZoneInfo(name)
        except (HLError, KeyError, TypeError, ZoneInfoNotFoundError, ValueError):
            return ZoneInfo(self.state["zone"]) if self.state.get("zone") else None
        if self.state.get("zone") != name:
            self.state["zone"] = name
            self.save_state()
        return zone

    @staticmethod
    def next_run(at: str, zone: dt.tzinfo, after: dt.datetime) -> dt.datetime:
        """The next time the wall clock shows `at`, also across a clock change."""
        hour, minute = map(int, at.split(":"))
        local = after.astimezone(zone)
        for days in range(3):
            day = local.date() + dt.timedelta(days=days)
            moment = dt.datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone).astimezone(dt.UTC)
            if moment > after:
                return moment
        raise AssertionError("unreachable")

    async def _schedule(self) -> None:
        while True:
            zone = await self._zone()
            if zone is None:
                await asyncio.sleep(30 * self.core.poll)
                continue
            if (self.state.get("plan") or {}).get("time") != self.cfg["time"]:  # new or changed: count from now, not from the past
                self.state["plan"] = {"time": self.cfg["time"], "since": iso()}
            since = max(filter(None, (self.state["plan"]["since"], self.state.get("last_try"))))
            due = self.next_run(self.cfg["time"], zone, dt.datetime.fromisoformat(since))
            if due < now() - dt.timedelta(hours=6):  # missed by a lot, for example after a long power cut
                due = self.next_run(self.cfg["time"], zone, now() - dt.timedelta(minutes=1))
            if self.state.get("next") != iso(due):
                self.state["next"] = iso(due)
                self.save_state()
            if (wait := (due - now()).total_seconds()) > 0:
                await asyncio.sleep(min(wait, 900))
                continue
            try:
                await self.make("HomeLink")
            except HLError as err:
                self.core.notify("backups", "The backup failed", self.safe(err), follows=True)
                if self._busy.locked():  # somebody pressed “Back up now” just before: that one counts
                    await asyncio.sleep(60 * self.core.poll)

    def busy(self) -> str:
        return "Wait until the backup or restore is finished" if self.job or self._busy.locked() else ""

    async def on_stop(self) -> None:
        self.job = {}

    # work ---------------------------------------------------------------------
    async def listing(self) -> list[dict[str, Any]]:
        items = (await self.core.sup.call("GET", "/backups")).get("backups", [])
        return sorted(items, key=lambda b: b.get("date", ""), reverse=True)

    async def _wait(self, job_id: str, label: str) -> None:
        lost = 0
        for turn in range(6 * 3600):
            try:
                job = await self.core.sup.job(job_id)
                lost = 0
            except HLError:  # the Supervisor may be away for a moment, certainly during a restore
                lost += 1
                if lost > 300:
                    raise
                await asyncio.sleep(2 * self.core.poll)
                continue
            if job is None:  # finished and cleared away. What follows checks the result.
                if turn > 2:
                    self.job = {}
                    return
                await asyncio.sleep(self.core.poll)
                continue
            self.job = {"label": label, "progress": job.get("progress") or 0, "stage": (job.get("stage") or "").replace("_", " ")}
            if job.get("done"):
                self.job = {}
                if job.get("errors"):
                    raise HLError("; ".join(self.safe(e.get("message", "unknown error")) for e in job["errors"][:3]))
                return
            await asyncio.sleep((1 if turn < 60 else 5) * self.core.poll)
        raise HLError("It takes far too long. Look at Settings → System → Backups.")

    async def make(self, user: str) -> str:
        if self._busy.locked():
            raise HLError("HomeLink is already busy with a backup")
        async with self._busy:
            self.state["last_try"] = iso()
            self.state["last_error"] = ""
            self.save_state()
            name = f"{PREFIX}{now():%Y-%m-%d %H:%M:%S}"
            try:
                body: dict[str, Any] = {"name": name, "password": self.secret("password"), "compressed": True, "background": True,
                                        "homeassistant_exclude_database": self.cfg["skip_database"]}
                if self.cfg["location"]:
                    body["location"] = [self.cfg["location"]]
                started = await self.core.sup.call("POST", "/backups/new/full", body, timeout=120)
                await self._wait(started["job_id"], "Making a backup")
                item = next((b for b in await self.listing() if b.get("name") == name), None)
                if not item:
                    raise HLError("Home Assistant says the backup is done, but it isn't in the list")
                slug = item["slug"]
                if self.cfg["verify"]:
                    await self.verify(slug)
                if self.cfg["offsite_url"]:
                    try:
                        await self.copy(slug)
                    except HLError as err:
                        raise HLError(f"it was made, but the copy failed. {err}") from err
                self.state["last_good"] = iso()
                if self.cfg["auto_clean"]:
                    await self.clean(user)
            except HLError as err:
                self.state["last_error"] = self.safe(err)
                self.core.audit.log(user, "backup.make", name, "failed", error=str(err))
                raise
            finally:
                self.job = {}
                self.save_state()
            self.core.audit.log(user, "backup.make", name)
            return f"{name} is ready"

    async def _chunks(self, slug: str, sha: Any) -> AsyncIterator[bytes]:
        resp = await self.core.sup.download(f"/backups/{slug}/download")
        try:
            with plain_errors("the Supervisor"):
                async for chunk in resp.content.iter_chunked(1 << 20):
                    sha.update(chunk)
                    yield chunk
        finally:
            resp.close()

    def _slug(self, slug: str) -> str:
        if not SLUG.fullmatch(slug or ""):
            raise HLError("That isn't a backup")
        return slug

    async def verify(self, slug: str) -> dict[str, Any]:
        """Read the backup from start to end. Finds damage, missing encryption and later changes."""
        self._slug(slug)
        self.job = {"label": "Checking the backup", "progress": 0, "stage": ""}
        pipe, sha, size = _Pipe(), hashlib.sha256(), 0
        reader = asyncio.create_task(asyncio.to_thread(inspect, pipe))
        put = lambda chunk: self._put(pipe, chunk)  # noqa: E731
        try:
            async for chunk in self._chunks(slug, sha):
                size += len(chunk)
                await asyncio.to_thread(put, chunk)
        finally:
            await asyncio.to_thread(put, None)
            result = await reader
            self.job = {}
        entry = self.state.setdefault("checks", {}).get(slug, {})
        digest = sha.hexdigest()
        if entry.get("sha256") and entry["sha256"] != digest:
            result.update(ok=False, error="it isn't the same file as when it was made")
        protected = bool(result["info"].get("protected"))
        if result["ok"] and protected and result["plain"]:
            result.update(ok=False, error="it says it's encrypted, but part of it is readable without a password")
        self.state["checks"][slug] = {**entry, "sha256": entry.get("sha256") or digest, "size": size, "ok": result["ok"], "time": iso(),
                                      "encrypted": protected and not result["plain"] and result["encrypted"] > 0, "error": result["error"], "parts": result["parts"]}
        self.save_state()
        if not result["ok"]:
            raise HLError(f"This backup can't be trusted: {result['error']}")
        return self.state["checks"][slug]

    @staticmethod
    def _put(pipe: _Pipe, chunk: bytes | None) -> None:
        while not pipe.closed.is_set():  # once the reader is done or gave up, only the fingerprint still matters
            try:
                pipe.chunks.put(chunk, timeout=0.5)
                return
            except queue.Full:
                continue

    # offsite -------------------------------------------------------------------
    def _dav(self) -> dict[str, str]:
        import base64
        pair = f"{self.cfg['offsite_user']}:{self.secret('offsite_password')}".encode()
        return {"Authorization": "Basic " + base64.b64encode(pair).decode()} if self.cfg["offsite_user"] else {}

    async def copy(self, slug: str) -> str:
        """Upload, then download the copy again and compare it byte for byte."""
        self._slug(slug)
        if not self.cfg["offsite_url"]:
            raise HLError("Enter a WebDAV folder first")
        check = self.state.get("checks", {}).get(slug) or await self.verify(slug)
        if not check.get("ok"):
            raise HLError("HomeLink only copies backups that passed their check")
        if not check.get("encrypted"):
            raise HLError("This backup isn't encrypted, so HomeLink won't send it to another place")
        url = urljoin(self.cfg["offsite_url"], quote(f"homelink_{slug}.tar"))
        self.job = {"label": "Copying offsite", "progress": 0, "stage": ""}
        sha, sent = hashlib.sha256(), False
        try:
            resp = await self.core.http.stream("PUT", url + ".part", data=self._chunks(slug, sha), idle=1800,
                                               headers={**self._dav(), "Content-Length": str(check["size"]), "Content-Type": "application/x-tar"})
            status = resp.status
            resp.release()
            if status in (401, 403):
                raise HLError("The WebDAV server refused the user name or password")
            if status not in (200, 201, 204):
                raise HLError(f"The WebDAV server refused the file (error {status})")
            back, resp = hashlib.sha256(), await self.core.http.stream("GET", url + ".part", headers=self._dav())
            try:
                if resp.status != 200:
                    raise HLError("The copy can't be read back from the WebDAV server")
                with plain_errors("the WebDAV server"):
                    async for chunk in resp.content.iter_chunked(1 << 20):
                        back.update(chunk)
            finally:
                resp.close()
            if not back.hexdigest() == sha.hexdigest() == check["sha256"]:
                raise HLError("The copy is different from the original, so it was removed again")
            moved = await self.core.http.request("MOVE", url + ".part", headers={**self._dav(), "Destination": url, "Overwrite": "T"})
            if moved.status not in (200, 201, 204):
                raise HLError(f"The WebDAV server couldn't finish the copy (error {moved.status})")
            sent = True
        finally:
            self.job = {}
            if not sent:  # never leave half a copy behind
                try:
                    await self.core.http.request("DELETE", url + ".part", headers=self._dav(), timeout=10)
                except HLError:
                    pass
        self.state["checks"][slug]["offsite"] = iso()
        self.save_state()
        return "Copied, and the copy is identical"

    # clean up -------------------------------------------------------------------
    def plan(self, items: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
        """Which backups may go. Only HomeLink's own, and never the newest good one."""
        checks = self.state.get("checks", {})
        mine = [b for b in items if str(b.get("name", "")).startswith(PREFIX)]
        good = [b for b in mine if checks.get(b["slug"], {}).get("ok")]
        if not good:
            return [], "No HomeLink backup has passed its check yet, so nothing is removed."
        keep = {b["slug"] for b in mine[: self.cfg["keep"]]} | {b["slug"] for b in good[:2]}
        return [b for b in mine if b["slug"] not in keep], ""

    async def clean(self, user: str, only: list[str] | None = None) -> str:
        old, reason = self.plan(await self.listing())
        for item in old:
            if only is not None and item["slug"] not in only:
                continue
            await self.core.sup.call("DELETE", f"/backups/{item['slug']}", timeout=120)
            self.state.get("checks", {}).pop(item["slug"], None)
            self.core.audit.log(user, "backup.delete", item["name"])
        self.save_state()
        return reason or f"{len(old)} old backup{'s' if len(old) != 1 else ''} removed"

    # dashboard -----------------------------------------------------------------
    async def check(self) -> tuple[str, str]:
        items = await self.listing()
        if self.state.get("last_error"):
            return ERROR, f"The last backup had a problem: {self.state['last_error']}"
        checks = self.state.get("checks", {})
        good = [b for b in items if checks.get(b["slug"], {}).get("ok")]
        if not good:
            return WARNING, "No backup has been checked yet"
        age = now() - dt.datetime.fromisoformat(good[0]["date"])
        if age > dt.timedelta(days=2) and self.cfg["schedule"]:
            return WARNING, f"The newest good backup is {age.days} days old"
        if self.cfg["offsite_url"] and not checks[good[0]["slug"]].get("offsite"):
            return WARNING, "The newest backup isn't copied offsite yet"
        return OK, f"{len(good)} checked backup{'s' if len(good) != 1 else ''}. The newest is {self._ago(age)} old."

    @staticmethod
    def _ago(age: dt.timedelta) -> str:
        hours = int(age.total_seconds() // 3600)
        return f"{hours // 24} days" if hours >= 48 else f"{hours} hours" if hours >= 2 else "less than 2 hours"

    async def details(self) -> dict[str, Any]:
        items, checks = await self.listing(), self.state.get("checks", {})
        rows = []
        for item in items[:50]:
            seen = checks.get(item["slug"], {})
            status = ("Good, encrypted" if seen.get("encrypted") else "Good, not encrypted") if seen.get("ok") else f"Problem: {seen['error']}" if seen else "Not checked"
            buttons = [{"id": "verify", "label": "Check", "params": {"slug": item["slug"]}}]
            if self.cfg["offsite_url"]:
                buttons.append({"id": "copy", "label": "Copy offsite", "params": {"slug": item["slug"]}})
            if self.cfg["allow_restore"]:
                buttons.append({"id": "restore", "label": "Restore…", "params": {"slug": item["slug"]}, "ask": True})
            size = item.get("size_bytes") or (item.get("size") or 0) * 1048576
            rows.append({"cells": [item.get("name") or item["slug"], when(item.get("date")), human_size(size), status, "Yes" if seen.get("offsite") else "—"], "actions": buttons})
        return {"progress": self.job or None,
                "facts": [fact("Next backup", when(self.state.get("next")) if self.cfg["schedule"] else "Not scheduled"),
                          fact("Last good backup", when(self.state.get("last_good"), "None yet"))],
                "tables": [table("Backups", ["Name", "Made", "Size", "Check", "Offsite"], rows)],
                "notes": ["The check reads the whole file and proves it is complete and encrypted. Only a real restore proves the password opens it, so try one on a spare system."]}

    async def test(self) -> list[dict[str, Any]]:
        steps = [(await attempt("List backups", self.listing(), lambda items: f"{len(items)} backups"))[0]]
        if self.cfg["location"]:
            there = any(self.cfg["location"] in (b.get("location_attributes") or {}) or self.cfg["location"] in (b.get("locations") or []) for b in await self.listing())
            steps.append(step(f"Storage {self.cfg['location']}", there or None, "It has backups on it" if there else "HomeLink sees no backup there yet. Make one to be sure."))
        if self.cfg["offsite_url"]:
            async def dav() -> str:
                url, probe = urljoin(self.cfg["offsite_url"], "homelink-test.txt"), f"HomeLink {iso()}".encode()
                if (r := await self.core.http.request("PUT", url, data=probe, headers=self._dav())).status not in (200, 201, 204):
                    raise HLError(f"Writing failed (error {r.status})")
                same = (await self.core.http.request("GET", url, headers=self._dav())).body == probe
                await self.core.http.request("DELETE", url, headers=self._dav())
                if not same:
                    raise HLError("What was read back is different")
                return "Writing and reading work"
            steps.append((await attempt("Offsite folder", dav(), str))[0])
        return steps

    async def preview(self, action: str, params: dict[str, Any], user: str) -> str:
        if action == "clean":
            old, reason = self.plan(await self.listing())
            if not old:
                raise HLError(reason or "There is nothing to remove")
            return "Permanently delete these backups. This can't be undone.\n" + "\n".join(f"• {b['name']}" for b in old)
        if not self.cfg["allow_restore"]:
            raise HLError("Restoring is turned off in the settings")
        item = next((b for b in await self.listing() if b["slug"] == self._slug(params["slug"])), None)
        if not item:
            raise HLError("That backup doesn't exist")
        parts = self._parts(params)
        if not self.state.get("checks", {}).get(item["slug"], {}).get("ok"):
            raise HLError("Check this backup first")
        what = (["Home Assistant settings"] if parts.get("homeassistant") else []) + parts.get("addons", []) + parts.get("folders", [])
        return (f"Replace these with what is in “{item['name']}”: {', '.join(what)}. Everything changed in them since then is lost, and Home Assistant restarts. "
                "Make a fresh backup first if you're not sure.")

    def _parts(self, params: dict[str, Any]) -> dict[str, Any]:
        apps = [a for a in re.split(r"[,\s]+", str(params.get("apps") or "")) if a]
        folders = [f for f in re.split(r"[,\s]+", str(params.get("folders") or "")) if f]
        if bad := [f for f in folders if f not in ("ssl", "share", "media")]:
            raise HLError(f"{bad[0]} isn't a folder that can be restored here")
        if any("homelink" in a for a in apps) or any(not re.fullmatch(r"[a-z0-9_-]+", a) for a in apps):
            raise HLError("HomeLink can't restore itself. Use Home Assistant's backup page for that.")
        parts: dict[str, Any] = {"homeassistant": bool(params.get("homeassistant"))}
        if apps:
            parts["addons"] = apps
        if folders:
            parts["folders"] = folders
        if not (parts["homeassistant"] or apps or folders):
            raise HLError("Choose something to restore")
        return parts

    async def act(self, action: str, params: dict[str, Any], user: str) -> str:
        if action == "run":
            if self._busy.locked():
                raise HLError("HomeLink is already busy with a backup")
            self.spawn(self._quiet(self.make(user)), "manual")
            return "The backup has started. You can close this page."
        if action == "verify":
            seen = await self.verify(params["slug"])
            return f"Complete, {'encrypted' if seen['encrypted'] else 'but not encrypted'}, {seen['parts']} parts, {human_size(seen['size'])}"
        if action == "copy":
            return await self.copy(params["slug"])
        if action == "clean":
            return await self.clean(user)
        parts = self._parts(params)
        started = await self.core.sup.call("POST", f"/backups/{self._slug(params['slug'])}/restore/partial",
                                           {**parts, "password": self.secret("password"), "background": True}, timeout=120)
        self.spawn(self._quiet(self._wait(started["job_id"], "Restoring")), "restore")
        return "The restore has started. Home Assistant may go away for a few minutes."

    async def _quiet(self, work: Any) -> None:
        try:
            await work
        except HLError as err:
            self.job = {}
            self.core.notify("backups", "Backup problem", self.safe(err), follows=True)
        finally:
            await self.refresh()
