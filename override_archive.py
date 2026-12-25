"""Backs up and restores everything the user customised by hand, as a single zip file.

The archive holds the edit-panel overrides, the hand-filled completionist hours, the games
added by hand, and the custom thumbnails. `read_archive`/`write_archive` own the file format;
`OverrideArchiveService` is the export/import use case, which talks to each store through
the small protocols below so it stays unaware of how they persist their data.

Layout (version 1):
    manifest.json                  {"format": "steamdial-overrides", "version": 1, ...}
    user_overrides.json            {"games": {"<appid>": {hidden, completed, ...}}}
    completionist_overrides.json   {"games": [{"appid": ..., "completionist_hours": ...}]}
    manual_games.json              {"games": {"<appid>": {"name": ...}}}
    thumbnails/<appid>.<ext>       custom artwork (.jpg/.jpeg/.png/.webp)
"""
from __future__ import annotations

import io
import json
import logging
import math
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, Protocol, Tuple

from manual_games import is_manual_appid
from models import SteamGame
from thumbnail_cache import OVERRIDE_MAX_BYTES
from user_overrides import GameOverride

log = logging.getLogger(__name__)

ARCHIVE_FORMAT = "steamdial-overrides"
ARCHIVE_VERSION = 1
MAX_ARCHIVE_BYTES = 512 * 1024 * 1024
_MAX_JSON_BYTES = 32 * 1024 * 1024
_MAX_ENTRIES = 50_000

_MANIFEST = "manifest.json"
_USER_OVERRIDES = "user_overrides.json"
_COMPLETIONIST = "completionist_overrides.json"
_MANUAL_GAMES = "manual_games.json"
_THUMBNAIL_DIR = "thumbnails/"
_THUMBNAIL_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp")


class OverrideArchiveError(ValueError):
    """The uploaded file isn't a usable Steam Dial override archive."""


@dataclass
class ArchiveContents:
    user_overrides: Dict[int, GameOverride] = field(default_factory=dict)
    completionist_hours: Dict[int, float] = field(default_factory=dict)
    manual_games: Dict[int, str] = field(default_factory=dict)
    # AppID -> (file extension, image bytes)
    thumbnails: Dict[int, Tuple[str, bytes]] = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)


# --- File format -------------------------------------------------------------------------

def write_archive(contents: ArchiveContents, exported_at: float) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        manifest = {"format": ARCHIVE_FORMAT, "version": ARCHIVE_VERSION,
                    "exported_at": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(exported_at))}
        archive.writestr(_MANIFEST, json.dumps(manifest, indent=2))
        archive.writestr(_USER_OVERRIDES, json.dumps(
            {"games": {str(k): v.to_dict() for k, v in sorted(contents.user_overrides.items())}}, indent=2))
        archive.writestr(_COMPLETIONIST, json.dumps(
            {"games": [{"appid": k, "completionist_hours": v}
                       for k, v in sorted(contents.completionist_hours.items())]}, indent=2))
        archive.writestr(_MANUAL_GAMES, json.dumps(
            {"games": {str(k): {"name": v} for k, v in sorted(contents.manual_games.items())}},
            indent=2, ensure_ascii=False))
        for appid, (extension, content) in sorted(contents.thumbnails.items()):
            # Images are already compressed; deflating them again only costs time.
            archive.writestr(zipfile.ZipInfo(f"{_THUMBNAIL_DIR}{appid}{extension}"), content,
                             compress_type=zipfile.ZIP_STORED)
    return buffer.getvalue()


def read_archive(data: bytes) -> ArchiveContents:
    """Parses and validates an archive without touching any store.

    Raises `OverrideArchiveError` when the file as a whole is unusable; individual bad entries
    are skipped and reported in `ArchiveContents.warnings` instead.
    """
    if len(data) > MAX_ARCHIVE_BYTES:
        raise OverrideArchiveError(f"Archive is larger than {MAX_ARCHIVE_BYTES // (1024 * 1024)} MB")
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise OverrideArchiveError("The selected file is not a zip archive")
    with archive:
        infos = {info.filename: info for info in archive.infolist() if not info.is_dir()}
        if len(infos) > _MAX_ENTRIES:
            raise OverrideArchiveError("Archive contains too many files")
        manifest = _read_json(archive, infos, _MANIFEST, required=True)
        if not isinstance(manifest, dict) or manifest.get("format") != ARCHIVE_FORMAT:
            raise OverrideArchiveError("This zip file is not a Steam Dial override archive")
        if not isinstance(manifest.get("version"), int) or manifest["version"] > ARCHIVE_VERSION:
            raise OverrideArchiveError("This archive was made by a newer version of Steam Dial")

        contents = ArchiveContents()
        contents.user_overrides = _parse_user_overrides(_read_json(archive, infos, _USER_OVERRIDES), contents.warnings)
        contents.completionist_hours = _parse_completionist(_read_json(archive, infos, _COMPLETIONIST), contents.warnings)
        contents.manual_games = _parse_manual_games(_read_json(archive, infos, _MANUAL_GAMES), contents.warnings)
        contents.thumbnails = _read_thumbnails(archive, infos, contents.warnings)
        return contents


