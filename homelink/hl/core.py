"""Ties the modules, storage and connections together."""
from __future__ import annotations

import asyncio
import copy
import logging
import os
import time
from collections import deque
from pathlib import Path
from typing import Any

from .audit import Audit
from .ha import HomeAssistant, Supervisor
from .listener import Listener
from .modules import ALL
from .modules.base import DISABLED, ERROR, OK, STARTING, WARNING, Module, step
from .net import Guard, Http
from .store import Store
from .util import HLError, redact_text

log = logging.getLogger("homelink")


class RedactingHandler(logging.Handler):
    """Keeps recent log lines for the dashboard, and prints them, both without secrets."""

    def __init__(self, core: Core) -> None:
        super().__init__()
        self.core = core

    def emit(self, record: logging.LogRecord) -> None:
        try:
            text = f"{time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(record.created))} {record.levelname} {record.name}: {record.getMessage()}"
            if record.exc_info and record.exc_info[0]:
                text += f" ({record.exc_info[0].__name__}: {record.exc_info[1]})"
            text = redact_text(text, self.core.store.known_secrets())
            self.core.log_lines.append(text)
            print(text, flush=True)
        except Exception:  # noqa: BLE001 - logging must never break the app
            pass


class Core:
    def __init__(self, data: Path, *, guard: Guard | None = None, poll: float = 1.0) -> None:
        self.store = Store(data)
        self.audit = Audit(data, self.store.known_secrets)
        self.log_lines: deque[str] = deque(maxlen=1000)
        self.poll = poll
        self.began = time.monotonic()
        allow = [n for n in os.environ.get("HL_TEST_ALLOW_NET", "").split(",") if n]
        self.guard = guard or Guard(allow)
        self.extra_ca: list[str] = [p for p in os.environ.get("HL_TEST_CA", "").split(",") if p]
        self.http = Http(self.guard)
        self.sup = Supervisor()
        self.ha = HomeAssistant(self.sup)
        self.hostname, self._known = "homelink", False
        self.modules: dict[str, Module] = {cls.id: cls(self) for cls in ALL}
        self.listener = Listener(self)
        self.alerts: dict[str, tuple[float, str]] = {}
        self.background: set[asyncio.Task[Any]] = set()
        self.pending: dict[str, asyncio.TimerHandle] = {}
        self.stopping = False
        self._changing = asyncio.Lock()

    def module(self, ident: str) -> Any:
        if ident not in self.modules:
            raise HLError("That module doesn't exist")
        return self.modules[ident]

    async def learn(self) -> None:
        """Ask the Supervisor for our own address. Tried again later when it isn't ready yet."""
        if self._known:
            return
        try:
            info = await self.sup.call("GET", "/addons/self/info")
            self.hostname = info.get("hostname") or self.hostname
            self.listener.shown_port = (info.get("network") or {}).get("8098/tcp") or "(port 8098 is closed)"
            self._known = True
        except HLError as err:
            log.warning("%s", err)

    async def start(self) -> None:
        await self.learn()
        for module in self.modules.values():
            await module.start()

    def restart_soon(self, module: Module) -> None:
        async def again() -> None:
            await asyncio.sleep(60 * self.poll)
            async with self._changing:
                if module.crashed:
                    await module.stop()
                    await module.start()
        self.keep(asyncio.create_task(again()))

    def keep(self, task: asyncio.Task[Any]) -> None:
        self.background.add(task)
        task.add_done_callback(self.background.discard)

    async def stop(self) -> None:
        self.stopping = True
        await asyncio.gather(*(module.stop() for module in self.modules.values()), return_exceptions=True)
        await self.listener.sync()
        for handle in self.pending.values():
            handle.cancel()
        for task in list(self.background):
            task.cancel()
        await self.http.close()
        await self.sup.close()

    # settings ----------------------------------------------------------------
    def clean(self, module: Module, given: dict[str, Any], partial: bool = False) -> dict[str, Any]:
        """Check one module's settings. Unknown keys are refused, so nothing odd is ever stored."""
        fields = {f.key: f for f in module.fields if f.type != "secret"}
        if unknown := set(given) - set(fields):
            if not partial:
                raise HLError(f"Unknown setting: {', '.join(sorted(unknown))}")
        current = {} if partial else module.cfg
        out = {k: f.clean(given.get(k, current.get(k, copy.copy(f.default)))) for k, f in fields.items()}
        return module.validate(out)

    async def configure(self, ident: str, values: dict[str, Any], secrets: dict[str, Any], enabled: bool | None, user: str) -> None:
        module = self.module(ident)
        async with self._changing:
            config = self.clean(module, values)
            if reason := module.busy():
                raise HLError(reason)
            allowed = {f.key for f in module.fields if f.type == "secret"}
            for key, value in secrets.items():
                if key not in allowed or not isinstance(value, str) or len(value) > 5000 or any(ord(c) < 32 for c in value):
                    raise HLError("That password or key can't be used")
            if enabled is False and module.always_on:
                raise HLError(f"{module.name} can't be turned off")
            await module.stop()
            for key, value in secrets.items():
                self.store.set_secret(ident, key, value.strip())
            self.store.update(ident, enabled=enabled, config=config)
            for other in (module, *self.modules.values()):  # this may be just what another module was waiting for
                await other.start()
        self.audit.log(user, "settings.save", ident, enabled=self.store.enabled(ident), secrets_changed=sorted(secrets))

    async def apply(self, settings: dict[str, Any]) -> None:
        """Replace all settings, restarting only what changed."""
        async with self._changing:
            old = copy.deepcopy(self.store.settings["modules"])
            changed = [i for i in self.modules if old.get(i) != settings["modules"].get(i)]
            for ident in changed:
                if reason := self.modules[ident].busy():
                    raise HLError(reason)
            for ident in changed:
                await self.modules[ident].stop()
            self.store.replace(settings)
            for ident in changed:
                await self.modules[ident].start()

    # actions --------------------------------------------------------------------
    async def run_test(self, module: Module) -> list[dict[str, Any]]:
        if need := module.missing():
            return [step("Settings", False, need)]
        try:
            async with asyncio.timeout(240):
                return await module.test()
        except HLError as err:
            return [step("Test", False, module.safe(err))]
        except TimeoutError:
            return [step("Test", False, "It took too long")]
        except Exception as err:  # noqa: BLE001
            module.log.exception("The test went wrong")
            return [step("Test", False, f"HomeLink got an answer it doesn't understand ({type(err).__name__})")]

    # alerts ------------------------------------------------------------------------
    def health_changed(self, module: Module, old: str, state: str, message: str) -> None:
        log.log(logging.INFO if state in (OK, DISABLED, STARTING) else logging.WARNING, "%s: %s (%s)", module.name, message, state)
        if self.stopping or state in (STARTING,):
            return
        if waiting := self.pending.pop(module.id, None):
            waiting.cancel()
        if state in (ERROR, WARNING):
            # Only tell about a problem that lasts. A short hiccup, or a restart of Home Assistant, isn't worth a message.
            self.pending[module.id] = asyncio.get_running_loop().call_later(150 * self.poll, self._tell, module)
        elif module.id in self.alerts:
            del self.alerts[module.id]
            if state == OK:
                self.notify(f"{module.id}_ok", f"{module.name} works again", message)
                self.alerts.pop(f"{module.id}_ok", None)

    def _tell(self, module: Module) -> None:
        self.pending.pop(module.id, None)
        if module.health.state in (ERROR, WARNING) and not self.stopping:
            self.notify(module.id, f"{module.name} needs attention", module.health.message)

    def notify(self, key: str, title: str, message: str) -> None:
        """Alert once. The same alert stays quiet for a while, so a flapping service can't flood you."""
        cfg = self.modules["security"].cfg
        last, text = self.alerts.get(key, (-1e9, ""))
        if text == message and time.monotonic() - last < cfg["quiet_minutes"] * 60:
            return
        self.alerts[key] = (time.monotonic(), message)
        self.keep(asyncio.create_task(self.send_alert(title, message, key)))

    async def send_alert(self, title: str, message: str, key: str) -> None:
        cfg = self.modules["security"].cfg
        message = redact_text(message, self.store.known_secrets())
        try:
            if cfg["notify"]:
                await self.ha.service("persistent_notification", "create", {"title": title, "message": message, "notification_id": f"homelink_{key}"})
            if cfg["phone"]:
                await self.ha.service("notify", cfg["phone"], {"title": title, "message": message})
        except HLError as err:
            log.warning("The alert couldn't be sent: %s", err)

    def writable(self) -> bool:
        probe = self.store.root / ".probe"
        try:
            probe.write_text("ok")
            probe.unlink()
            return True
        except OSError:
            return False
