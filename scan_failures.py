"""Thread-safe JSON record of games whose playtime lookup failed during a scan.

Kept apart from `GameCache` on purpose: a failed lookup (network down, provider error, a title
that trips up a parser) must never be cached as "not found". Entries are cleared as soon as a
later scan looks the game up successfully.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, Iterable, Optional, Tuple

log = logging.getLogger(__name__)

_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class ScanFailure:
    appid: int
    name: str
    reason: str
    failed_at: float
    attempts: int = 1

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "ScanFailure":
        return cls(
            appid=int(data["appid"]),
            name=str(data.get("name", "")),
            reason=str(data.get("reason", "")),
            failed_at=float(data.get("failed_at", 0)),
            attempts=int(data.get("attempts", 1)),
        )


class ScanFailureLog:
    """Persists one `ScanFailure` per AppID; every change is flushed to disk atomically."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._entries: Dict[int, ScanFailure] = self._load()

    def _load(self) -> Dict[int, ScanFailure]:
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except FileNotFoundError:
            return {}
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("Scan failure log %s unreadable (%s); starting empty", self.path, exc)
            return {}

        entries: Dict[int, ScanFailure] = {}
        for key, value in raw.get("games", {}).items():
            try:
                entries[int(key)] = ScanFailure.from_dict(value)
            except (KeyError, TypeError, ValueError) as exc:
                log.warning("Skipping malformed scan failure entry %s: %s", key, exc)
        return entries

    def _flush(self) -> None:
        payload = {
            "version": _SCHEMA_VERSION,
            "games": {str(k): v.to_dict() for k, v in sorted(self._entries.items())},
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".scan-failures-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2, ensure_ascii=False)
            os.replace(tmp, self.path)
        except OSError:
            if os.path.exists(tmp):
                os.remove(tmp)
            raise

    def _safe_flush(self) -> None:
        try:
            self._flush()
        except OSError as exc:
            log.error("Failed to write scan failure log %s: %s", self.path, exc)

    def get(self, appid: int) -> Optional[ScanFailure]:
        with self._lock:
            return self._entries.get(appid)

    def snapshot(self) -> Dict[int, ScanFailure]:
        with self._lock:
            return dict(self._entries)

    def record(self, appid: int, name: str, reason: str) -> None:
        self.record_many([(appid, name)], reason)

    def record_many(self, games: Iterable[Tuple[int, str]], reason: str) -> None:
        """Tags several games at once with a single disk write."""
        now = time.time()
        with self._lock:
            for appid, name in games:
                previous = self._entries.get(appid)
                attempts = previous.attempts + 1 if previous else 1
                self._entries[appid] = ScanFailure(appid, name, reason, now, attempts)
            self._safe_flush()

    def clear(self, appid: int) -> None:
        """Forgets a failure once the game has been looked up successfully."""
        with self._lock:
            if self._entries.pop(appid, None) is None:
                return
            self._safe_flush()

    def discard(self, appid: int) -> None:
        """Same as `clear`; satisfies the per-game store contract used when a game is deleted."""
        self.clear(appid)
