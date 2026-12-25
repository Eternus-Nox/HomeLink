"""The Wyoming protocol, which Home Assistant uses for speech. One JSON line per event, plus optional data and audio."""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

from .util import HLError

MAX_DATA, MAX_AUDIO = 1_000_000, 4_000_000


@dataclass
class Event:
    type: str
    data: dict[str, Any] = field(default_factory=dict)
    payload: bytes = b""


async def read(reader: asyncio.StreamReader) -> Event | None:
    try:
        line = await reader.readline()
    except ValueError as err:
        raise HLError("The speech service sent something HomeLink can't read") from err
    if not line:
        return None
    try:
        head = json.loads(line)
        data = head.get("data") or {}
        size, audio = int(head.get("data_length") or 0), int(head.get("payload_length") or 0)
        if not 0 <= size <= MAX_DATA or not 0 <= audio <= MAX_AUDIO:
            raise ValueError("too large")
        if size:
            data = {**data, **json.loads(await reader.readexactly(size))}
        return Event(str(head["type"]), data, await reader.readexactly(audio) if audio else b"")
    except (ValueError, KeyError, TypeError, AttributeError, asyncio.IncompleteReadError) as err:
        raise HLError("The speech service sent something HomeLink can't read") from err


async def write(writer: asyncio.StreamWriter, event: Event) -> None:
    head: dict[str, Any] = {"type": event.type, "version": "1.11.0"}
    data = json.dumps(event.data, ensure_ascii=False).encode() if event.data else b""
    if data:
        head["data_length"] = len(data)
    if event.payload:
        head["payload_length"] = len(event.payload)
    writer.write(json.dumps(head).encode() + b"\n" + data + event.payload)
    await writer.drain()
