"""The messages behind the bell on HomeLink's own page. They survive a restart, and a problem that you know already isn't new again."""
from __future__ import annotations

import datetime as dt
import secrets
from typing import Any

from .store import Store
from .util import iso, now

KEEP = 60
SAME = dt.timedelta(days=1)       # a problem that comes back within a day is the same line, counted once more
FOLLOWS = dt.timedelta(minutes=15)  # "The backup failed" and then "Backups needs attention" are one message


class Inbox:
    def __init__(self, store: Store) -> None:
        self.store = store
        saved = store.load_state("inbox").get("items")
        self.items: list[dict[str, Any]] = [i for i in saved if isinstance(i, dict) and {"id", "key", "state", "time"} <= set(i)] if isinstance(saved, list) else []

    def _save(self) -> None:
        self.items = sorted(self.items, key=lambda i: (i["state"] == "open", i["time"]), reverse=True)[:KEEP]
        self.store.save_state("inbox", {"items": self.items})

    @staticmethod
    def _age(item: dict[str, Any], field: str = "time") -> dt.timedelta:
        try:
            return now() - dt.datetime.fromisoformat(str(item.get(field)))
        except (ValueError, TypeError):
            return dt.timedelta.max

    def _add(self, key: str, title: str, text: str, state: str, follows: bool = False) -> None:
        self.items.append({"id": secrets.token_hex(6), "key": key, "title": title, "text": text, "state": state, "time": iso(), "told": iso(), "count": 1, "new": True, "hidden": False, "follows": follows})

    def open(self, key: str) -> dict[str, Any] | None:
        return next((i for i in self.items if i["key"] == key and i["state"] == "open"), None)

    def problem(self, key: str, title: str, text: str, quiet: float) -> bool:
        """Something stays wrong. Returns whether that is worth telling, or whether you know it already."""
        if item := self.open(key):
            if item["text"] == text:
                return False
        else:
            item = next((i for i in self.items if i["key"] == key and (i["state"] == "solved" and self._age(i) < SAME or i["state"] == "news" and i.get("follows") and self._age(i) < FOLLOWS)), None)
        if item is None:
            self._add(key, title, text, "open")
            self._save()
            return True
        if item["state"] == "solved":
            item["count"] = int(item.get("count", 1)) + 1
        tell = item["state"] != "news" and self._age(item, "told") >= dt.timedelta(minutes=quiet)
        item.update(state="open", text=text, time=iso())
        if tell:
            item.update(told=iso(), new=True, hidden=False)
        self._save()
        return tell

    def solved(self, key: str) -> bool:
        """It works again. Returns whether there was a problem."""
        if not (item := self.open(key)):
            return False
        item.update(state="solved", time=iso())
        self._save()
        return True

    def news(self, key: str, title: str, text: str, quiet: float, follows: bool = False) -> bool:
        """Something happened once, such as a finished download. With follows, the problem that comes after it becomes the same line."""
        same = next((i for i in self.items if i["key"] == key and i["state"] == "news" and i["title"] == title and i["text"] == text), None)
        if same and self._age(same, "told") < dt.timedelta(minutes=quiet):
            return False
        if same:
            self.items.remove(same)
        self._add(key, title, text, "news", follows)
        self._save()
        return True

    # what the page asks ----------------------------------------------------
    @property
    def shown(self) -> list[dict[str, Any]]:
        return [i for i in self.items if not i.get("hidden")]

    @property
    def unread(self) -> int:
        return sum(bool(i.get("new")) for i in self.shown)

    def seen(self) -> None:
        if self.unread:
            for item in self.items:
                item["new"] = False
            self._save()

    def clear(self, ident: str = "") -> None:
        """Take one or all off the list. A problem that goes on is only hidden, or it would come back as a new one."""
        for item in list(self.items):
            if ident and item["id"] != ident:
                continue
            if item["state"] == "news":
                self.items.remove(item)
            else:
                item.update(hidden=True, new=False)
        self._save()
