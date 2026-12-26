"""Voice: Whisper, Piper and Kokoro with a fallback, offered to Home Assistant as one Wyoming service."""
from __future__ import annotations

import asyncio
import difflib
import os
import re
import time
from contextlib import aclosing
from dataclasses import dataclass
from typing import Any, AsyncGenerator

from .. import wyoming
from ..net import LOCAL, plain_errors
from ..util import HLError, split_host_port
from ..wyoming import Event
from .base import ERROR, OK, WARNING, Action, Field, Module, fact, step, table

CHUNK = 4096
KOKORO = {"a": "en-US", "b": "en-GB", "e": "es", "f": "fr-FR", "h": "hi", "i": "it", "j": "ja", "p": "pt-BR", "z": "zh"}
FETCH = 180  # seconds that a new voice may take to download
MAX_TEXT, MAX_SECONDS, MAX_SOUND = 6000, 60, 60_000_000
# The end of the wake word is often heard as a word of its own ("Hey Jarvis, turn on..." becomes "Service, turn on...").
# It is only taken off right before a word that starts a command, so ordinary sentences stay as they were said.
WAKE = r"(?:hey|hi|okay|ok|oh|uh|um|and|so|well|just|this|try|tell|service|jarvis|travis|drivers|let's|alexa|computer|nabu|mycroft)"
START = r"(?:turn|switch|shut|set|dim|brighten|make|change|open|close|lock|unlock|start|stop|cancel|pause|resume|play|skip|add|announced?|broadcast|what|what's|when|where|who|how)"
LEFTOVER = re.compile(rf"^(?:{WAKE}[\s,.!?]+){{1,3}}(?={START}\b)", re.I)


@dataclass
class Audio:
    rate: int
    width: int
    channels: int
    data: bytes

    @property
    def seconds(self) -> float:
        return len(self.data) / max(1, self.rate * self.width * self.channels)


