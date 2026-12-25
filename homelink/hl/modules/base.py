"""What every HomeLink module has in common."""
from __future__ import annotations

import asyncio
import logging
import random
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Awaitable, Callable, ClassVar, Coroutine

from ..util import HLError, iso, redact_text

if TYPE_CHECKING:
    from ..core import Core

DISABLED, SETUP, STARTING, OK, WARNING, ERROR = "disabled", "needs_setup", "starting", "ok", "warning", "error"


@dataclass(frozen=True)
class Field:
    """One setting. The dashboard builds its form from these."""
    key: str
    label: str
    type: str = "str"          # str, int, bool, select, list, secret, url, host, time, choice (a list that HomeLink asks for, see choices)
    default: Any = ""
    help: str = ""
    options: tuple[tuple[str, str], ...] = ()
    min: int | None = None
    max: int | None = None

    def clean(self, value: Any) -> Any:
        if self.type == "bool":
            if not isinstance(value, bool):
                raise HLError(f"{self.label}: choose on or off")
            return value
        if self.type == "int":
            try:
                number = int(value)
            except (TypeError, ValueError) as err:
                raise HLError(f"{self.label}: enter a whole number") from err
            if isinstance(value, bool) or (self.min is not None and number < self.min) or (self.max is not None and number > self.max):
                raise HLError(f"{self.label}: enter a number from {self.min} to {self.max}")
            return number
        if self.type == "select":
            if value not in [o[0] for o in self.options]:
                raise HLError(f"{self.label}: choose one of the listed options")
            return value
        if self.type == "list":
            items = value if isinstance(value, list) else str(value or "").splitlines()
            out = [str(i).strip()[:500] for i in items if str(i).strip()]
            if len(out) > 100:
                raise HLError(f"{self.label}: that's too many lines")
            return out
        text = str(value or "").strip()
        if len(text) > 4000 or any(ord(c) < 32 for c in text):
            raise HLError(f"{self.label}: contains characters that can't be used")
        if self.type == "time" and text:
            hour, _, minute = text.partition(":")
            if not (hour.isdigit() and minute.isdigit() and len(minute) == 2 and int(hour) < 24 and int(minute) < 60):
                raise HLError(f"{self.label}: use a time like 03:30")
        return text


@dataclass(frozen=True)
class Action:
    """A button. Actions with confirm=True show what will happen and wait for a yes."""
    id: str
    label: str
    fields: tuple[Field, ...] = ()
    confirm: bool = False
    danger: bool = False
    needs_enabled: bool = True
    row: bool = False          # only offered on a table row
    help: str = ""


@dataclass
class Health:
    state: str = DISABLED
    message: str = "Turned off"
    since: str = field(default_factory=iso)
    checked: str = ""


