"""Settings, secrets and module state, kept in the app's private /data folder."""
from __future__ import annotations

import copy
import re
from pathlib import Path
from typing import Any

from .util import HLError, iso, now, read_json, write_json

SCHEMA = 3
KEEP_HISTORY = 15


def migrate(data: dict[str, Any]) -> dict[str, Any]:
    """Bring settings written by an earlier release up to the current schema."""
    data = copy.deepcopy(data)
    version = data.get("schema", 1)
    if not isinstance(version, int) or version > SCHEMA:
        raise HLError(f"These settings were made by a newer HomeLink (format {version}). Update HomeLink first.")
    if version < 2:  # format 1 kept each module's settings beside its on/off switch
        data = {"modules": {k: {"enabled": bool(v.pop("enabled", False)), "config": v}
                            for k, v in data.get("modules", {}).items() if isinstance(v, dict)}}
    if version < 3 and isinstance(old := data.get("modules", {}).get("vpn"), dict):  # this card used to watch the WireGuard app too
        config = old.get("config") or {}
        if config.get("use") == "wireguard":
            old["enabled"] = False
        old["config"] = {k: v for k, v in config.items() if k == "peers"}
    data["schema"] = SCHEMA
    for gone in ("homekit", "gpu", "companion"):    # parts that HomeLink had until 0.12 and 0.13
        data.setdefault("modules", {}).pop(gone, None)
    if isinstance(security := data["modules"].get("security"), dict) and isinstance(security.get("config"), dict):
        security["config"].pop("notify", None)      # until 0.15 every alert also went to Home Assistant's notifications
    return data


class Store:
    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self._settings_file, self._secrets_file = root / "settings.json", root / "secrets.json"
        raw = read_json(self._settings_file, {"schema": SCHEMA, "modules": {}})
        self.settings = migrate(raw)
        if raw.get("schema", 1) != SCHEMA:
            write_json(root / "history" / f"before-upgrade-{iso().replace(':', '')}.json", raw)
            write_json(self._settings_file, self.settings)
        self.secrets: dict[str, dict[str, str]] = read_json(self._secrets_file, {})

    # settings -----------------------------------------------------------
    def enabled(self, module: str) -> bool:
        return bool(self.settings["modules"].get(module, {}).get("enabled"))

    def config(self, module: str) -> dict[str, Any]:
        return copy.deepcopy(self.settings["modules"].get(module, {}).get("config", {}))

    def _snapshot(self) -> None:
        folder = self.root / "history"
        write_json(folder / f"{now():%Y-%m-%dT%H%M%S-%f}.json", self.settings)
        for old in sorted(p for p in folder.glob("2*.json"))[:-KEEP_HISTORY]:
            old.unlink(missing_ok=True)

    def replace(self, settings: dict[str, Any]) -> None:
        if settings == self.settings:
            return
        self._snapshot()
        self.settings = settings
        write_json(self._settings_file, settings)

    def update(self, module: str, *, enabled: bool | None = None, config: dict[str, Any] | None = None) -> None:
        settings = copy.deepcopy(self.settings)
        entry = settings["modules"].setdefault(module, {"enabled": False, "config": {}})
        if enabled is not None:
            entry["enabled"] = enabled
        if config is not None:
            entry["config"] = config
        self.replace(settings)

    def history(self) -> list[str]:
        return [p.stem for p in sorted((self.root / "history").glob("2*.json"), reverse=True)]

    def history_item(self, name: str) -> dict[str, Any]:
        if name not in self.history():
            raise HLError("That saved version doesn't exist")
        return migrate(read_json(self.root / "history" / f"{name}.json", {}))

    # secrets --------------------------------------------------------------
    def secret(self, module: str, key: str) -> str:
        return self.secrets.get(module, {}).get(key, "")

    def set_secret(self, module: str, key: str, value: str) -> None:
        bucket = self.secrets.setdefault(module, {})
        if value:
            bucket[key] = value
        else:
            bucket.pop(key, None)
        write_json(self._secrets_file, self.secrets)

    def known_secrets(self) -> tuple[str, ...]:
        return tuple(sorted({v for b in self.secrets.values() for v in b.values() if len(v) >= 4}, key=len, reverse=True))

    # state ------------------------------------------------------------------
    def _state_file(self, module: str) -> Path:
        if not re.fullmatch(r"[a-z_]+", module):
            raise HLError("Invalid module name")
        return self.root / "state" / f"{module}.json"

    def load_state(self, module: str) -> dict[str, Any]:
        state = read_json(self._state_file(module), {})
        return state if isinstance(state, dict) else {}

    def save_state(self, module: str, state: dict[str, Any]) -> None:
        write_json(self._state_file(module), state, compact=True)
