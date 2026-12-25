"""Small shared helpers: redaction, atomic files, validation."""
from __future__ import annotations

import datetime as dt
import ipaddress
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

SECRET_KEY = re.compile(r"(token|secret|password|passwd|api_?key|credential|private_?key|authorization|cookie|pin|pairing|setup_?code|session)", re.I)
_PATTERNS = [
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{6,}"), r"\1 [redacted]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}(\.[A-Za-z0-9_-]+)*"), "[redacted]"),
    (re.compile(r"(?i)\b((?:access_|refresh_|api_|auth)?(?:token|secret|password|passwd|api_?key|credential|authsig|signature))(\"?\s*[=:]\s*\"?)[^\s\"'&,;}]+"), r"\1\2[redacted]"),
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s:@]+:[^/\s@]+@"), r"\1[redacted]@"),
    (re.compile(r"\b\d{3}-\d{2}-\d{3}\b"), "[redacted]"),  # HomeKit setup codes
]


class HLError(Exception):
    """An error whose text is safe and useful to show to the admin."""


def now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def iso(value: dt.datetime | None = None) -> str:
    return (value or now()).isoformat(timespec="seconds")


def redact_text(text: Any, known: tuple[str, ...] = ()) -> str:
    out = str(text)
    for secret in known:
        if secret and len(secret) >= 4:
            out = out.replace(secret, "[redacted]")
    for pattern, repl in _PATTERNS:
        out = pattern.sub(repl, out)
    return out


def redact(value: Any, known: tuple[str, ...] = ()) -> Any:
    if isinstance(value, dict):
        return {k: ("[redacted]" if SECRET_KEY.search(str(k)) and v not in (None, "", False, True) and not isinstance(v, (dict, list))
                    else redact(v, known)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v, known) for v in value]
    if isinstance(value, str):
        return redact_text(value, known)
    return value


def write_json(path: Path, data: Any, mode: int = 0o600, compact: bool = False) -> None:
    """Write atomically so a power cut never leaves half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=None if compact else 1, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except (ValueError, OSError):
        # Keep the damaged file for inspection instead of overwriting it.
        try:
            path.replace(path.with_suffix(path.suffix + ".damaged"))
        except OSError:
            pass
        return default


_LABEL = re.compile(r"^(?!-)[a-z0-9_-]{1,63}(?<!-)$")


def valid_hostname(name: str, dotted: bool = True) -> str:
    """Return the normalised host name, or raise HLError."""
    raw = (name or "").strip().rstrip(".").lower()
    try:
        host = raw.encode("idna").decode("ascii") if raw and not raw.isascii() else raw
    except UnicodeError as err:
        raise HLError(f"“{name}” is not a valid host name") from err
    if not host or len(host) > 253 or not all(_LABEL.match(p) for p in host.split(".")):
        raise HLError(f"“{name}” is not a valid host name")
    if dotted and ("." not in host or host.rsplit(".", 1)[1].isdigit()):
        raise HLError(f"“{name}” must be a full domain name, such as ha.example.com")
    return host


def split_host_port(value: str, default_port: int | None = None) -> tuple[str, int]:
    text = (value or "").strip()
    if text.startswith("["):
        host, _, rest = text[1:].partition("]")
        port = rest.lstrip(":")
    elif text.count(":") == 1:
        host, port = text.split(":")
    else:
        host, port = text, ""
    try:
        number = int(port) if port else default_port
    except ValueError as err:
        raise HLError(f"“{value}” has an invalid port") from err
    if not host or number is None or not 1 <= number <= 65535:
        raise HLError(f"“{value}” must be host:port")
    try:
        return str(ipaddress.ip_address(host)), number
    except ValueError:
        return valid_hostname(host, dotted=False), number


def lines(value: Any) -> list[str]:
    items = value if isinstance(value, list) else str(value or "").splitlines()
    return [s for s in (str(i).strip() for i in items) if s]


def human_size(size: float | None) -> str:
    if size is None:
        return "unknown"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return "unknown"