def _read_json(archive: zipfile.ZipFile, infos: Mapping[str, zipfile.ZipInfo], name: str,
               required: bool = False) -> Optional[object]:
    info = infos.get(name)
    if info is None:
        if required:
            raise OverrideArchiveError("This zip file is not a Steam Dial override archive")
        return None
    if info.file_size > _MAX_JSON_BYTES:
        raise OverrideArchiveError(f"{name} in the archive is too large")
    try:
        return json.loads(archive.read(info).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, zipfile.BadZipFile) as exc:
        raise OverrideArchiveError(f"{name} in the archive is unreadable ({exc})")


def _parse_appid(raw) -> Optional[int]:
    if isinstance(raw, bool):
        return None
    try:
        appid = int(raw)
    except (TypeError, ValueError):
        return None
    return appid if appid > 0 else None


def _parse_hours(raw) -> Optional[float]:
    """None for "no value"; raises `ValueError` for anything but a non-negative number."""
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw) or raw < 0:
        raise ValueError(f"invalid hours value {raw!r}")
    return float(raw)


def _games_section(raw, expected: type, name: str, warnings: List[str]):
    if raw is None:
        return expected()
    games = raw.get("games") if isinstance(raw, dict) else None
    if not isinstance(games, expected):
        warnings.append(f"{name} in the archive has an unexpected layout and was skipped")
        return expected()
    return games


def _parse_user_overrides(raw, warnings: List[str]) -> Dict[int, GameOverride]:
    result: Dict[int, GameOverride] = {}
    skipped = 0
    for key, value in _games_section(raw, dict, _USER_OVERRIDES, warnings).items():
        appid = _parse_appid(key)
        try:
            if appid is None or not isinstance(value, dict):
                raise ValueError(key)
            result[appid] = GameOverride(
                hidden=bool(value.get("hidden", False)),
                completed=bool(value.get("completed", False)),
                completionist_hours=_parse_hours(value.get("completionist_hours")),
                actual_hours=_parse_hours(value.get("actual_hours")),
            )
        except ValueError:
            skipped += 1
    if skipped:
        warnings.append(f"Skipped {skipped} malformed game override(s)")
    return result


def _parse_completionist(raw, warnings: List[str]) -> Dict[int, float]:
    result: Dict[int, float] = {}
    skipped = 0
    for game in _games_section(raw, list, _COMPLETIONIST, warnings):
        appid = _parse_appid(game.get("appid")) if isinstance(game, dict) else None
        try:
            hours = _parse_hours(game.get("completionist_hours")) if appid is not None else None
        except ValueError:
            hours = None
        if appid is None or hours is None:
            skipped += 1
            continue
        result[appid] = hours
    if skipped:
        warnings.append(f"Skipped {skipped} malformed completionist estimate(s)")
    return result


def _parse_manual_games(raw, warnings: List[str]) -> Dict[int, str]:
    result: Dict[int, str] = {}
    skipped = 0
    for key, value in _games_section(raw, dict, _MANUAL_GAMES, warnings).items():
        appid = _parse_appid(key)
        name = value.get("name") if isinstance(value, dict) else None
        if appid is None or not is_manual_appid(appid) or not isinstance(name, str) or not name.strip():
            skipped += 1
            continue
        result[appid] = name
    if skipped:
        warnings.append(f"Skipped {skipped} malformed added game(s)")
    return result


def _read_thumbnails(archive: zipfile.ZipFile, infos: Mapping[str, zipfile.ZipInfo],
                     warnings: List[str]) -> Dict[int, Tuple[str, bytes]]:
    result: Dict[int, Tuple[str, bytes]] = {}
    skipped = 0
    for name, info in infos.items():
        if not name.startswith(_THUMBNAIL_DIR):
            continue
        # Only the file name is trusted, and only as "<appid>.<ext>": nothing is extracted by path.
        path = Path(name[len(_THUMBNAIL_DIR):])
        extension = path.suffix.lower()
        appid = _parse_appid(path.stem) if path.stem.isdigit() and path.name == name[len(_THUMBNAIL_DIR):] else None
        if appid is None or extension not in _THUMBNAIL_EXTENSIONS or info.file_size > OVERRIDE_MAX_BYTES:
            skipped += 1
            continue
        try:
            result[appid] = (extension, archive.read(info))
        except (zipfile.BadZipFile, OSError):
            skipped += 1
    if skipped:
        warnings.append(f"Skipped {skipped} unusable thumbnail file(s)")
    return result


