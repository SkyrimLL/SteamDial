"""Use case behind a card's "Refresh metadata" action: re-scan and re-fetch a single game.

Re-reads the game's Steam entry (title, installed state, hidden flag), then force-refreshes its
playtime estimate and artwork, without touching the rest of the library or any user override.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Protocol, Tuple

from models import SteamGame

log = logging.getLogger(__name__)


class GameLibrary(Protocol):
    def find(self, appid: int) -> Optional[SteamGame]: ...
    def replace_game(self, game: SteamGame) -> bool: ...


class LibraryScanner(Protocol):
    def scan(self) -> List[SteamGame]: ...


class PlaytimeRefresher(Protocol):
    def refresh_one(self, game: SteamGame) -> Tuple[bool, str]: ...


class ThumbnailRefresher(Protocol):
    def refresh(self, appid: int) -> Optional[Path]: ...


@dataclass(frozen=True)
class GameRefreshResult:
    game: SteamGame
    playtime_refreshed: bool
    playtime_error: Optional[str]
    thumbnail_refreshed: bool

    def to_dict(self) -> dict:
        return {
            "playtime_refreshed": self.playtime_refreshed,
            "playtime_error": self.playtime_error,
            "thumbnail_refreshed": self.thumbnail_refreshed,
        }


class GameRefreshService:
    def __init__(self, library: GameLibrary, scanner: LibraryScanner,
                 playtime: PlaytimeRefresher, thumbnails: ThumbnailRefresher):
        self._library = library
        self._scanner = scanner
        self._playtime = playtime
        self._thumbnails = thumbnails

    def refresh(self, appid: int, fetch: bool = True) -> GameRefreshResult:
        """Refreshes one game. With `fetch` False nothing goes online: only Steam's local
        files are re-read. Raises `KeyError` when the game isn't in the library.
        """
        game = self._library.find(appid)
        if game is None:
            raise KeyError(appid)
        if not game.manual:
            game = self._rescan_steam_entry(game)
        if not fetch:
            return GameRefreshResult(game, False, None, False)

        playtime_ok, reason = self._playtime.refresh_one(game)
        # A manually added game's synthetic AppID means nothing to the artwork providers.
        if not game.manual:
            self._thumbnails.refresh(appid)
        return GameRefreshResult(
            game=game,
            playtime_refreshed=playtime_ok,
            playtime_error=None if playtime_ok else reason,
            thumbnail_refreshed=not game.manual,
        )

    def _rescan_steam_entry(self, game: SteamGame) -> SteamGame:
        """Picks this game's fresh entry out of a Steam scan; keeps the old one if it's gone."""
        fresh = next((g for g in self._scanner.scan() if g.appid == game.appid), None)
        if fresh is None:
            log.info("App %s no longer found in the Steam library; keeping its current entry", game.appid)
            return game
        if fresh != game:
            self._library.replace_game(fresh)
        return fresh
