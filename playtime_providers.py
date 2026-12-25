"""Playtime estimate sources (Strategy pattern) behind a single `PlaytimeProvider` protocol."""
from __future__ import annotations

import logging
import re
import threading
from typing import Optional, Protocol, Sequence

import requests

from models import PRIMARY_PLAYTIME_SOURCE, PlaytimeEstimate

log = logging.getLogger(__name__)


def describe_failure(provider: str, message: str, cause: Optional[BaseException] = None,
                     http_status: Optional[int] = None) -> dict:
    """Classifies a source failure for later analysis (throttling vs. outage vs. API change)."""
    status = http_status
    retry_after = None
    response = getattr(cause, "response", None)
    if status is None and response is not None and getattr(response, "status_code", None) is not None:
        status = int(response.status_code)
        retry_after = response.headers.get("Retry-After") if getattr(response, "headers", None) else None
    if status == 429:
        kind = "throttled"
    elif status is not None and status >= 500:
        kind = "server_error"
    elif status is not None:
        kind = "http_error"
    elif cause is None:
        kind = "no_response"
    elif isinstance(cause, ValueError):
        # Checked before OSError: requests' JSONDecodeError is both. The source answered, just
        # not with what the client expected — typically a site/API change.
        kind = "bad_response"
    elif isinstance(cause, (requests.Timeout, TimeoutError)):
        kind = "timeout"
    elif isinstance(cause, (requests.ConnectionError, ConnectionError, OSError)):
        kind = "connection"
    else:
        kind = "error"
    return {
        "provider": provider,
        "kind": kind,
        "error_type": type(cause).__name__ if cause is not None else None,
        "http_status": status,
        "retry_after": retry_after,
        "message": message,
    }


class LookupUnavailable(Exception):
    """Source could not be reached; the result must not be cached as 'not found'.

    `details` holds one `describe_failure` dict per source that failed.
    """

    def __init__(self, message: str, *, provider: Optional[str] = None,
                 cause: Optional[BaseException] = None, http_status: Optional[int] = None,
                 details: Optional[list[dict]] = None):
        super().__init__(message)
        if details is None:
            details = [describe_failure(provider, message, cause, http_status)] if provider else []
        self.details = details

    @property
    def throttled(self) -> bool:
        return any(detail.get("kind") == "throttled" for detail in self.details)


class PlaytimeProvider(Protocol):
    name: str

    def lookup(self, appid: int, title: str) -> Optional[PlaytimeEstimate]:
        """Returns an estimate, None if the game is unknown, or raises LookupUnavailable."""
        ...


_TRADEMARKS = re.compile(r"[™®©]")
_EDITION_SUFFIX = re.compile(
    r"\s*[-:–]?\s*\(?(game of the year|goty|definitive|enhanced|complete|remastered|special|anniversary|"
    r"deluxe|ultimate|gold|director'?s cut)( edition)?\)?\s*$",
    re.IGNORECASE,
)


def title_variants(title: str) -> list[str]:
    """Raw title first, then progressively simplified forms that match HLTB naming better."""
    cleaned = _TRADEMARKS.sub("", title).strip()
    variants = [cleaned]
    stripped = _EDITION_SUFFIX.sub("", cleaned).strip()
    if stripped and stripped not in variants:
        variants.append(stripped)
    # Stylized ALL-CAPS Steam titles (e.g. "SUCCUBUS") throw off HLTB's search ranking, which
    # indexes most games in title case; re-casing surfaces the right entry instead of a
    # same-cased decoy (e.g. a short "Prologue"/demo listing).
    for variant in list(variants):
        if variant.isupper():
            titlecased = " ".join(word.capitalize() for word in variant.split(" "))
            if titlecased not in variants:
                variants.append(titlecased)
    return variants


class _HttpStatusCapture(logging.Handler):
    """Collects the HTTP status codes `howlongtobeatpy` only reports through its debug log.

    The library turns any non-200 answer (e.g. 429 on the auth token, then 403 on the search)
    into a bare `None`, so this is the only way to tell throttling from other failures.
    """

    _PATTERN = re.compile(r"bad request (\d{3})")

    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self._local = threading.local()

    def reset(self) -> None:
        self._local.statuses = []

    def statuses(self) -> list[int]:
        return list(getattr(self._local, "statuses", []))

    def emit(self, record: logging.LogRecord) -> None:
        match = self._PATTERN.search(record.getMessage())
        if match:
            self._local.statuses = self.statuses() + [int(match.group(1))]


def _hltb_library_logger() -> logging.Logger:
    try:
        from howlongtobeatpy.HTMLRequests import HTMLRequests
        custom = getattr(HTMLRequests, "CUSTOM_LOGGER", None)
        if isinstance(custom, logging.Logger):
            return custom
    except ImportError:
        pass
    return logging.getLogger("__howlongtobeatpy__")


