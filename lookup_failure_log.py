"""Append-only JSON Lines history of playtime lookup failures, kept for later analysis.

Unlike `ScanFailureLog` (current state: which games are failing right now), this keeps every
failure with its per-source classification (`throttled`, `timeout`, `connection`,
`bad_response`, ...), HTTP status and Retry-After, so a sudden wave of failures can be traced
to throttling, an outage, or a source changing its API. The file rotates once it grows past
`max_bytes`, keeping a single `.1` backup.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Callable, Iterable, Optional

log = logging.getLogger(__name__)


class LookupFailureLog:
    def __init__(self, path: Path, max_bytes: int = 2 * 1024 * 1024,
                 clock: Callable[[], float] = time.time):
        self.path = Path(path)
        self._max_bytes = max_bytes
        self._clock = clock
        self._lock = threading.Lock()

    def write(self, appid: int, name: str, reason: str, details: Iterable[dict] = ()) -> None:
        details = list(details)
        entry = {
            "at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(self._clock())),
            "appid": appid,
            "name": name,
            "reason": reason,
            "kinds": sorted({d.get("kind") for d in details if d.get("kind")}),
            "details": details,
        }
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        with self._lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self._rotate_if_needed()
                with open(self.path, "a", encoding="utf-8") as fh:
                    fh.write(line)
            except OSError as exc:
                log.error("Failed to write lookup failure log %s: %s", self.path, exc)

    def _rotate_if_needed(self) -> None:
        try:
            if self.path.stat().st_size < self._max_bytes:
                return
        except FileNotFoundError:
            return
        os.replace(self.path, self.path.with_name(self.path.stem + ".1" + self.path.suffix))

    def summary(self, limit: Optional[int] = None) -> dict:
        """Counts recent failures by provider/kind and HTTP status (newest `limit` entries)."""
        with self._lock:
            try:
                lines = self.path.read_text(encoding="utf-8").splitlines()
            except FileNotFoundError:
                lines = []
            except OSError as exc:
                log.error("Failed to read lookup failure log %s: %s", self.path, exc)
                lines = []
        if limit is not None:
            lines = lines[-limit:]
        by_kind: Counter = Counter()
        by_status: Counter = Counter()
        last_at = None
        for line in lines:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            last_at = entry.get("at", last_at)
            for detail in entry.get("details", []):
                by_kind[f"{detail.get('provider')}:{detail.get('kind')}"] += 1
                if detail.get("http_status") is not None:
                    by_status[str(detail["http_status"])] += 1
        return {
            "entries": len(lines),
            "last_at": last_at,
            "by_provider_kind": dict(by_kind.most_common()),
            "by_http_status": dict(by_status.most_common()),
        }


if __name__ == "__main__":
    import sys

    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent / "data" / "lookup_failures.jsonl"
    print(json.dumps(LookupFailureLog(target).summary(), indent=2))
