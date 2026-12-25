"""Webhooks: signed messages from other services, passed on as Home Assistant events."""
from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import hmac
import json
import re
import secrets
import time
import uuid
from collections import OrderedDict, deque
from typing import Any

from aiohttp import web

from ..util import HLError, iso
from .base import ERROR, OK, WARNING, Action, Field, Module, fact, step, table, when

EVENT = "homelink_webhook"
WINDOW = 300
RETRY = (5, 15, 60, 300, 900, 3600)


class RateLimit:
    """At most `limit` requests per minute for each key."""

    def __init__(self) -> None:
        self.seen: OrderedDict[str, deque[float]] = OrderedDict()

    def allow(self, key: str, limit: int) -> bool:
        times = self.seen.setdefault(key, deque())
        self.seen.move_to_end(key)
        while len(self.seen) > 5000:
            self.seen.popitem(last=False)
        moment = time.monotonic()
        while times and moment - times[0] > 60:
            times.popleft()
        if len(times) >= limit:
            return False
        times.append(moment)
        return True


class Webhooks(Module):
    id, tab, name = "webhooks", "webhooks", "Webhooks"
    about = "Lets other services send signed messages to Home Assistant. Each message becomes a homelink_webhook event you can use in automations."
    rollback = "Turn this off, or remove one webhook. Its address stops working right away."
    always_on = False
    check_every = 60
    fields = (
        Field("per_minute", "Messages per minute, per webhook", "int", 60, min=1, max=1000),
        Field("max_kb", "Largest message in KB", "int", 64, min=1, max=1024),
        Field("base_url", "Public address of the webhook port", "url", help="Only used to show you the full link. Leave empty if nothing outside your home needs it."),
    )
    actions = (
        Action("add", "Add webhook", (
            Field("name", "Name"),
            Field("auth", "How senders prove who they are", "select", "hmac", options=(("hmac", "HomeLink signature (safest)"), ("github", "GitHub signature"), ("bearer", "Secret in the Authorization header"))))),
        Action("remove", "Remove", (Field("id", "Webhook"),), confirm=True, danger=True, row=True),
        Action("rotate", "New secret", (Field("id", "Webhook"),), confirm=True, row=True),
        Action("send_test", "Send test", (Field("id", "Webhook"),), row=True),
        Action("retry", "Try failed messages again"),
        Action("drop", "Delete failed messages", confirm=True, danger=True),
    )

    def __init__(self, core: Any) -> None:
        super().__init__(core)
        self.limits = RateLimit()
        self.state.setdefault("hooks", {})
        self.state.setdefault("queue", [])
        self.state.setdefault("failed", [])
        self.state.setdefault("log", [])
        self.seen: OrderedDict[str, tuple[float, str]] = OrderedDict((k, (t, d)) for k, t, d in self.state.get("seen", []))
        self._wake = asyncio.Event()
        self._saving: asyncio.TimerHandle | None = None

    async def on_start(self) -> None:
        self.spawn(self._deliver(), "deliver")
        await self.core.listener.sync()

    async def on_stop(self) -> None:
        if self._saving:
            self._save()
        await self.core.listener.sync()

    # receiving ------------------------------------------------------------
    async def receive(self, request: web.Request) -> web.Response:
        ident, cfg = request.match_info["id"], self.cfg
        hook = self.state["hooks"].get(ident)
        peer = self.core.listener.sender(request)
        if not self.running or not self.limits.allow(f"ip:{peer}", cfg["per_minute"] * 4):
            return web.json_response({"error": "try later"}, status=429 if self.running else 404)
        limit = cfg["max_kb"] * 1024
        if (request.content_length or 0) > limit:
            return web.json_response({"error": "too large"}, status=413)
        try:
            async with asyncio.timeout(20):
                body = await request.content.read(limit + 1)
                while len(body) <= limit and (more := await request.content.read(limit + 1 - len(body))):
                    body += more
        except TimeoutError:
            return web.json_response({"error": "too slow"}, status=408)
        if len(body) > limit:
            return web.json_response({"error": "too large"}, status=413)
        # An unknown webhook gets the same answer as a wrong signature, so addresses can't be guessed.
        secret = self.secret(f"hook_{ident}") if hook else secrets.token_hex(32)
        reason = self.verify((hook or {"auth": "hmac"})["auth"], secret, request.headers, body)
        if not hook or reason:
            if self.limits.allow(f"log:{peer}", 5):  # an attacker must not be able to push everything else out of the record
                self.core.audit.log(peer, "webhook.refused", ident[:40], "refused", reason=reason or "unknown webhook")
            return web.json_response({"error": "not authorised"}, status=401)
        if not self.limits.allow(f"hook:{ident}", cfg["per_minute"]):
            return web.json_response({"error": "too many messages"}, status=429, headers={"Retry-After": "60"})
        key = request.headers.get("Idempotency-Key") or request.headers.get("X-GitHub-Delivery")
        key = f"key:{ident}:{key[:200]}" if key else ""
        if key and (old := self._remembered(key)):
            return web.json_response({"id": old, "status": "already received"}, status=200)
        stamp = ""
        if hook["auth"] == "hmac":
            stamp = "sig:" + hashlib.sha256(request.headers["X-HomeLink-Signature"].encode()).hexdigest()
            if self._remembered(stamp):
                self.core.audit.log(peer, "webhook.refused", hook["name"], "refused", reason="sent twice")
                return web.json_response({"error": "already used"}, status=409)
        delivery = uuid.uuid4().hex
        try:
            payload: Any = json.loads(body, parse_constant=self._no_nan) if body else None
        except (ValueError, RecursionError):
            payload = body.decode("utf-8", "replace")
        self.state["queue"].append({"id": delivery, "hook": ident, "name": hook["name"], "payload": payload, "received": iso(), "tries": 0, "due": 0,
                                    "event": request.headers.get("X-GitHub-Event", "")[:60]})
        if len(self.state["queue"]) > 500:
            self.state["queue"].pop()
            return web.json_response({"error": "queue is full"}, status=503, headers={"Retry-After": "60"})
        for mark in (key, stamp):
            if mark:
                self.seen[mark] = (time.time(), delivery)
        while len(self.seen) > 2000:
            self.seen.popitem(last=False)
        hook["count"], hook["last"] = hook.get("count", 0) + 1, iso()
        self._save()
        self._wake.set()
        return web.json_response({"id": delivery, "status": "accepted"}, status=202)

    def _remembered(self, key: str) -> str:
        # An old signature is refused for its age, so it only has to be remembered for as long as it would be accepted.
        for old in [k for k, (t, _) in self.seen.items() if time.time() - t > (3 * WINDOW if k.startswith("sig:") else 86400)]:
            del self.seen[old]
        return self.seen.get(key, (0, ""))[1]

    @staticmethod
    def _no_nan(_name: str) -> Any:
        raise ValueError("NaN and Infinity aren't JSON")

    def _save_soon(self) -> None:
        """After a delivery one save per second is enough. At worst a message is delivered twice, with the same delivery_id."""
        if not self._saving:
            self._saving = asyncio.get_running_loop().call_later(1, self._save)

    def _save(self) -> None:
        if self._saving:
            self._saving.cancel()
            self._saving = None
        self.state["seen"] = [[k, t, d] for k, (t, d) in self.seen.items()]
        self.save_state()

    @staticmethod
    def sign(secret: str, stamp: str, body: bytes) -> str:
        return "sha256=" + hmac.new(secret.encode(), stamp.encode() + b"." + body, hashlib.sha256).hexdigest()

    @classmethod
    def verify(cls, auth: str, secret: str, headers: Any, body: bytes) -> str:
        """Return why a message is refused, or an empty string."""
        if not secret:
            return "no secret"
        if auth == "bearer":
            given = headers.get("Authorization", "")
            return "" if hmac.compare_digest(given.encode(), f"Bearer {secret}".encode()) else "wrong secret"
        if auth == "github":
            want = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
            return "" if hmac.compare_digest(headers.get("X-Hub-Signature-256", "").encode(), want.encode()) else "wrong signature"
        stamp = headers.get("X-HomeLink-Timestamp", "")
        if not re.fullmatch(r"\d{9,11}", stamp):
            return "no timestamp"
        if not hmac.compare_digest(headers.get("X-HomeLink-Signature", "").encode(), cls.sign(secret, stamp, body).encode()):
            return "wrong signature"
        return "" if abs(time.time() - int(stamp)) <= WINDOW else "too old"

    # delivering -------------------------------------------------------------
    async def _deliver(self) -> None:
        while True:
            self._wake.clear()
            due = [m for m in self.state["queue"] if m["due"] <= time.time()]
            if due and not await self._ready():
                self._postpone(due)
                due = []
            for message in due:
                await self._send(message)
            waits = [m["due"] - time.time() for m in self.state["queue"]]
            try:
                await asyncio.wait_for(self._wake.wait(), max(0.05, min(waits)) if waits else None)
            except TimeoutError:
                pass

    async def _ready(self) -> bool:
        try:
            return await self.core.ha.running()
        except HLError:
            return False

    def _postpone(self, messages: list[dict[str, Any]]) -> None:
        """Home Assistant is away or still starting. Waiting for that doesn't count as a failed try, but after a day it's over."""
        for message in messages:
            if time.time() - dt.datetime.fromisoformat(message["received"]).timestamp() > 86400:
                self._give_up(message, "Home Assistant was away for a whole day")
            else:
                message["due"] = time.time() + 10 * self.core.poll

    def _give_up(self, message: dict[str, Any], why: str) -> None:
        self.state["queue"].remove(message)
        self.state["failed"] = [*self.state["failed"], message][-100:]
        self.core.audit.log("HomeLink", "webhook.failed", message["name"], "failed", error=why)
        self._save_soon()

    async def _send(self, message: dict[str, Any]) -> None:
        try:
            await self.core.ha.fire(EVENT, {"webhook": message["name"], "webhook_id": message["hook"], "delivery_id": message["id"],
                                            "event": message["event"], "received": message["received"], "payload": message["payload"]})
        except HLError as err:
            message["tries"] += 1
            message["error"] = self.safe(err)
            if message["tries"] > len(RETRY):
                self._give_up(message, str(err))
            else:
                message["due"] = time.time() + RETRY[message["tries"] - 1] * self.core.poll
        else:
            self.state["queue"].remove(message)
            self.state["log"] = [*self.state["log"], {"id": message["id"], "name": message["name"], "time": iso(), "tries": message["tries"] + 1}][-50:]
        self._save_soon()

    # dashboard -----------------------------------------------------------------
    def link(self, ident: str) -> str:
        base = self.cfg["base_url"].rstrip("/") or f"http://<your Home Assistant address>:{self.core.listener.shown_port}"
        return f"{base}/hook/{ident}"

    async def check(self) -> tuple[str, str]:
        if self.core.listener.error:
            return ERROR, self.core.listener.error
        if self.state["failed"]:
            return WARNING, f"{len(self.state['failed'])} messages couldn't be delivered"
        waiting = len(self.state["queue"])
        hooks = len(self.state["hooks"])
        return OK, f"{hooks} webhook{'s' if hooks != 1 else ''}" + (f", {waiting} messages waiting" if waiting else "")

    async def details(self) -> dict[str, Any]:
        kinds = {"hmac": "HomeLink signature", "github": "GitHub signature", "bearer": "Secret in header"}
        return {"facts": [fact("Event name", EVENT), fact("Waiting", len(self.state["queue"])), fact("Failed", len(self.state["failed"]))],
                "tables": [table("Webhooks", ["Name", "Link", "Proof", "Received", "Last"], [
                    {"cells": [h["name"], self.link(i), kinds[h["auth"]], h.get("count", 0), when(h.get("last"))],
                     "actions": [{"id": a, "label": label, "params": {"id": i}} for a, label in (("send_test", "Send test"), ("rotate", "New secret"), ("remove", "Remove"))]}
                    for i, h in sorted(self.state["hooks"].items(), key=lambda x: x[1]["name"].lower())], "No webhooks yet"),
                    table("Last delivered", ["Webhook", "Time", "Tries"], [{"cells": [e["name"], when(e["time"]), e["tries"]]} for e in self.state["log"][-10:][::-1]])],
                "notes": ["The webhook port is closed to your network until you set a number for port 8098 on the app's Configuration page. A tunnel inside Home Assistant can reach it without that."]}

    async def test(self) -> list[dict[str, Any]]:
        return [step("Listening", self.core.listener.running, self.core.listener.error or f"Port {self.core.listener.port}"),
                step("Messages waiting", not self.state["queue"], str(len(self.state["queue"])))]

    def _hook(self, ident: str) -> dict[str, Any]:
        if ident not in self.state["hooks"]:
            raise HLError("That webhook doesn't exist")
        return self.state["hooks"][ident]

    async def preview(self, action: str, params: dict[str, Any], user: str) -> str:
        if action == "drop":
            return f"Delete {len(self.state['failed'])} undelivered messages. This can't be undone."
        name = self._hook(params["id"])["name"]
        return f"Remove “{name}”. Services that use it get an error from now on." if action == "remove" else f"Make a new secret for “{name}”. The old one stops working right away."

    async def act(self, action: str, params: dict[str, Any], user: str) -> dict[str, Any] | str:
        if action == "add":
            name = str(params.get("name", "")).strip()[:60]
            if not name or any(h["name"] == name for h in self.state["hooks"].values()):
                raise HLError("Give the webhook a name that isn't used yet")
            ident, secret = secrets.token_urlsafe(12), secrets.token_urlsafe(32)
            self.core.store.set_secret(self.id, f"hook_{ident}", secret)
            self.state["hooks"][ident] = {"name": name, "auth": params["auth"], "created": iso()}
            self._save()
            return {"message": f"“{name}” is ready. This secret is shown only once.", "secret": secret, "link": self.link(ident)}
        if action in ("retry", "drop"):
            messages, self.state["failed"] = self.state["failed"], []
            if action == "retry":
                self.state["queue"] += [{**m, "tries": 0, "due": 0, "received": iso()} for m in messages]
                self._wake.set()
            self._save()
            return f"{len(messages)} messages {'are being sent again' if action == 'retry' else 'deleted'}"
        ident = params["id"]
        hook = self._hook(ident)
        if action == "remove":
            del self.state["hooks"][ident]
            self.core.store.set_secret(self.id, f"hook_{ident}", "")
            self._save()
            return f"“{hook['name']}” is removed"
        if action == "rotate":
            secret = secrets.token_urlsafe(32)
            self.core.store.set_secret(self.id, f"hook_{ident}", secret)
            return {"message": f"“{hook['name']}” has a new secret. It is shown only once.", "secret": secret, "link": self.link(ident)}
        self.state["queue"].append({"id": uuid.uuid4().hex, "hook": ident, "name": hook["name"], "payload": {"test": True}, "received": iso(), "tries": 0, "due": 0, "event": "test"})
        self._save()
        self._wake.set()
        return "A test message is on its way. Listen for homelink_webhook under Developer tools → Events."