class HowLongToBeatProvider:
    """Adapter over the `howlongtobeatpy` package."""

    name = PRIMARY_PLAYTIME_SOURCE

    def __init__(self, min_similarity: float = 0.55, client=None):
        from howlongtobeatpy import HowLongToBeat  # deferred so the app still starts without it

        # HLTB site changes break older client versions, so record which one this run uses.
        try:
            from importlib.metadata import version
            log.info("Using howlongtobeatpy %s", version("howlongtobeatpy"))
        except Exception:
            pass
        self._client = client if client is not None else HowLongToBeat()
        self._min_similarity = min_similarity
        self._status_capture = _HttpStatusCapture()
        _hltb_library_logger().addHandler(self._status_capture)

    def _failed_request(self) -> LookupUnavailable:
        statuses = self._status_capture.statuses()
        if not statuses:
            return LookupUnavailable("HLTB request failed (no response)", provider=self.name)
        # A 429 anywhere in the exchange is the root cause even if a later step reports 403.
        status = 429 if 429 in statuses else statuses[-1]
        codes = ", ".join(str(code) for code in statuses)
        return LookupUnavailable(f"HLTB request failed (HTTP {codes})", provider=self.name, http_status=status)

    def lookup(self, appid: int, title: str) -> Optional[PlaytimeEstimate]:
        # Collect candidates across all title variants rather than stopping at the first
        # variant with an acceptable match: a stylized/ALL-CAPS title can return a decoy
        # (e.g. a short prologue/demo) that still clears the similarity threshold, while a
        # later variant would have found the real game with a much higher similarity.
        best = None
        for variant in title_variants(title):
            self._status_capture.reset()
            try:
                results = self._client.search(variant)
            except Exception as exc:  # third-party lib raises assorted network/parse errors
                raise LookupUnavailable(f"HLTB error: {type(exc).__name__}: {exc}",
                                        provider=self.name, cause=exc) from exc
            if results is None:
                raise self._failed_request()
            candidate = max(results, key=lambda r: r.similarity, default=None)
            if candidate is not None and (best is None or candidate.similarity > best.similarity):
                best = candidate
            if best is not None and best.similarity >= 1.0:
                break  # exact match found, no point trying further variants
        if best is None or best.similarity < self._min_similarity:
            return None
        main = best.main_story or best.main_extra or best.completionist
        if not main:
            return None
        return PlaytimeEstimate(
            main_hours=round(float(main), 1),
            extra_hours=round(float(best.main_extra), 1) if best.main_extra else None,
            completionist_hours=round(float(best.completionist), 1) if best.completionist else None,
            source=self.name,
            matched_name=best.game_name,
        )


class SteamSpyProvider:
    """Fallback using SteamSpy's median playtime of owners (minutes)."""

    name = "steamspy"
    _URL = "https://steamspy.com/api.php"

    def __init__(self, session: Optional[requests.Session] = None, timeout: float = 10.0):
        self._session = session or requests.Session()
        self._timeout = timeout

    def lookup(self, appid: int, title: str) -> Optional[PlaytimeEstimate]:
        try:
            resp = self._session.get(
                self._URL, params={"request": "appdetails", "appid": appid}, timeout=self._timeout
            )
            resp.raise_for_status()
            data = resp.json()
        except (requests.RequestException, ValueError) as exc:
            raise LookupUnavailable(f"SteamSpy error: {type(exc).__name__}: {exc}",
                                    provider=self.name, cause=exc) from exc

        minutes = data.get("median_forever") or data.get("average_forever") or 0
        if not minutes:
            return None
        return PlaytimeEstimate(
            main_hours=round(minutes / 60.0, 1),
            source=self.name,
            matched_name=data.get("name") or title,
        )


class ChainedPlaytimeProvider:
    """Tries providers in order; first hit wins (Chain of Responsibility)."""

    name = "chain"

    def __init__(self, providers: Sequence[PlaytimeProvider]):
        self._providers = list(providers)

    def lookup(self, appid: int, title: str) -> Optional[PlaytimeEstimate]:
        failures: list[LookupUnavailable] = []
        for provider in self._providers:
            try:
                result = provider.lookup(appid, title)
            except LookupUnavailable as exc:
                log.debug("%s unavailable for %s: %s", provider.name, title, exc)
                failures.append(exc)
                continue
            if result is not None:
                return result
        if failures:
            raise LookupUnavailable(
                "; ".join(str(exc) for exc in failures),
                details=[detail for exc in failures for detail in exc.details],
            )
        return None


def default_provider() -> PlaytimeProvider:
    providers: list[PlaytimeProvider] = []
    try:
        providers.append(HowLongToBeatProvider())
    except ImportError:
        log.warning("howlongtobeatpy not installed; HowLongToBeat lookups disabled")
    providers.append(SteamSpyProvider())
    return ChainedPlaytimeProvider(providers)
