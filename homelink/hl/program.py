"""Runs one of HomeLink's own small programs (WireGuard, TURN) and talks to it. Keys only travel over its private pipe."""
from __future__ import annotations

import asyncio
import itertools
import json
import os
from collections import deque
from typing import Any, Callable

from .util import HLError


class Program:
    def __init__(self, name: str, file: str, safe: Callable[[Any], str]) -> None:
        self.name, self.program = name, os.path.join(os.environ.get("HL_PROGRAMS", "/usr/local/bin"), file)
        self.safe = safe
        self.proc: asyncio.subprocess.Process | None = None
        self.output: deque[str] = deque(maxlen=30)
        self._readers: list[asyncio.Task[None]] = []
        self._waiting: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._ids = itertools.count(1)

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    async def start(self) -> None:
        await self.stop()
        if not os.access(self.program, os.X_OK):
            raise HLError(f"The {self.name} program is missing from this installation")
        self.proc = proc = await asyncio.create_subprocess_exec(
            self.program, env={"PATH": "/usr/bin:/bin"}, cwd="/", limit=4 * 1024 * 1024,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        self._readers = [asyncio.create_task(self._answers(proc)), asyncio.create_task(self._log(proc))]

    async def _answers(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout
        try:
            while line := await proc.stdout.readline():
                try:
                    data = json.loads(line)
                except ValueError:
                    continue
                if (waiting := self._waiting.pop(data.get("id", 0), None)) and not waiting.done():
                    waiting.set_result(data)
        finally:
            for waiting in self._waiting.values():
                if not waiting.done():
                    waiting.set_result({"error": f"{self.name} stopped"})
            self._waiting.clear()

    async def _log(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stderr
        while line := await proc.stderr.readline():
            self.output.append(self.safe(line.decode("utf-8", "replace").rstrip())[:300])

    async def ask(self, op: str, timeout: float = 15, **values: Any) -> dict[str, Any]:
        if not self.running or not self.proc or not self.proc.stdin:
            raise HLError(f"{self.name} isn't running")
        number = next(self._ids)
        waiting = self._waiting[number] = asyncio.get_running_loop().create_future()
        try:
            self.proc.stdin.write(json.dumps({"id": number, "op": op, **values}).encode() + b"\n")
            await self.proc.stdin.drain()
            answer = await asyncio.wait_for(waiting, timeout)
        except TimeoutError as err:  # before OSError, which it is a kind of
            raise HLError(f"{self.name} didn't answer in time") from err
        except (OSError, RuntimeError) as err:
            raise HLError(f"{self.name} stopped") from err
        finally:
            self._waiting.pop(number, None)
        if answer.get("error"):
            raise HLError(f"{self.name} said: {self.safe(answer['error'])}")
        return answer

    async def stop(self) -> None:
        proc, self.proc = self.proc, None
        if proc and proc.returncode is None:
            if proc.stdin:
                proc.stdin.close()  # it ends by itself when nobody is there
            try:
                await asyncio.wait_for(proc.wait(), 3)
            except TimeoutError:
                proc.kill()
                await proc.wait()
        for task in self._readers:
            task.cancel()
        if self._readers:
            await asyncio.gather(*self._readers, return_exceptions=True)
        self._readers = []