class Module:
    id: ClassVar[str] = ""
    tab: ClassVar[str] = ""
    name: ClassVar[str] = ""
    about: ClassVar[str] = ""
    rollback: ClassVar[str] = "Turn this off. HomeLink stops its work and changes nothing else."
    fields: ClassVar[tuple[Field, ...]] = ()
    actions: ClassVar[tuple[Action, ...]] = ()
    check_every: ClassVar[float] = 300
    always_on: ClassVar[bool] = False

    def __init__(self, core: Core) -> None:
        self.core = core
        self.log = logging.getLogger(f"homelink.{self.id}")
        self.health = Health()
        self.tasks: set[asyncio.Task[Any]] = set()
        self.state: dict[str, Any] = core.store.load_state(self.id)
        self.running = False
        self.crashed = ""

    # settings ----------------------------------------------------------
    @property
    def cfg(self) -> dict[str, Any]:
        saved = self.core.store.config(self.id)
        return {f.key: saved.get(f.key, f.default if not isinstance(f.default, list) else list(f.default)) for f in self.fields if f.type != "secret"}

    def secret(self, key: str) -> str:
        return self.core.store.secret(self.id, key)

    def validate(self, cfg: dict[str, Any]) -> dict[str, Any]:
        """Check settings that depend on each other. Raise HLError when something is wrong."""
        return cfg

    def missing(self) -> str:
        """What still has to be filled in before the module can work, or an empty string."""
        return ""

    def save_state(self) -> None:
        self.core.store.save_state(self.id, self.state)

    # life cycle ----------------------------------------------------------
    async def on_start(self) -> None:
        """Start workers. Only called while the module is on and fully set up."""

    async def on_stop(self) -> None:
        """Clean up after the workers have been cancelled."""

    def busy(self) -> str:
        """Work that must not be cut off by a change of settings, or an empty string."""
        return ""

    async def start(self) -> None:
        if self.running or not (self.always_on or self.core.store.enabled(self.id)):
            return
        if need := self.missing():
            self.set_health(SETUP, need)
            return
        self.running, self.crashed = True, ""
        self.set_health(STARTING, "Starting")
        try:
            await self.on_start()
        except HLError as err:
            self.crashed = str(err)
            self.core.restart_soon(self)
        except Exception as err:  # noqa: BLE001 - one broken module must not stop the others
            self.log.exception("Couldn't start")
            self.crashed = f"It couldn't start ({type(err).__name__})"
            self.core.restart_soon(self)
        if self.crashed:
            self.set_health(ERROR, self.crashed)
        self.spawn(self._check_loop(), "check")

    async def stop(self) -> None:
        self.running = False
        for task in list(self.tasks):
            task.cancel()
        if self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks.clear()
        await self.on_stop()
        self.set_health(DISABLED, "Turned off")

    def spawn(self, coro: Coroutine[Any, Any, Any], name: str) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro, name=f"{self.id}-{name}")
        self.tasks.add(task)
        task.add_done_callback(self._done)
        return task

    def _done(self, task: asyncio.Task[Any]) -> None:
        self.tasks.discard(task)
        if not task.cancelled() and (err := task.exception()):
            self.log.error("%s stopped", task.get_name(), exc_info=err)
            self.crashed = f"Something went wrong ({type(err).__name__}). HomeLink starts it again in a minute."
            self.set_health(ERROR, self.crashed)
            self.core.restart_soon(self)

    async def every(self, seconds: float, work: Callable[[], Awaitable[Any]], first: float = 0) -> None:
        """Repeat work, and back off after errors instead of hammering a broken service."""
        await asyncio.sleep(first)
        failures = 0
        while True:
            try:
                await work()
                failures = 0
            except HLError as err:
                failures += 1
                self.log.info("%s", self.safe(err))
            except Exception:  # noqa: BLE001 - an odd answer from outside must not end the loop
                failures += 1
                self.log.exception("A check went wrong")
            await asyncio.sleep(min(seconds * 2 ** min(failures, 4), max(seconds, 3600)) * random.uniform(0.95, 1.05))

    async def check(self) -> tuple[str, str]:
        """Return (state, message) for the health display."""
        return OK, "Running"

    async def _check_loop(self) -> None:
        while True:
            await self.refresh()
            await asyncio.sleep(self.check_every)

    async def refresh(self) -> None:
        try:
            async with asyncio.timeout(120):
                state, message = await self.check()
        except HLError as err:
            state, message = ERROR, str(err)
        except TimeoutError:
            state, message = ERROR, "The check took too long"
        except Exception as err:  # noqa: BLE001 - show it, log it, and keep checking
            self.log.exception("The check went wrong")
            state, message = ERROR, f"HomeLink got an answer it doesn't understand ({type(err).__name__}). See Diagnostics."
        if self.crashed:
            state, message = ERROR, self.crashed
        self.health.checked = iso()
        self.set_health(state, message)

    def set_health(self, state: str, message: str) -> None:
        old = self.health.state
        message = self.safe(message)
        if (state, message) != (old, self.health.message):
            self.health = Health(state, message, iso() if state != old else self.health.since, self.health.checked)
        if state != old:
            self.core.health_changed(self, old, state, message)

    # helpers -----------------------------------------------------------
    def safe(self, text: Any) -> str:
        return redact_text(text, self.core.store.known_secrets())

    # what the dashboard shows ----------------------------------------------
    async def details(self) -> dict[str, Any]:
        """Facts, tables and notes for the module's card."""
        return {}

    async def choices(self, key: str) -> list[dict[str, str]]:
        """What a field of type choice offers: value, label and group. Empty means that you can type anything."""
        return []

    async def test(self) -> list[dict[str, Any]]:
        """Connection test: a list of steps with ok (True, False or None for “can't tell”) and detail."""
        state, message = await self.check()
        return [step("Check", state == OK, message)]

    async def preview(self, action: str, params: dict[str, Any], user: str) -> str:
        """What a confirmed action is about to do, in plain words."""
        return ""

    async def act(self, action: str, params: dict[str, Any], user: str) -> dict[str, Any] | str | None:
        raise HLError("That action doesn't exist")


def step(name: str, ok: bool | None, detail: str = "") -> dict[str, Any]:
    return {"name": name, "ok": ok, "detail": detail}


async def attempt(name: str, work: Awaitable[Any], show: Callable[[Any], str] | None = None) -> tuple[dict[str, Any], Any]:
    """Run one test step and turn a failure into a readable line."""
    try:
        value = await work
    except HLError as err:
        return step(name, False, str(err)), None
    return step(name, True, show(value) if show else ""), value


def fact(label: str, value: Any) -> list[Any]:
    return [label, "—" if value in (None, "") else value if isinstance(value, dict) else str(value)]


def when(moment: str | None, none: str = "—") -> dict[str, str] | str:
    """A moment in time. The dashboard shows it in the reader's own time zone."""
    return {"time": moment} if moment else none


def table(title: str, columns: list[str], rows: list[dict[str, Any]], empty: str = "Nothing here yet") -> dict[str, Any]:
    """rows: {"cells": [...], "actions": [{"id", "label", "params"}]}"""
    return {"title": title, "columns": columns, "rows": rows, "empty": empty}