# --- Use case ----------------------------------------------------------------------------

class UserOverrideStore(Protocol):
    def snapshot(self) -> Dict[int, GameOverride]: ...

    def merge(self, entries: Mapping[int, GameOverride]) -> int: ...


class CompletionistOverrideStore(Protocol):
    def snapshot(self) -> Dict[int, float]: ...

    def merge(self, hours: Mapping[int, float]) -> int: ...


class ManualGameRegistry(Protocol):
    def snapshot(self) -> Dict[int, str]: ...

    def import_game(self, name: str, appid: int) -> Tuple[SteamGame, bool]: ...


class ThumbnailOverrideStore(Protocol):
    def override_images(self) -> Dict[int, Path]: ...

    def import_override(self, appid: int, extension: str, content: bytes) -> Path: ...


class LoadedLibrary(Protocol):
    def add_new_games(self, new_games: List[SteamGame]) -> List[SteamGame]: ...


@dataclass
class ImportSummary:
    user_overrides: int = 0
    completionist_overrides: int = 0
    manual_games_added: int = 0
    thumbnails: int = 0
    warnings: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "user_overrides": self.user_overrides,
            "completionist_overrides": self.completionist_overrides,
            "manual_games_added": self.manual_games_added,
            "thumbnails": self.thumbnails,
            "warnings": list(self.warnings),
        }


class OverrideArchiveService:
    """Exports every hand-made customisation to a zip, and merges one back in.

    Importing is a merge: entries in the archive replace the local ones for the same game, and
    everything else is kept. Games added by hand are matched by title, so restoring onto
    another install whose synthetic AppIDs differ still lands overrides and artwork on the
    right game.
    """

    def __init__(self, user_overrides: UserOverrideStore, completionist: CompletionistOverrideStore,
                 manual_games: ManualGameRegistry, thumbnails: ThumbnailOverrideStore,
                 library: LoadedLibrary, clock: Callable[[], float] = time.time):
        self._user_overrides = user_overrides
        self._completionist = completionist
        self._manual_games = manual_games
        self._thumbnails = thumbnails
        self._library = library
        self._clock = clock

    def export(self) -> bytes:
        contents = ArchiveContents(
            user_overrides=self._user_overrides.snapshot(),
            completionist_hours=self._completionist.snapshot(),
            manual_games=self._manual_games.snapshot(),
        )
        for appid, path in self._thumbnails.override_images().items():
            try:
                contents.thumbnails[appid] = (path.suffix.lower(), path.read_bytes())
            except OSError as exc:
                log.warning("Leaving unreadable thumbnail %s out of the export: %s", path, exc)
        return write_archive(contents, self._clock())

    def import_archive(self, data: bytes) -> ImportSummary:
        """Raises `OverrideArchiveError` for an unusable file, `OSError` when saving fails."""
        contents = read_archive(data)
        summary = ImportSummary(warnings=list(contents.warnings))

        appid_map, added = self._import_manual_games(contents.manual_games, summary)
        self._library.add_new_games(added)
        summary.manual_games_added = len(added)

        known_manual = set(self._manual_games.snapshot())
        orphaned = set()

        def remap(section: Mapping[int, object]) -> dict:
            result = {}
            for appid, value in section.items():
                local = appid_map.get(appid, appid)
                # Data for an added game that's in neither the archive nor this install has no
                # game to attach to.
                if is_manual_appid(local) and local not in known_manual:
                    orphaned.add(appid)
                    continue
                result[local] = value
            return result

        summary.user_overrides = self._user_overrides.merge(remap(contents.user_overrides))
        try:
            summary.completionist_overrides = self._completionist.merge(remap(contents.completionist_hours))
        except ValueError as exc:
            summary.warnings.append(f"Completionist estimates were not restored: {exc}")
        for appid, (extension, content) in remap(contents.thumbnails).items():
            try:
                self._thumbnails.import_override(appid, extension, content)
                summary.thumbnails += 1
            except ValueError as exc:
                summary.warnings.append(f"Thumbnail for {appid} was skipped: {exc}")
        if orphaned:
            summary.warnings.append(f"Skipped data for {len(orphaned)} added game(s) missing from the archive")
        return summary

    def _import_manual_games(self, games: Mapping[int, str],
                             summary: ImportSummary) -> Tuple[Dict[int, int], List[SteamGame]]:
        appid_map: Dict[int, int] = {}
        added: List[SteamGame] = []
        for archive_appid, name in sorted(games.items()):
            try:
                game, created = self._manual_games.import_game(name, archive_appid)
            except ValueError as exc:
                summary.warnings.append(f"Added game '{name[:60]}' was skipped: {exc}")
                continue
            appid_map[archive_appid] = game.appid
            if created:
                added.append(game)
        return appid_map, added
