"""An append-only record of what was done, by whom, without secrets."""
from __future__ import annotations

import json
import os
from collections import deque
from pathlib import Path
from typing import Any, Callable

from .util import iso, redact

MAX_BYTES = 2_000_000


class Audit:
    def __init__(self, root: Path, known: Callable[[], tuple[str, ...]]) -> None:
        self.path, self.known = root / "audit.jsonl", known
        self.recent: deque[dict[str, Any]] = deque(maxlen=500)
        for path in (self.path.with_suffix(".jsonl.1"), self.path):
            try:
                for line in path.read_text(encoding="utf-8").splitlines():
                    try:
                        self.recent.append(json.loads(line))
                    except ValueError:
                        continue
            except OSError:
                continue

    def log(self, actor: str, action: str, target: str = "", result: str = "ok", **detail: Any) -> None:
        entry: dict[str, Any] = {"time": iso(), "actor": actor, "action": action, "target": target, "result": result}
        if detail:
            entry["detail"] = detail
        entry = redact(entry, self.known())
        self.recent.append(entry)
        if self.path.exists() and self.path.stat().st_size > MAX_BYTES:
            self.path.replace(self.path.with_suffix(".jsonl.1"))
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry) + "\n")

    def tail(self, count: int = 200) -> list[dict[str, Any]]:
        return list(self.recent)[-count:][::-1]