class Voice(Module):
    id, tab, name = "voice", "voice", "Voice"
    about = "Gives Home Assistant one speech service that keeps working: if the first engine fails, the second takes over."
    rollback = "In Settings → Voice assistants, choose your earlier speech-to-text and text-to-speech. Then turn this off."
    check_every = 180
    fields = (
        Field("stt_main", "Speech to text", "str", "tcp://core-whisper:10300", help="Whisper or another Wyoming service, as tcp://name:port. Leave empty to skip."),
        Field("stt_backup", "Speech to text, backup", "str"),
        Field("tts_main", "Text to speech", "str", "tcp://core-piper:10200", help="Piper as tcp://name:port, or Kokoro (any OpenAI-style service) as http://address:8880"),
        Field("tts_main_voice", "Voice", "choice", help="All voices that your speech engine has. A new Piper voice is downloaded the first time, which takes up to a minute."),
        Field("tts_backup", "Text to speech, backup", "str"),
        Field("tts_backup_voice", "Backup voice", "choice"),
        Field("language", "Language", "str", "en"),
        Field("tidy", "Tidy up what was heard", "bool", True,
              help="Takes off leftovers of the wake word, so that “Service, turn on the light” becomes “Turn on the light”."),
        Field("timeout", "Seconds of silence before the backup takes over", "int", 8, min=2, max=60),
    )
    actions = (
        Action("say", "Try a voice", (Field("voice", "Voice", "choice"), Field("text", "Text", default="Hello from HomeLink.")),
               help="Listen to any voice first. Nothing changes until you choose it under Settings."),
        Action("connect", "Add to Home Assistant", confirm=True),
    )

    def __init__(self, core: Any) -> None:
        super().__init__(core)
        self.server: asyncio.Server | None = None
        self.port = int(os.environ.get("HL_VOICE_PORT", "10220"))
        self.used: dict[str, str] = {}
        self.failures = {"stt": 0, "tts": 0}
        self.clients: set[asyncio.StreamWriter] = set()
        self.fetching = ""
        self.fetched = False

    def _address(self, value: str, stt: bool) -> tuple[str, str]:
        if value.startswith("tcp://"):
            split_host_port(value[6:])
            return "wyoming", value[6:]
        if value.startswith(("http://", "https://")) and not stt:
            return "openai", self.core.http.check_url(value.rstrip("/"), LOCAL)
        raise HLError(f"“{value}” must start with tcp://" + ("" if stt else " or http://"))

    def validate(self, cfg: dict[str, Any]) -> dict[str, Any]:
        for key in ("stt_main", "stt_backup", "tts_main", "tts_backup"):
            if cfg[key]:
                self._address(cfg[key], key.startswith("stt"))
        if not re.fullmatch(r"[A-Za-z]{2,3}([-_][A-Za-z0-9]{2,8})*", cfg["language"]):
            raise HLError("Enter a language code such as en or en-GB")
        return cfg

    def missing(self) -> str:
        return "" if self.cfg["stt_main"] or self.cfg["tts_main"] else "Add a speech service"

    def engines(self, kind: str) -> list[tuple[str, str, str]]:
        cfg = self.cfg
        out = []
        for slot in ("main", "backup"):
            if value := cfg[f"{kind}_{slot}"]:
                out.append((*self._address(value, kind == "stt"), cfg.get(f"{kind}_{slot}_voice", "")))
        return out

    async def choices(self, key: str) -> list[dict[str, str]]:
        """The voices of an engine, with your own language first."""
        slot = "tts_backup" if key == "tts_backup_voice" else "tts_main"
        if not self.cfg[slot]:
            return []
        kind, address = self._address(self.cfg[slot], False)
        found: dict[str, tuple[str, str, str]] = {}
        if kind == "wyoming":
            for program in (await self.describe(address)).get("tts") or []:
                for item in program.get("voices") or []:
                    if isinstance(name := item.get("name"), str) and name and item.get("installed", True):
                        found[name] = self._label(name, str((item.get("languages") or [""])[0] or ""))
        else:
            data = (await self.core.http.request("GET", f"{address}/v1/audio/voices", policy=LOCAL, timeout=8)).json()
            for item in data.get("voices") or []:
                name = item if isinstance(item, str) else str(item.get("id") or item.get("name") or "") if isinstance(item, dict) else ""
                if name:
                    # Kokoro's names start with a letter for the language and one for a woman's or a man's voice.
                    kokoro = re.fullmatch(r"([a-z])([fm])_(\w+)", name)
                    found[name] = (kokoro[3].replace("_", " ").title(), {"f": "female", "m": "male"}[kokoro[2]], KOKORO.get(kokoro[1], "")) if kokoro else (name, "", "")
        mine = self.cfg["language"].replace("_", "-").lower()
        rank = lambda code: (code.lower() != mine, code.lower().split("-")[0] != mine.split("-")[0], code.lower())  # noqa: E731
        return [{"value": n, "label": f"{label} ({extra})" if extra else label, "group": code} for n, (label, extra, code) in
                sorted(found.items(), key=lambda i: (rank(i[1][2]), i[1][0].lower(), i[0]))][:2000]

    @staticmethod
    def _label(name: str, language: str) -> tuple[str, str, str]:
        """en_GB-northern_english_male-medium: Northern english male, medium quality, en-GB."""
        parts = re.fullmatch(r"([a-z]{2,3}(?:[_-][A-Za-z]{2})?)-(.+?)-(x_low|low|medium|high)", name)
        code = (language or (parts[1] if parts else "")).replace("_", "-")
        if not parts:
            return name, "", code
        said = parts[2].replace("_", " ")
        return said[:1].upper() + said[1:], {"x_low": "very low"}.get(parts[3], parts[3]) + " quality", code

    # talking to engines ------------------------------------------------------
    async def _open(self, address: str):
        host, port = split_host_port(address)
        return await self.core.http.connect(host, port, policy=LOCAL, timeout=5)

    async def describe(self, address: str) -> dict[str, Any]:
        reader, writer = await self._open(address)
        try:
            await wyoming.write(writer, Event("describe"))
            while event := await asyncio.wait_for(wyoming.read(reader), 8):
                if event.type == "info":
                    return event.data
        except TimeoutError as err:
            raise HLError(f"{address} doesn't answer") from err
        except OSError as err:
            raise HLError(f"The connection to {address} broke") from err
        finally:
            writer.close()
        raise HLError(f"{address} doesn't say what it can do")

    def _format(self, data: dict[str, Any]) -> Audio:
        """Check the sound format, because buffers are sized from it."""
        rate, width, channels = int(data["rate"]), int(data["width"]), int(data["channels"])
        if not (4000 <= rate <= 96000 and width in (1, 2, 3, 4) and channels in (1, 2)):
            raise HLError("The sound has an unusual format")
        return Audio(rate, width, channels, b"")

    async def _say_wyoming(self, address: str, text: str, voice: str, patience: float = 0) -> AsyncGenerator[Audio, None]:
        reader, writer = await self._open(address)
        try:
            await wyoming.write(writer, Event("synthesize", {"text": text, **({"voice": {"name": voice}} if voice else {})}))
            fmt: Audio | None = None
            while event := await asyncio.wait_for(wyoming.read(reader), patience or self.cfg["timeout"]):
                if event.type == "error":
                    raise HLError(f"{address} said: {str(event.data.get('text', 'error'))[:200]}")
                if event.type in ("audio-start", "audio-chunk") and fmt is None:
                    fmt = self._format(event.data)
                if event.type == "audio-chunk" and fmt and event.payload:
                    yield Audio(fmt.rate, fmt.width, fmt.channels, event.payload)
                if event.type == "audio-stop":
                    return
        finally:
            writer.close()
        raise HLError(f"{address} stopped halfway")

    async def _say_openai(self, url: str, text: str, voice: str) -> AsyncGenerator[Audio, None]:
        body = {"model": "kokoro", "input": text, "voice": voice or "af_heart", "response_format": "pcm", "stream": True}
        resp = await self.core.http.stream("POST", f"{url}/v1/audio/speech", json=body, idle=self.cfg["timeout"])
        try:
            if resp.status != 200:
                raise HLError(f"The speech service answered with error {resp.status}")
            if "json" in resp.headers.get("Content-Type", ""):
                raise HLError("The speech service sent no sound")
            rest = b""
            async for chunk in resp.content.iter_any():
                chunk = rest + chunk
                rest = chunk[len(chunk) // 2 * 2:]  # a sample is two bytes and must not be cut in half
                if len(chunk) > 1:
                    yield Audio(24000, 2, 1, chunk[:len(chunk) // 2 * 2])
        finally:
            resp.close()

    async def say(self, text: str) -> AsyncGenerator[Audio, None]:
        """Speech in pieces, as soon as they are there. The backup engine takes over until the first piece has been sent."""
        text = text.strip()
        if not text:
            raise HLError("There is nothing to say")
        if len(text) > MAX_TEXT:  # stop at the end of a sentence instead of in the middle of a word
            text = text[:MAX_TEXT]
            text = text[:max(text.rfind(mark + " ") for mark in ".!?") + 1] or text[:text.rfind(" ")] or text
        errors, engines = [], self.engines("tts")
        if not engines:
            raise HLError("No engine is set up for this")
        for number, (how, address, voice) in enumerate(engines):
            size, pieces = 0, (self._say_wyoming if how == "wyoming" else self._say_openai)(address, text, voice)
            try:
                with plain_errors(address):
                    async with aclosing(pieces):
                        async for piece in pieces:
                            if not size:
                                self.used["tts"] = "backup" if number else "main"
                                if number and not self.state.get("mixed"):
                                    self.state["mixed"] = True
                                    self.save_state()
                            size += len(piece.data)
                            if size > MAX_SOUND:
                                raise HLError("The speech is far too long")
                            yield piece
                if size:
                    return
                raise HLError(f"{address} sent no sound")
            except HLError as err:
                errors.append(str(err))
                self.failures["tts"] += 1
                self.log.warning("%s", self.safe(err))
                if size:
                    raise
        raise HLError(". ".join(errors))

    async def speak(self, text: str) -> Audio:
        """The whole sentence at once, for the test and the dashboard."""
        whole: Audio | None = None
        data = bytearray()
        async with aclosing(self.say(text)) as pieces:
            async for piece in pieces:
                whole = whole or piece
                data += piece.data
        assert whole
        return Audio(whole.rate, whole.width, whole.channels, bytes(data))

    async def _sample(self, text: str, voice: str) -> Audio:
        """One voice of the first engine, without the backup: you asked for this one."""
        how, address, _voice = (self.engines("tts") or [("", "", "")])[0]
        if not how:
            raise HLError("No engine is set up for this")
        pieces = self._say_wyoming(address, text[:500], voice, FETCH) if how == "wyoming" else self._say_openai(address, text[:500], voice)
        whole, data = None, bytearray()
        with plain_errors(address):
            async with aclosing(pieces):
                async for piece in pieces:
                    whole = whole or piece
                    data += piece.data
                    if len(data) > MAX_SOUND:
                        raise HLError("The speech is far too long")
        if not whole:
            raise HLError("That voice gave no sound")
        return Audio(whole.rate, whole.width, whole.channels, bytes(data))

    def tidy(self, text: str) -> str:
        """What was meant for the house, without the end of the wake word in front of it."""
        if not self.cfg["tidy"]:
            return text
        short = LEFTOVER.sub("", text)
        short = re.sub(r"^announced\b", "Announce", short, flags=re.I)  # nobody gives a command in the past tense
        return short[:1].upper() + short[1:] if short != text else text

    async def _forget_old_sound(self) -> None:
        """Home Assistant keeps the sound of every sentence and plays it again next time.
        It can't know that HomeLink speaks with another voice now, so short answers would stay in the old one."""
        now = [list(engine) for engine in self.engines("tts")]
        if not now or self.state.get("voice") == now and not (self.state.get("mixed") and self.used.get("tts") == "main"):
            return
        try:
            await self.core.ha.rest("POST", "/services/tts/clear_cache", {})
        except HLError as err:
            self.log.info("The old voice may still be heard for a while: %s", self.safe(err))
            return
        self.state["voice"], self.state["mixed"] = now, self.used.get("tts") == "backup"
        self.save_state()
        self.log.info("Home Assistant forgot the sentences it had kept in another voice")

    async def listen(self, audio: Audio, language: str = "") -> str:
        async def one(address: str) -> str:
            reader, writer = await self._open(address)
            fmt = {"rate": audio.rate, "width": audio.width, "channels": audio.channels}
            try:
                await wyoming.write(writer, Event("transcribe", {"language": language or self.cfg["language"].split("-")[0]}))
                await wyoming.write(writer, Event("audio-start", fmt))
                for start in range(0, len(audio.data), CHUNK):
                    await wyoming.write(writer, Event("audio-chunk", fmt, audio.data[start:start + CHUNK]))
                await wyoming.write(writer, Event("audio-stop"))
                while event := await asyncio.wait_for(wyoming.read(reader), self.cfg["timeout"]):
                    if event.type == "transcript":
                        return str(event.data.get("text", "")).strip()
                    if event.type == "error":
                        raise HLError(f"{address} said: {str(event.data.get('text', 'error'))[:200]}")
            finally:
                writer.close()
            raise HLError(f"{address} stopped halfway")

        errors, engines = [], self.engines("stt")
        if not engines:
            raise HLError("No engine is set up for this")
        for number, (_kind, address, _voice) in enumerate(engines):
            try:
                with plain_errors(address):
                    text = await one(address)
            except HLError as err:
                errors.append(str(err))
                self.failures["stt"] += 1
                self.log.warning("%s", self.safe(err))
            else:
                self.used["stt"] = "backup" if number else "main"
                return self.tidy(text)
        raise HLError(". ".join(errors))

    # serving Home Assistant ----------------------------------------------------
    async def on_start(self) -> None:
        try:
            self.server = await asyncio.start_server(self._client, "0.0.0.0", self.port, limit=1 << 16)
        except OSError as err:
            raise HLError(f"Port {self.port} is already in use") from err
        self.spawn(self._fetch(), "voice")

    async def _fetch(self) -> None:
        """Let the engine load your voice now. Piper downloads a new one first, and nobody should have to wait for that in the kitchen."""
        self.fetching, self.fetched = "", False
        for kind, address, voice in self.engines("tts"):
            if kind != "wyoming" or not voice:
                continue
            self.fetching = self._label(voice, "")[0]
            try:
                with plain_errors(address):
                    async with aclosing(self._say_wyoming(address, "Hello.", voice, FETCH)) as pieces:
                        async for _piece in pieces:
                            pass
            except HLError as err:
                self.log.warning("The voice %s isn't ready: %s", voice, self.safe(err))
            except TimeoutError:
                self.log.warning("The voice %s isn't ready yet", voice)
        self.fetching = ""
        self.fetched = True
        await self.refresh()

    async def on_stop(self) -> None:
        if self.server:
            self.server.close()
            for writer in list(self.clients):
                writer.close()
            self.server = None

    def info(self) -> dict[str, Any]:
        credit = {"name": "HomeLink", "url": "https://www.home-assistant.io"}
        base = {"name": "HomeLink", "attribution": credit, "installed": True, "description": "HomeLink with backup", "version": "1"}
        langs = sorted({self.cfg["language"], self.cfg["language"].split("-")[0]})
        out: dict[str, Any] = {k: [] for k in ("asr", "tts", "handle", "intent", "wake", "mic", "snd")}
        if self.engines("stt"):
            out["asr"] = [{**base, "models": [{**base, "name": "homelink", "languages": langs}], "supports_transcript_streaming": False}]
        if self.engines("tts"):
            out["tts"] = [{**base, "voices": [{**base, "name": "homelink", "languages": langs, "speakers": None}], "supports_synthesize_streaming": False}]
        return out

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = (writer.get_extra_info("peername") or ("?",))[0]
        if len(self.clients) >= 24 or not self.core.guard.allowed(peer, LOCAL) and not peer.startswith("172.30.32."):
            writer.close()
            return
        self.clients.add(writer)
        audio: Audio | None = None
        data, language = bytearray(), ""
        try:
            while event := await asyncio.wait_for(wyoming.read(reader), 120):
                try:
                    if event.type == "describe":
                        await wyoming.write(writer, Event("info", self.info()))
                    elif event.type == "transcribe":
                        language = str(event.data.get("language") or "")[:12]
                    elif event.type == "audio-start":
                        audio, data = self._format(event.data), bytearray()
                    elif event.type == "audio-chunk" and audio:
                        data += event.payload
                        if len(data) > MAX_SECONDS * audio.rate * audio.width * audio.channels:
                            raise HLError("The recording is too long")
                    elif event.type == "audio-stop" and audio:
                        audio.data = bytes(data)
                        await wyoming.write(writer, Event("transcript", {"text": await self.listen(audio, language)}))
                        audio = None
                    elif event.type == "synthesize":
                        fmt: dict[str, int] = {}
                        async with aclosing(self.say(str(event.data.get("text", "")))) as pieces:
                            async for piece in pieces:
                                if not fmt:
                                    fmt = {"rate": piece.rate, "width": piece.width, "channels": piece.channels}
                                    await wyoming.write(writer, Event("audio-start", fmt))
                                for start in range(0, len(piece.data), CHUNK):
                                    await wyoming.write(writer, Event("audio-chunk", fmt, piece.data[start:start + CHUNK]))
                        await wyoming.write(writer, Event("audio-stop"))
                except (KeyError, ValueError, TypeError) as err:
                    raise HLError("Bad request") from err
                except HLError as err:
                    await wyoming.write(writer, Event("error", {"text": self.safe(err), "code": "homelink"}))
                    audio = None
        except (HLError, OSError, TimeoutError):
            pass
        finally:
            self.clients.discard(writer)
            writer.close()

    # dashboard ----------------------------------------------------------------
    async def _alive(self, kind: str, address: str) -> None:
        if kind == "wyoming":
            await self.describe(address)
        else:
            await self.core.http.request("GET", address + "/v1/audio/voices", policy=LOCAL, timeout=8)

    async def check(self) -> tuple[str, str]:
        if not self.server:
            return ERROR, f"Port {self.port} is already in use"
        bad = []
        for group, label in (("stt", "Speech to text"), ("tts", "Text to speech")):
            for number, (kind, address, _voice) in enumerate(self.engines(group)):
                try:
                    await self._alive(kind, address)
                except HLError as err:
                    bad.append((group, number, f"{label}{' backup' if number else ''}: {err}"))
        if self.fetched:  # only once the new voice is really there
            await self._forget_old_sound()
        dead = [g for g in ("stt", "tts") if self.engines(g) and len([b for b in bad if b[0] == g]) == len(self.engines(g))]
        text = ". ".join(b[2] for b in bad)
        busy = f"Getting the voice {self.fetching} ready" if self.fetching else ""
        if bad:
            return ERROR if dead else WARNING, f"{text}. {busy}" if busy else text
        return OK, busy or "All speech engines answer"

    async def details(self) -> dict[str, Any]:
        rows = []
        for group, label in (("stt", "Speech to text"), ("tts", "Text to speech")):
            for number, (kind, address, voice) in enumerate(self.engines(group)):
                offers = ""
                if kind == "wyoming":
                    try:
                        info = await self.describe(address)
                        items = [v["name"] for p in info.get("asr" if group == "stt" else "tts", []) for v in p.get("models" if group == "stt" else "voices", []) if v.get("installed", True)]
                        offers = f"{len(items)}: {', '.join(items[:6])}{'…' if len(items) > 6 else ''}"
                    except HLError as err:
                        offers = str(err)
                rows.append({"cells": [label + (" (backup)" if number else ""), address, voice or "Default", offers or "—"]})
        return {"facts": [fact("Address for Home Assistant", f"{self.core.hostname}, port {self.port}"),
                          fact("Last speech to text used", self.used.get("stt")), fact("Last text to speech used", self.used.get("tts")),
                          fact("Times an engine failed", sum(self.failures.values()))],
                "tables": [table("Engines", ["Job", "Address", "Voice", "Offers"], rows)],
                "notes": ["Piper and Whisper are separate apps from the Home Assistant app store. Kokoro runs on another computer or server."]}

    async def test(self) -> list[dict[str, Any]]:
        """A round trip: say a sentence, then let speech to text write it down."""
        phrase, steps, speech = "Turn on the kitchen light", [], None
        if self.engines("tts"):
            began = time.monotonic()
            try:
                speech = await self.speak(phrase)
                steps.append(step("Text to speech", True, f"{speech.seconds:.1f} seconds of sound in {time.monotonic() - began:.1f} s, from the {self.used['tts']} engine"))
            except HLError as err:
                steps.append(step("Text to speech", False, str(err)))
        if self.engines("stt") and speech:
            began = time.monotonic()
            try:
                heard = await self.listen(speech)
                words = lambda s: re.sub(r"[^a-z ]", "", s.lower()).split()  # noqa: E731
                same = difflib.SequenceMatcher(None, words(phrase), words(heard)).ratio()
                steps.append(step("Speech to text", same > 0.6, f"Heard “{heard[:120]}” in {time.monotonic() - began:.1f} s"))
            except HLError as err:
                steps.append(step("Speech to text", False, str(err)))
        elif self.engines("stt"):
            steps.append(step("Speech to text", None, "Needs working text to speech to be tested"))
        return steps

    async def preview(self, action: str, params: dict[str, Any], user: str) -> str:
        return "Add HomeLink as a Wyoming speech service in Home Assistant. Your voice assistants keep their current engines until you choose HomeLink in them."

    async def act(self, action: str, params: dict[str, Any], user: str) -> dict[str, Any] | str:
        if action == "say":
            if params["voice"]:
                speech = await self._sample(params["text"], params["voice"])
            else:
                speech = await self.speak(params["text"])
            import base64
            import io
            import wave
            out = io.BytesIO()
            with wave.open(out, "wb") as handle:
                handle.setnchannels(speech.channels)
                handle.setsampwidth(speech.width)
                handle.setframerate(speech.rate)
                handle.writeframes(speech.data)
            return {"message": f"This is {self._label(params['voice'], '')[0]}." if params["voice"] else f"Made by the {self.used['tts']} engine", "audio": base64.b64encode(out.getvalue()).decode()}
        if not self.server:
            raise HLError("The voice service isn't running")
        if any(e.get("title") == "HomeLink" for e in await self.core.ha.entries("wyoming")):
            raise HLError("It's already set up in Home Assistant")
        await self.core.ha.flow("wyoming", {"host": self.core.hostname, "port": self.port})
        return "Added. Choose HomeLink under Settings → Voice assistants."
