"""Background worker that fills the cache with playtime estimates for uncached games."""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import asdict, dataclass
from typing import Callable, Iterable, Optional, Protocol, Sequence, Tuple

from cache_manager import GameCache
from models import SteamGame
from playtime_providers import LookupUnavailable, PlaytimeProvider

log = logging.getLogger(__name__)


class FailureRecorder(Protocol):
    """Where per-game lookup failures are tagged (see `scan_failures.ScanFailureLog`)."""

    def get(self, appid: int) -> Optional[object]: ...
    def record(self, appid: int, name: str, reason: str) -> None: ...
    def record_many(self, games: Iterable[Tuple[int, str]], reason: str) -> None: ...
    def clear(self, appid: int) -> None: ...


class _NoFailureLog:
    """Null object used when failures aren't being tracked."""

    def get(self, appid: int) -> None:
        return None

    def record(self, appid: int, name: str, reason: str) -> None:
        pass

    def record_many(self, games: Iterable[Tuple[int, str]], reason: str) -> None:
        pass

    def clear(self, appid: int) -> None:
        pass


class FailureDiagnostics(Protocol):
    """Receives every failed lookup with per-source details (see `lookup_failure_log`)."""

    def write(self, appid: int, name: str, reason: str, details: Iterable[dict] = ()) -> None: ...


class _NoDiagnostics:
    def write(self, appid: int, name: str, reason: str, details: Iterable[dict] = ()) -> None:
        pass


@dataclass(frozen=True)
class _Outcome:
    ok: bool
    network_error: bool = False
    throttled: bool = False
    reason: str = ""


OFFLINE_GAVE_UP_MESSAGE = "network unavailable; will retry on next scan"
SKIPPED_OFFLINE_REASON = "Skipped: network unavailable"


@dataclass
class EnrichmentStatus:
    running: bool = False
    total: int = 0
    done: int = 0
    failed: int = 0
    current: Optional[str] = None
    offline: bool = False
    message: str = "idle"


