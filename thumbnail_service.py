"""Resolves a servable thumbnail path for an AppID: manual override, Steam's own cache, our
cache, or a fresh download.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

from steam_parser import SteamLibraryScanner
from thumbnail_cache import ThumbnailCache
from thumbnail_providers import ThumbnailProvider, ThumbnailUnavailable

log = logging.getLogger(__name__)

_DEFAULT_RETRY_MISSING_AFTER_S = 7 * 24 * 3600


class ThumbnailService:
    def __init__(
        self,
        scanner: SteamLibraryScanner,
        cache: ThumbnailCache,
        provider: ThumbnailProvider,
        retry_missing_after_s: float = _DEFAULT_RETRY_MISSING_AFTER_S,
    ):
        self._scanner = scanner
        self._cache = cache
        self._provider = provider
        self._retry_after = retry_missing_after_s

    def local_only(self, appid: int) -> Optional[Path]:
        """Resolves without making any network request: manual override, then Steam's cache, then ours."""
        return (self._cache.get_override(appid)
                or self._scanner.local_header_image(appid)
                or self._cache.get_image(appid))

    def set_override(self, appid: int, content: bytes) -> Path:
        """Saves a user-uploaded image as the manual override thumbnail for `appid`."""
        return self._cache.store_override(appid, content)

    def override(self, appid: int) -> Optional[Path]:
        """The manual override image for `appid`, if the user supplied one."""
        return self._cache.get_override(appid)

    def remove_override(self, appid: int) -> bool:
        """Deletes the manual override so the game falls back to its regular artwork.
        Returns False when there was no override to remove.
        """
        return self._cache.remove_override(appid)

    def refresh(self, appid: int) -> Optional[Path]:
        """Re-downloads one game's artwork, ignoring both the cached copy and a prior "no
        artwork" verdict, and returns the path now served for it. The existing image is only
        replaced once a new one arrives; a manual override is kept and still takes priority.
        """
        try:
            content = self._provider.fetch(appid)
        except ThumbnailUnavailable as exc:
            log.info("Thumbnail refresh unavailable for app %s: %s", appid, exc)
            return self.local_only(appid)
        if content is not None:
            self._cache.store_image(appid, content)
        elif self.local_only(appid) is None:
            self._cache.mark_missing(appid)
        return self.local_only(appid)

    def invalidate_cache(self) -> None:
        """Forces every appid to be re-fetched from the provider next time it's displayed."""
        self._cache.invalidate_all()

    def retry_missing(self) -> None:
        """Lets games with no artwork be fetched again next time, keeping cached images."""
        self._cache.forget_missing()

    def discard(self, appid: int) -> None:
        """Drops one game's artwork entirely, including a manual override."""
        self._cache.discard(appid)

    def resolve(self, appid: int) -> Optional[Path]:
        found = self.local_only(appid)
        if found is not None:
            return found

        if not self._cache.needs_fetch(appid, self._retry_after):
            return None

        try:
            content = self._provider.fetch(appid)
        except ThumbnailUnavailable as exc:
            log.debug("Thumbnail fetch unavailable for app %s: %s", appid, exc)
            return None  # transient network issue: don't mark as confirmed-missing, just retry next time

        if content is None:
            self._cache.mark_missing(appid)
            return None
        return self._cache.store_image(appid, content)
