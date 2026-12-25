"""Loads user-supplied completionist-hour overrides for games the estimate couldn't find.

Reads `missing_completionist_override.json` -- a hand-edited copy of a missing-completionist
report with `completionist_hours` filled in per game -- and exposes it as a lookup used to
patch gaps left by the automated playtime lookup. The app only writes to it when restoring
an override backup (`merge`).
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from pathlib import Path
from typing import Dict, Mapping, Optional

log = logging.getLogger(__name__)


class CompletionistOverrides:
    """Lookup of manually supplied completionist hours, keyed by AppID."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._hours: Dict[int, float] = self._load()

    def _load(self) -> Dict[int, float]:
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except FileNotFoundError:
            return {}
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("Completionist overrides %s unreadable (%s); ignoring", self.path, exc)
            return {}

        hours: Dict[int, float] = {}
        for game in raw.get("games", []):
            try:
                appid = int(game["appid"])
            except (KeyError, TypeError, ValueError):
                continue
            value = game.get("completionist_hours")
            if value is None:
                continue
            try:
                hours[appid] = float(value)
            except (TypeError, ValueError):
                continue
        return hours

    def get(self, appid: int) -> Optional[float]:
        return self._hours.get(appid)

    def snapshot(self) -> Dict[int, float]:
        with self._lock:
            return dict(self._hours)

    def merge(self, hours: Mapping[int, float]) -> int:
        """Writes restored hours into the hand-edited file, keeping every other field it holds.

        Existing entries for the same AppID get the new hours; the rest are appended. Raises
        `ValueError` when the current file can't be parsed, so a hand edit is never overwritten.
        """
        if not hours:
            return 0
        with self._lock:
            raw = self._read_raw()
            games = raw.setdefault("games", [])
            if not isinstance(games, list):
                raise ValueError(f"{self.path.name} has no 'games' list")
            pending = dict(hours)
            for game in games:
                if not isinstance(game, dict):
                    continue
                try:
                    appid = int(game["appid"])
                except (KeyError, TypeError, ValueError):
                    continue
                if appid in pending:
                    game["completionist_hours"] = pending.pop(appid)
            games.extend({"appid": appid, "completionist_hours": value} for appid, value in pending.items())
            self._write_raw(raw)
            self._hours.update(hours)
        return len(hours)

    def _read_raw(self) -> dict:
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except FileNotFoundError:
            return {"games": []}
        except json.JSONDecodeError as exc:
            raise ValueError(f"{self.path.name} is not valid JSON ({exc}); fix or remove it first") from exc
        if not isinstance(raw, dict):
            raise ValueError(f"{self.path.name} is not a JSON object; fix or remove it first")
        return raw

    def _write_raw(self, raw: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".completionist-overrides-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(raw, fh, indent=2, ensure_ascii=False)
            os.replace(tmp, self.path)
        except OSError:
            if os.path.exists(tmp):
                os.remove(tmp)
            raise

    def __contains__(self, appid: int) -> bool:
        return appid in self._hours

    def __len__(self) -> int:
        return len(self._hours)
