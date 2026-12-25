"""The small AI inside HomeLink: llama.cpp (the engine that Ollama is built on) with one small model."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import tempfile
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncGenerator, Callable
from urllib.parse import urljoin, urlsplit

import aiohttp

from .net import PUBLIC, plain_errors
from .util import HLError, human_size

CONTEXT = 4096


@dataclass(frozen=True)
class Model:
    """A model file at a fixed version, with its fingerprint. Nothing else is ever loaded."""
    name: str
    repo: str
    revision: str
    file: str
    size: int
    sha256: str
    memory: int  # megabytes it needs while it runs

    @property
    def url(self) -> str:
        return f"https://huggingface.co/{self.repo}/resolve/{self.revision}/{self.file}"


MODELS = {
    "tiny": Model("Qwen3 0.6B", "Qwen/Qwen3-0.6B-GGUF", "23749fefcc72300e3a2ad315e1317431b06b590a", "Qwen3-0.6B-Q8_0.gguf",
                  639446688, "9465e63a22add5354d9bb4b99e90117043c7124007664907259bd16d043bb031", 1300),
    "small": Model("Qwen3 1.7B", "unsloth/Qwen3-1.7B-GGUF", "d7f544eead698dbd1f15126ef60b45a1e1933222", "Qwen3-1.7B-Q4_K_M.gguf",
                   1107409472, "b139949c5bd74937ad8ed8c8cf3d9ffb1e99c866c823204dc42c0d91fa181897", 2000),
    "better": Model("Qwen3 4B", "unsloth/Qwen3-4B-Instruct-2507-GGUF", "a06e946bb6b655725eafa393f4a9745d460374c9", "Qwen3-4B-Instruct-2507-Q4_K_M.gguf",
                    2497281120, "3605803b982cb64aead44f6c1b2ae36e3acdb41d8e46c8a94c6533bc4c67e597", 3900),
}


def free_memory() -> int | None:
    """Megabytes that programs can still get."""
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError):
        pass
    return None


def fast_processor() -> bool | None:
    """Without AVX2 answers take several times longer. Virtual machines often hide it."""
    if os.uname().machine != "x86_64":
        return None
    try:
        return " avx2 " in Path("/proc/cpuinfo").read_text()
    except OSError:
        return None


class Engine:
    def __init__(self, folder: Path, log: Any, safe: Callable[[Any], str]) -> None:
        self.folder, self.log, self.safe = folder, log, safe
        self.program = os.environ.get("HL_LLAMA", "/usr/local/lib/homelink-ai/llama-server")
        self.proc: asyncio.subprocess.Process | None = None
        self.loaded: Model | None = None
        self.output: deque[str] = deque(maxlen=120)
        self.used = 0.0
        self.speed = 0.0
        self._home: tempfile.TemporaryDirectory[str] | None = None
        self._session: aiohttp.ClientSession | None = None
        self._starting = asyncio.Lock()
        self._reader: asyncio.Task[None] | None = None

    # files ---------------------------------------------------------------------
    def path(self, model: Model) -> Path:
        return self.folder / model.file

    def have(self, model: Model) -> bool:
        try:
            return self.path(model).stat().st_size == model.size
        except OSError:
            return False

    async def download(self, http: Any, model: Model, tell: Callable[[int], None], pause: float = 1.0) -> None:
        """Get the file in one go or in many: after a broken connection it goes on where it stopped."""
        self.folder.mkdir(parents=True, exist_ok=True)
        part = self.path(model).with_suffix(".part")
        have = part.stat().st_size if part.exists() else 0
        if have > model.size:
            part.unlink()
            have = 0
        if shutil.disk_usage(self.folder).free < model.size - have + 1_000_000_000:
            raise HLError(f"There isn't enough free disk space. {human_size(model.size + 1_000_000_000)} is needed.")
        failures = 0
        while have < model.size:
            before = have
            try:
                have = await self._piece(http, model, part, have, tell)
            except HLError as err:
                have = part.stat().st_size if part.exists() else 0
                failures = 0 if have > before else failures + 1
                if failures >= 8:
                    raise
                self.log.info("The download stopped at %s and goes on in a moment: %s", human_size(have), self.safe(err))
                await asyncio.sleep(min(60, 3 * 2 ** failures) * pause)
        if await asyncio.to_thread(self._fingerprint, part) != model.sha256:
            part.unlink()
            raise HLError("The downloaded file is damaged or isn't the right one, so it was thrown away. Try again.")
        part.replace(self.path(model))

    @staticmethod
    def _fingerprint(path: Path) -> str:
        with path.open("rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()

    async def _piece(self, http: Any, model: Model, part: Path, have: int, tell: Callable[[int], None]) -> int:
        url = model.url
        for _ in range(6):
            resp = await http.stream("GET", url, policy=PUBLIC, idle=60, headers={"Range": f"bytes={have}-", "Accept-Encoding": "identity"})
            if resp.status in (301, 302, 303, 307, 308) and resp.headers.get("Location"):
                url = urljoin(url, resp.headers["Location"])
                resp.release()
                if urlsplit(url).scheme != "https" and urlsplit(url).hostname != "127.0.0.1":
                    raise HLError("The download was sent to an unsafe address")
                continue
            break
        else:
            raise HLError("The download redirects too many times")
        try:
            if resp.status == 200:
                have = 0  # the server can't continue halfway, so start over
            elif resp.status != 206:
                raise HLError(f"The download server answered with error {resp.status}")
            with part.open("r+b" if have else "wb") as out:
                out.seek(have)
                out.truncate()
                with plain_errors("the download server"):
                    async for chunk in resp.content.iter_chunked(1 << 20):
                        have += len(chunk)
                        if have > model.size:
                            raise HLError("The download server sent too much")
                        await asyncio.to_thread(out.write, chunk)
                        tell(have)
        finally:
            resp.close()
        if have < model.size:
            raise HLError("The connection was cut off")
        return have

    def remove(self, model: Model) -> None:
        for path in (self.path(model), self.path(model).with_suffix(".part")):
            path.unlink(missing_ok=True)

    # the program -----------------------------------------------------------------
    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.returncode is None and self.loaded is not None

    async def start(self, model: Model, threads: int = 0) -> None:
        async with self._starting:
            if self.running and self.loaded == model:
                return
            await self._stop()
            if not os.access(self.program, os.X_OK):
                raise HLError("The AI engine is missing from this installation")
            if not self.have(model):
                raise HLError("The small AI isn't downloaded yet")
            free = free_memory()
            if free is not None and free < model.memory:
                raise HLError(f"{model.name} needs {model.memory / 1000:.1f} GB of free memory and there is {free / 1000:.1f} GB. Choose a smaller one.")
            self._home = tempfile.TemporaryDirectory(prefix="homelink-ai-")  # only this user can look inside
            sock = f"{self._home.name}/ai.sock"
            count = threads or max(1, (os.cpu_count() or 2) - 2 if (os.cpu_count() or 2) > 4 else (os.cpu_count() or 2) // 2)
            self.output.clear()
            self.proc = proc = await asyncio.create_subprocess_exec(
                self.program, "-m", str(self.path(model)), "--host", sock, "--ctx-size", str(CONTEXT), "--parallel", "1", "--threads", str(count),
                "--load-mode", "none", "--no-ui", "--no-slots", "--offline", "--cache-ram", "256", "--jinja", "--chat-template-kwargs", '{"enable_thinking":false}', "--reasoning-budget", "0",
                env={"PATH": "/usr/bin:/bin", "HOME": self._home.name}, cwd=self._home.name,
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            try:  # if memory ever runs out, Linux stops this first and leaves Home Assistant alone
                Path(f"/proc/{proc.pid}/oom_score_adj").write_text("900")
            except OSError:
                pass
            self._reader = asyncio.create_task(self._read(proc))
            self._session = aiohttp.ClientSession(connector=aiohttp.UnixConnector(sock), trust_env=False)
            end = time.monotonic() + 180
            while proc.returncode is None and time.monotonic() < end:
                try:
                    async with self._session.get("http://ai/health", timeout=aiohttp.ClientTimeout(total=3)) as reply:
                        if reply.status == 200:
                            self.loaded, self.used = model, time.monotonic()
                            return
                except (aiohttp.ClientError, TimeoutError, OSError):
                    pass
                await asyncio.sleep(0.2)
            why = next((line for line in reversed(self.output) if "error" in line.lower()), "")
            await self._stop()
            raise HLError(f"The small AI didn't start. {why}".strip())

    async def _read(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout
        try:
            while raw := await proc.stdout.readline():
                self.output.append(self.safe(raw.decode("utf-8", "replace").rstrip())[:300])
        except ValueError:  # an endless line: keep the pipe empty, or the program would stand still
            while await proc.stdout.read(65536):
                pass

    async def stop(self) -> None:
        async with self._starting:
            await self._stop()

    async def _stop(self) -> None:
        proc, self.proc, self.loaded = self.proc, None, None
        if self._session:
            await self._session.close()
            self._session = None
        if proc and proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 4)
            except TimeoutError:
                proc.kill()
                await proc.wait()
        if self._reader:
            self._reader.cancel()
            self._reader = None
        if self._home:
            self._home.cleanup()
            self._home = None

    async def chat(self, messages: list[dict[str, str]], limit: int, schema: dict[str, Any] | None = None) -> AsyncGenerator[str, None]:
        """The answer in pieces, as it is being written."""
        if not self.running or not self._session:
            raise HLError("The small AI isn't running")
        body: dict[str, Any] = {"messages": messages, "stream": True, "max_tokens": limit, "temperature": 0.2, "top_p": 0.9, "cache_prompt": True, "timings_per_token": False}
        if schema:
            body["response_format"] = {"type": "json_schema", "json_schema": {"name": "answer", "strict": True, "schema": schema}}
        self.used = time.monotonic()
        with plain_errors("The small AI"):
            async with self._session.post("http://ai/v1/chat/completions", json=body, timeout=aiohttp.ClientTimeout(total=None, sock_read=90)) as reply:
                if reply.status != 200:
                    raise HLError(f"The small AI said: {self.safe((await reply.text())[:200])}")
                async for raw in reply.content:
                    line = raw.decode("utf-8", "replace").strip()
                    if not line.startswith("data:") or line == "data: [DONE]":
                        continue
                    data = json.loads(line[5:])
                    if data.get("error"):
                        raise HLError(f"The small AI said: {self.safe(str(data['error'])[:200])}")
                    if speed := (data.get("timings") or {}).get("predicted_per_second"):
                        self.speed = float(speed)
                    for choice in data.get("choices") or []:
                        if text := (choice.get("delta") or {}).get("content"):
                            yield text
        self.used = time.monotonic()