class PlaytimeEnrichmentService:
    """Looks up only games missing from the cache, saving each result immediately.

    A game whose lookup fails is tagged in the failure log and skipped, so one bad entry never
    stops the run. A streak of `max_consecutive_failures` network errors is treated as an
    outage: the run pauses for a cooldown (doubling each time, capped) and then carries on,
    giving up only after `max_recoveries` pauses fail to bring the sources back.

    A rate-limited (HTTP 429) lookup isn't a failure yet: the same game is retried after a
    growing wait, up to `throttle_retries` times, and the pause between games doubles (up to
    `max_delay_s`) for the rest of the run so the source isn't hit as hard again.
    """

    def __init__(
        self,
        cache: GameCache,
        provider: PlaytimeProvider,
        delay_s: float = 1.0,
        retry_missing_after_s: float = 30 * 24 * 3600,
        max_consecutive_failures: int = 5,
        failures: Optional[FailureRecorder] = None,
        diagnostics: Optional[FailureDiagnostics] = None,
        cooldown_s: float = 30.0,
        max_cooldown_s: float = 300.0,
        max_recoveries: int = 3,
        throttle_retries: int = 3,
        throttle_wait_s: float = 15.0,
        max_delay_s: float = 8.0,
        sleep: Optional[Callable[[float], object]] = None,
        on_run_complete: Optional[Callable[[], None]] = None,
    ):
        self._cache = cache
        self._provider = provider
        self._delay = delay_s
        self._retry_after = retry_missing_after_s
        self._max_failures = max_consecutive_failures
        self._failures: FailureRecorder = failures if failures is not None else _NoFailureLog()
        self._diagnostics: FailureDiagnostics = diagnostics if diagnostics is not None else _NoDiagnostics()
        self._cooldown = cooldown_s
        self._max_cooldown = max_cooldown_s
        self._max_recoveries = max_recoveries
        self._throttle_retries = throttle_retries
        self._throttle_wait = throttle_wait_s
        self._max_delay = max_delay_s
        self._stop = threading.Event()
        # Waiting on the stop event keeps delays and outage cooldowns interruptible by stop().
        self._sleep = sleep if sleep is not None else self._stop.wait
        self._on_run_complete = on_run_complete
        self._status = EnrichmentStatus()
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None

    def status(self) -> dict:
        with self._lock:
            return asdict(self._status)

    def pending(self, games: Sequence[SteamGame], force: bool = False) -> list[SteamGame]:
        """Games to look up, with ones that failed last time queued after everything else."""
        if force:
            todo = list(games)
        else:
            todo = [g for g in games
                    if self._failures.get(g.appid) is not None
                    or self._cache.needs_lookup(g.appid, g.name, self._retry_after)]
        return sorted(todo, key=lambda g: self._failures.get(g.appid) is not None)

    def start(self, games: Sequence[SteamGame], force: bool = False) -> bool:
        """Starts a background run if one isn't active. Returns False if already running.

        `force` re-checks every game regardless of cache staleness (used by a full Rescan).
        """
        with self._lock:
            if self._thread and self._thread.is_alive():
                return False
            todo = self.pending(games, force=force)
            self._status = EnrichmentStatus(running=bool(todo), total=len(todo),
                                            message="fetching" if todo else "cache up to date")
            if not todo:
                return True
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, args=(todo,), name="playtime-enrich", daemon=True)
            self._thread.start()
            return True

    def stop(self) -> None:
        self._stop.set()

    def refresh_one(self, game: SteamGame) -> Tuple[bool, str]:
        """Looks one game up right now, regardless of cache staleness, on the caller's thread.

        Returns `(ok, reason)`; a failure is tagged in the failure log just like in a scan run.
        """
        outcome = self._lookup(game)
        if not outcome.ok:
            self._failures.record(game.appid, game.name, outcome.reason)
        return outcome.ok, outcome.reason

    def _update(self, **changes) -> None:
        with self._lock:
            for key, value in changes.items():
                setattr(self._status, key, value)

    def _lookup(self, game: SteamGame) -> _Outcome:
        """Looks up and caches one game."""
        try:
            estimate = self._provider.lookup(game.appid, game.name)
        except LookupUnavailable as exc:
            reason = str(exc) or "Source unreachable"
            log.warning("Lookup unavailable for %s: %s", game.name, reason)
            self._diagnostics.write(game.appid, game.name, reason, getattr(exc, "details", []))
            return _Outcome(ok=False, network_error=True, throttled=getattr(exc, "throttled", False), reason=reason)
        except Exception as exc:  # a single bad entry must not take the whole run down
            log.exception("Lookup failed for %s (%s)", game.name, game.appid)
            reason = f"Lookup error: {type(exc).__name__}: {exc}"
            self._diagnostics.write(game.appid, game.name, reason, [{
                "provider": getattr(self._provider, "name", None), "kind": "crash",
                "error_type": type(exc).__name__, "http_status": None, "retry_after": None,
                "message": str(exc)}])
            return _Outcome(ok=False, reason=reason)
        self._cache.put(game.appid, game.name, estimate)
        self._failures.clear(game.appid)
        return _Outcome(ok=True)

    def _lookup_with_throttle_retries(self, game: SteamGame) -> Tuple[_Outcome, bool]:
        """Returns the final outcome and whether the source rate-limited us along the way."""
        outcome = self._lookup(game)
        throttled = outcome.throttled
        wait = self._throttle_wait
        for attempt in range(1, self._throttle_retries + 1):
            if not outcome.throttled or self._stop.is_set():
                break
            log.warning("Rate-limited while looking up %s; retrying in %gs (%d/%d)",
                        game.name, wait, attempt, self._throttle_retries)
            self._update(message=f"rate-limited by playtime source; retrying in {wait:g}s "
                                 f"({attempt}/{self._throttle_retries})")
            self._sleep(wait)
            wait = min(wait * 2, self._max_cooldown)
            outcome = self._lookup(game)
        return outcome, throttled

    def _run(self, todo: list[SteamGame]) -> None:
        try:
            self._run_lookups(todo)
        except Exception:
            log.exception("Playtime enrichment run crashed")
            self._update(message="stopped after an unexpected error")
        finally:
            self._update(running=False, current=None)
            if self._on_run_complete is not None:
                try:
                    self._on_run_complete()
                except Exception:
                    log.exception("on_run_complete callback failed")

    def _run_lookups(self, todo: list[SteamGame]) -> None:
        streak = 0
        recoveries = 0
        cooldown = self._cooldown
        failed = 0
        pace = self._delay
        for index, game in enumerate(todo, start=1):
            if self._stop.is_set():
                self._update(message="stopped")
                return
            self._update(current=game.name)
            outcome, was_throttled = self._lookup_with_throttle_retries(game)
            ok, network_error, reason = outcome.ok, outcome.network_error, outcome.reason
            if was_throttled and pace < self._max_delay:
                pace = min(max(pace * 2, 1.0), self._max_delay)
                log.info("Slowing playtime lookups to one every %gs after rate limiting", pace)
            if ok:
                if streak >= self._max_failures or recoveries:
                    log.info("Playtime sources reachable again")
                streak, recoveries, cooldown = 0, 0, self._cooldown
                self._update(done=index, offline=False, message="fetching")
            else:
                failed += 1
                self._failures.record(game.appid, game.name, reason)
                self._update(done=index, failed=failed)
                if network_error:
                    streak += 1
                if streak >= self._max_failures:
                    if recoveries >= self._max_recoveries:
                        remaining = todo[index:]
                        self._failures.record_many(((g.appid, g.name) for g in remaining),
                                                   SKIPPED_OFFLINE_REASON)
                        self._update(offline=True, failed=failed + len(remaining),
                                     message=f"{OFFLINE_GAVE_UP_MESSAGE} (last error: {reason})")
                        log.warning("Giving up playtime lookups after %d recoveries; last error: %s",
                                    recoveries, reason)
                        return
                    recoveries += 1
                    self._update(offline=True, message=(
                        f"network unavailable; retrying in {cooldown:g}s "
                        f"(attempt {recoveries}/{self._max_recoveries}; last error: {reason})"))
                    self._sleep(cooldown)
                    streak = 0
                    cooldown = min(cooldown * 2, self._max_cooldown)
                    continue
            self._sleep(pace)
        self._update(message=f"complete; {failed} failed" if failed else "complete")
