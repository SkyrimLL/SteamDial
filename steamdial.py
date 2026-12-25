"""Steam Dial - a local, read-only Steam library browser with playtime-based recommendations.

Run:  python steamdial.py [--steam-root F:\\Steam] [--port 5000] [--browser]
"""
from __future__ import annotations

import argparse
import io
import json
import logging
import logging.handlers
import math
import os
import sys
import threading
import time
from pathlib import Path

from dotenv import dotenv_values, load_dotenv, set_key
from flask import Flask, abort, jsonify, render_template, request, send_file

from cache_manager import GameCache
from actual_playtime_service import ActualPlaytimeService
from completionist_overrides import CompletionistOverrides
from enrichment import PlaytimeEnrichmentService
from game_refresh_service import GameRefreshService
from library_service import LibraryService
from lookup_failure_log import LookupFailureLog
from manual_game_service import ManualGameService
from manual_games import ManualGamesStore
from missing_playtime_log import MissingPlaytimeLogger
from new_games_watcher import NewGamesWatcher
from owned_games_cache import OwnedGamesCache
from override_archive import MAX_ARCHIVE_BYTES, OverrideArchiveError, OverrideArchiveService
from playtime_providers import default_provider
from recommender import PRESETS, PRESETS_BY_KEY, GameRecommender, TimeBudgetParser, TimeRange
from scan_failures import ScanFailureLog
from splash_screen import SplashScreen, create_splash_screen
from steam_parser import SteamLibraryScanner
from steam_root import SteamRootSettings, resolve_steam_root
from steam_web_api import SteamWebApiClient, resolve_steam_id64
from thumbnail_cache import ThumbnailCache
from thumbnail_providers import default_provider as default_thumbnail_provider
from thumbnail_service import ThumbnailService
from thumbnail_warmup import ThumbnailWarmupService
from user_overrides import UserOverrides

# Bundled, read-only assets (templates/static/icon): inside the PyInstaller bundle when frozen.
RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
# Writable app data (cache/thumbnails/.env): next to the executable when frozen, so it persists
# across runs instead of living in PyInstaller's onefile temp extraction folder.
BASE_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
ENV_PATH = BASE_DIR / ".env"
load_dotenv(ENV_PATH)
# Set in .env via Settings (or in the real environment); empty means "auto-detect on startup".
STEAM_ROOT_ENV_VAR = "STEAMDIAL_STEAM_ROOT"
DEFAULT_CACHE = DATA_DIR / "game_cache.json"
DEFAULT_THUMBNAIL_DIR = BASE_DIR / "thumbnails"
DEFAULT_MISSING_PLAYTIME_LOG = DATA_DIR / "missing_completionist.json"
DEFAULT_COMPLETIONIST_OVERRIDES = DATA_DIR / "missing_completionist_override.json"
DEFAULT_OWNED_GAMES_CACHE = DATA_DIR / "owned_games_cache.json"
DEFAULT_USER_OVERRIDES = DATA_DIR / "user_overrides.json"
DEFAULT_MANUAL_GAMES = DATA_DIR / "manual_games.json"
DEFAULT_SCAN_FAILURES = DATA_DIR / "scan_failures.json"
DEFAULT_LOOKUP_FAILURE_LOG = DATA_DIR / "lookup_failures.jsonl"
DEFAULT_APP_LOG = DATA_DIR / "steamdial.log"

log = logging.getLogger("steamdial")


def create_app(
    library: LibraryService,
    scanner: SteamLibraryScanner,
    enrichment: PlaytimeEnrichmentService,
    parser: TimeBudgetParser,
    recommender: GameRecommender,
    thumbnails: ThumbnailService,
    missing_playtime_log: MissingPlaytimeLogger,
    actual_playtime: ActualPlaytimeService,
    user_overrides: UserOverrides,
    manual_games: ManualGameService,
    new_games_watcher: NewGamesWatcher,
    thumbnail_warmup: ThumbnailWarmupService,
    steam_root_settings: SteamRootSettings,
    override_archive: OverrideArchiveService | None = None,
    allow_fetch: bool = True,
    game_refresh: GameRefreshService | None = None,
) -> Flask:
    app = Flask(
        __name__,
        template_folder=str(RESOURCE_DIR / "templates"),
        static_folder=str(RESOURCE_DIR / "assets"),
        static_url_path="",
    )
    if game_refresh is None:
        game_refresh = GameRefreshService(library, scanner, enrichment, thumbnails)

    @app.get("/")
    def index():
        return render_template("index.html", presets=PRESETS)

    def thumbnail_url(appid: int, path: Path | None) -> str:
        url = f"/thumb/{appid}"
        if path is not None:
            stat = path.stat()
            url += f"?v={stat.st_mtime_ns}-{stat.st_size}"
        return url

    def add_thumbnail_info(games: list[dict]) -> list[dict]:
        for game in games:
            path = thumbnails.local_only(game["appid"])
            game["has_thumbnail"] = path is not None
            game["thumbnail"] = thumbnail_url(game["appid"], path)
        return games

    def current_status() -> dict:
        status = enrichment.status()
        status["new_games_count"] = new_games_watcher.status()["count"]
        # Until the warm-up finishes, `has_thumbnail` below can still understate what's available.
        status["thumbnails_warming"] = thumbnail_warmup.is_running()
        return status

    @app.get("/api/games")
    def api_games():
        games = add_thumbnail_info(library.game_dicts())
        return jsonify(games=games, status=current_status())

    @app.get("/api/status")
    def api_status():
        return jsonify(current_status())

    @app.get("/api/settings")
    def api_settings_get():
        values = dotenv_values(ENV_PATH) if ENV_PATH.is_file() else {}
        return jsonify(
            steam_api_key=values.get("STEAM_API_KEY") or "",
            steamgriddb_api_key=values.get("STEAMGRIDDB_API_KEY") or "",
            steam_api_host="localhost",
            # Configured value (blank = auto-detect) vs. the folder this run actually scanned.
            steam_root=values.get(STEAM_ROOT_ENV_VAR) or "",
            steam_root_active=str(steam_root_settings.active),
            steam_root_valid=steam_root_settings.is_valid(),
        )

    @app.get("/api/settings/detect-steam-root")
    def api_detect_steam_root():
        detected = steam_root_settings.detect()
        return jsonify(steam_root=str(detected) if detected else "", found=detected is not None)

    @app.post("/api/settings")
    def api_settings_post():
        data = request.get_json(silent=True) or {}
        steam_api_key = str(data.get("steam_api_key", "")).strip()
        steamgriddb_api_key = str(data.get("steamgriddb_api_key", "")).strip()
        try:
            steam_root = steam_root_settings.validate(data.get("steam_root"))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        ENV_PATH.touch(exist_ok=True)
        set_key(str(ENV_PATH), "STEAM_API_KEY", steam_api_key)
        set_key(str(ENV_PATH), "STEAMGRIDDB_API_KEY", steamgriddb_api_key)
        set_key(str(ENV_PATH), STEAM_ROOT_ENV_VAR, str(steam_root) if steam_root else "")
        os.environ["STEAM_API_KEY"] = steam_api_key
        os.environ["STEAMGRIDDB_API_KEY"] = steamgriddb_api_key
        os.environ[STEAM_ROOT_ENV_VAR] = str(steam_root) if steam_root else ""
        return jsonify(ok=True, restart_required=True)

    @app.get("/api/overrides/export")
    def api_export_overrides():
        """Downloads every custom thumbnail and override as one zip, for backup or another PC."""
        if override_archive is None:
            abort(404)
        try:
            data = override_archive.export()
        except OSError:
            log.exception("Failed to export overrides")
            return jsonify(error="Could not build the override archive."), 500
        name = f"steamdial-overrides-{time.strftime('%Y%m%d-%H%M%S')}.zip"
        return send_file(io.BytesIO(data), mimetype="application/zip", as_attachment=True,
                         download_name=name, max_age=0)

    @app.post("/api/overrides/import")
    def api_import_overrides():
        """Merges an exported override archive into this install; archive entries win."""
        if override_archive is None:
            abort(404)
        file = request.files.get("archive")
        if file is None or not file.filename:
            return jsonify(error="No archive file provided"), 400
        data = file.read(MAX_ARCHIVE_BYTES + 1)
        try:
            summary = override_archive.import_archive(data)
        except OverrideArchiveError as exc:
            return jsonify(error=str(exc)), 400
        except OSError:
            log.exception("Failed to import override archive")
            return jsonify(error="Could not save the imported data. Check available disk space and folder permissions."), 500
        if summary.manual_games_added:
            _after_manual_game_change()
        return jsonify(ok=True, **summary.to_dict(), status=current_status())

    @app.post("/api/rescan")
    def api_rescan():
        """Re-discovers every game, then force-refreshes cached times bypassing normal
        cache-staleness checks. Manual overrides are left untouched.

        `scope` "all" (default) re-looks-up every game and re-downloads all thumbnails from
        scratch. `scope` "missing" only re-looks-up games with no time for `metric` (the same
        set the "No completion estimate" filter shows) and only downloads missing thumbnails.
        """
        data = request.get_json(silent=True) or {}
        scope = data.get("scope", "all")
        metric = data.get("metric", "completionist_hours")
        if scope not in ("all", "missing"):
            return jsonify(error=f"Unknown rescan scope '{scope}'"), 400
        if metric not in GameRecommender.METRICS:
            return jsonify(error=f"Unknown playtime metric '{metric}'"), 400
        games = library.rescan()
        if scope == "all":
            thumbnails.invalidate_cache()
            to_lookup = games
        else:
            thumbnails.retry_missing()
            missing = {d["appid"] for d in library.game_dicts() if d.get(metric) is None}
            to_lookup = [g for g in games if g.appid in missing]
        if allow_fetch:
            enrichment.start(to_lookup, force=True)
            # Resolving already-cached artwork is a no-op, so after a partial rescan this only
            # downloads thumbnails that are still missing.
            thumbnail_warmup.start(g.appid for g in games if not g.manual)
        missing_playtime_log.refresh_async(games)
        new_games_watcher.clear()
        if allow_fetch:
            # The rescan above used the previously-cached owned-games list; refresh it and flag
            # anything newly owned via the "Scan new games" button.
            new_games_watcher.check_async()
        return jsonify(count=len(games), status=current_status())

    @app.post("/api/scan-new-games")
    def api_scan_new_games():
        """Lighter-weight scan: only adds games the background watcher already flagged as new."""
        added = library.add_new_games(new_games_watcher.new_games())
        new_games_watcher.clear()
        if allow_fetch:
            enrichment.start(library.games)
            thumbnail_warmup.start(g.appid for g in added)
        missing_playtime_log.refresh_async(library.games)
        return jsonify(count=len(added), status=current_status())

    def _after_manual_game_change() -> None:
        """Re-runs the playtime lookup and missing-estimate report over the updated library."""
        if allow_fetch:
            enrichment.start(library.games)
        missing_playtime_log.refresh_async(library.games)

    @app.post("/api/manual-game")
    def api_add_manual_game():
        """Adds a local game Steam doesn't track. Only the title is collected here; artwork,
        play time and the rest stay with the edit panels the game's card already offers.
        """
        data = request.get_json(silent=True) or {}
        try:
            game = manual_games.add(str(data.get("name", "")))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except OSError:
            log.exception("Failed to save manually added game")
            return jsonify(error="Could not save the game. Check available disk space and folder permissions."), 500
        # Its synthetic AppID means nothing to the artwork providers, so no thumbnail warm-up:
        # the playtime lookup still works, since it matches on title.
        _after_manual_game_change()
        return jsonify(ok=True, appid=game.appid, name=game.name, status=current_status())

    @app.patch("/api/manual-game/<int:appid>")
    def api_rename_manual_game(appid: int):
        """Retitles an added game; its AppID stays, so artwork and overrides follow it."""
        data = request.get_json(silent=True) or {}
        try:
            game = manual_games.rename(appid, str(data.get("name", "")))
        except KeyError:
            return jsonify(error="Only games you added yourself can be renamed"), 404
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except OSError:
            log.exception("Failed to rename manually added game %s", appid)
            return jsonify(error="Could not save the new title. Check available disk space and folder permissions."), 500
        # The new title is a different game as far as the playtime cache is concerned, so the
        # refresh below re-runs the lookup for it.
        _after_manual_game_change()
        return jsonify(ok=True, appid=game.appid, name=game.name, status=current_status())

    @app.delete("/api/manual-game/<int:appid>")
    def api_delete_manual_game(appid: int):
        """Deletes an added game, along with the artwork, overrides and estimate stored for it."""
        try:
            game = manual_games.remove(appid)
        except KeyError:
            return jsonify(error="Only games you added yourself can be deleted"), 404
        except OSError:
            log.exception("Failed to delete manually added game %s", appid)
            return jsonify(error="Could not delete the game. Check available disk space and folder permissions."), 500
        _after_manual_game_change()
        return jsonify(ok=True, appid=game.appid, name=game.name, status=current_status())

    @app.get("/api/recommend")
    def api_recommend():
        preset_key = request.args.get("preset", "").strip()
        max_hours_param = request.args.get("max_hours", "").strip()
        query = request.args.get("q", "").strip()[:200]
        metric = request.args.get("metric", "completionist_hours").strip()
        include_hidden = request.args.get("include_hidden", "0").strip() == "1"
        if metric not in GameRecommender.METRICS:
            return jsonify(error=f"Unknown playtime metric '{metric}'"), 400
        if preset_key:
            preset = PRESETS_BY_KEY.get(preset_key)
            if preset is None:
                return jsonify(error=f"Unknown preset '{preset_key}'"), 400
            time_range = preset.range
        elif max_hours_param:
            # Driven by the "time budget" slider: an explicit upper bound rather than parsed text.
            # The slider supplies its own display label since it knows the configured scale top.
            try:
                max_hours = math.inf if max_hours_param.lower() == "inf" else float(max_hours_param)
            except ValueError:
                return jsonify(error=f"Invalid max_hours value '{max_hours_param}'"), 400
            if not math.isinf(max_hours) and max_hours <= 0:
                return jsonify(error="max_hours must be greater than 0"), 400
            label = request.args.get("label", "").strip()[:60] or f"Up to {max_hours:g} hours"
            time_range = TimeRange(0, max_hours, label)
        else:
            time_range = parser.parse(query)
            if time_range is None:
                return jsonify(error="Couldn't understand that time budget. Try e.g. 'under 4 hours' "
                                     "or 'a weekend game'."), 400
        games = recommender.recommend(library.game_dicts(), time_range, metric=metric, include_hidden=include_hidden)
        return jsonify(range=time_range.to_dict(), games=add_thumbnail_info(games))

    @app.get("/thumb/<int:appid>")
    def thumbnail(appid: int):
        if appid <= 0:
            abort(404)
        path = thumbnails.resolve(appid) if allow_fetch else thumbnails.local_only(appid)
        if path is None:
            abort(404)
        return send_file(path, mimetype="image/jpeg", max_age=0)

    @app.post("/api/thumbnail/<int:appid>/override")
    def upload_thumbnail_override(appid: int):
        if appid <= 0:
            abort(404)
        file = request.files.get("image")
        if file is None or not file.filename:
            return jsonify(error="No image file provided"), 400
        content = file.read()
        try:
            path = thumbnails.set_override(appid, content)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except OSError:
            log.exception("Failed to save thumbnail override for app %s", appid)
            return jsonify(error="Could not save the thumbnail. Check available disk space and folder permissions."), 500
        return jsonify(ok=True, thumbnail=thumbnail_url(appid, path))

    @app.get("/thumb/<int:appid>/override")
    def thumbnail_override(appid: int):
        """Serves only the user's custom thumbnail, so the thumbnail editor can preview it."""
        path = thumbnails.override(appid) if appid > 0 else None
        if path is None:
            abort(404)
        return send_file(path, max_age=0)

    @app.delete("/api/thumbnail/<int:appid>/override")
    def delete_thumbnail_override(appid: int):
        """Drops the custom thumbnail so the game goes back to its regular artwork."""
        if appid <= 0:
            abort(404)
        try:
            removed = thumbnails.remove_override(appid)
        except OSError:
            log.exception("Failed to remove thumbnail override for app %s", appid)
            return jsonify(error="Could not delete the custom thumbnail. Check folder permissions."), 500
        if not removed:
            return jsonify(error="This game has no custom thumbnail"), 404
        path = thumbnails.local_only(appid)
        return jsonify(ok=True, thumbnail=thumbnail_url(appid, path), has_thumbnail=path is not None)

    @app.post("/api/game/<int:appid>/refresh")
    def api_refresh_game(appid: int):
        """Re-scans one game and force-refreshes its playtime estimate and artwork. Manual
        overrides (edits and custom thumbnails) are left untouched and keep taking priority.
        """
        try:
            result = game_refresh.refresh(appid, fetch=allow_fetch)
        except KeyError:
            return jsonify(error="That game isn't in the library"), 404
        except OSError:
            log.exception("Failed to refresh app %s", appid)
            return jsonify(error="Could not save the refreshed data. Check available disk space and folder permissions."), 500
        missing_playtime_log.refresh_async(library.games)
        game = next((d for d in library.game_dicts() if d["appid"] == appid), None)
        if game is not None:
            add_thumbnail_info([game])
        return jsonify(ok=True, game=game, online=allow_fetch, **result.to_dict(), status=current_status())

    @app.post("/api/game/<int:appid>/override")
    def api_game_override(appid: int):
        if appid <= 0:
            abort(404)
        data = request.get_json(silent=True) or {}
        hidden = bool(data.get("hidden", False))
        completed = bool(data.get("completed", False))
        try:
            completionist_hours = _parse_optional_hours(data.get("completionist_hours"), "completionist_hours")
            actual_hours = _parse_optional_hours(data.get("actual_hours"), "actual_hours")
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        user_overrides.set(appid, hidden=hidden, completed=completed,
                           completionist_hours=completionist_hours, actual_hours=actual_hours)
        return jsonify(ok=True)

    return app


def _parse_optional_hours(raw, field: str) -> float | None:
    """Reads an optional non-negative hours value; empty/missing means "no override"."""
    if raw in (None, ""):
        return None
    try:
        hours = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f"{field} must be a number")
    if hours < 0:
        raise ValueError(f"{field} must not be negative")
    return hours


def _configure_logging(log_file: Path) -> None:
    handlers: list[logging.Handler] = []
    if sys.stderr is not None:  # None in the console-less windowed build
        handlers.append(logging.StreamHandler())
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.handlers.RotatingFileHandler(
            log_file, maxBytes=1024 * 1024, backupCount=3, encoding="utf-8"))
    except OSError as exc:
        print(f"Could not open log file {log_file}: {exc}", file=sys.stderr or sys.stdout)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        handlers=handlers or None)


def main() -> None:
    cli = argparse.ArgumentParser(description="Steam Dial local library browser")
    cli.add_argument("--steam-root", default=None,
                      help="Steam install folder (read-only); auto-detected when omitted")
    cli.add_argument("--cache", default=str(DEFAULT_CACHE), help="Path of the playtime cache JSON")
    cli.add_argument("--thumbnail-cache", default=str(DEFAULT_THUMBNAIL_DIR), help="Folder for downloaded thumbnails")
    cli.add_argument("--missing-playtime-log", default=str(DEFAULT_MISSING_PLAYTIME_LOG),
                      help="JSON file listing games with no completionist playtime estimate")
    cli.add_argument("--completionist-overrides", default=str(DEFAULT_COMPLETIONIST_OVERRIDES),
                      help="JSON file with manually supplied completionist_hours, used to patch cache gaps")
    cli.add_argument("--owned-games-cache", default=str(DEFAULT_OWNED_GAMES_CACHE),
                      help="JSON file caching the account's owned-games list from the Steam Web API")
    cli.add_argument("--user-overrides", default=str(DEFAULT_USER_OVERRIDES),
                      help="JSON file with per-game hidden/completed/completionist_hours overrides set via the edit panel")
    cli.add_argument("--manual-games", default=str(DEFAULT_MANUAL_GAMES),
                      help="JSON file listing local games added by hand that Steam doesn't track")
    cli.add_argument("--scan-failures", default=str(DEFAULT_SCAN_FAILURES),
                      help="JSON file tagging games whose playtime lookup failed during a scan")
    cli.add_argument("--lookup-failure-log", default=str(DEFAULT_LOOKUP_FAILURE_LOG),
                      help="JSON Lines history of every failed playtime lookup, with per-source error details")
    cli.add_argument("--log-file", default=str(DEFAULT_APP_LOG),
                      help="Rotating application log file (the windowed app has no console)")
    cli.add_argument("--steamgriddb-api-key", default=os.environ.get("STEAMGRIDDB_API_KEY"),
                      help="Optional SteamGridDB API key, used as a fallback thumbnail source")
    cli.add_argument("--steam-api-key", default=os.environ.get("STEAM_API_KEY"),
                      help="Optional Steam Web API key, used to fetch actual playtime and a fallback icon image")
    cli.add_argument("--host", default="127.0.0.1")
    cli.add_argument("--port", type=int, default=5000)
    cli.add_argument("--no-fetch", action="store_true", help="Never go online; use cached playtimes only")
    cli.add_argument("--browser", action="store_true",
                      help="Open in a regular browser tab instead of a native app window")
    args = cli.parse_args()

    _configure_logging(Path(args.log_file))

    splash = create_splash_screen()
    try:
        _start(args, splash)
    finally:
        # Safety net: a crash during startup must never leave an always-on-top splash orphaned.
        splash.close()


def _start(args: argparse.Namespace, splash: SplashScreen) -> None:
    splash.update_text("Locating Steam library...")
    steam_root = resolve_steam_root(args.steam_root or os.environ.get(STEAM_ROOT_ENV_VAR))
    steam_root_settings = SteamRootSettings(steam_root)
    if steam_root_settings.is_valid():
        log.info("Using Steam library at %s", steam_root)
    else:
        log.warning("No Steam library found at %s - set the Steam library folder in Settings", steam_root)
    cache = GameCache(Path(args.cache), forbidden_root=steam_root)

    steam_id64 = resolve_steam_id64(steam_root) if args.steam_api_key else None
    web_api_client = SteamWebApiClient(args.steam_api_key, steam_id64) if args.steam_api_key and steam_id64 else None
    if args.steam_api_key and steam_id64 is None:
        log.warning("STEAM_API_KEY is set but no local Steam profile was found under %s; "
                    "owned games and actual playtime won't be fetched", steam_root / "userdata")
    owned_games_cache = OwnedGamesCache(Path(args.owned_games_cache), web_api_client)
    actual_playtime = ActualPlaytimeService(owned_games_cache)

    completionist_overrides = CompletionistOverrides(Path(args.completionist_overrides))
    user_overrides = UserOverrides(Path(args.user_overrides))
    manual_games_store = ManualGamesStore(Path(args.manual_games))
    scan_failures = ScanFailureLog(Path(args.scan_failures))

    scanner = SteamLibraryScanner(steam_root, owned_games=owned_games_cache.snapshot)
    library = LibraryService(scanner, cache, actual_playtime, completionist_overrides, user_overrides,
                             manual_games_store, scan_failures)
    missing_playtime_log = MissingPlaytimeLogger(cache, Path(args.missing_playtime_log), completionist_overrides)
    enrichment = PlaytimeEnrichmentService(
        cache, default_provider(), failures=scan_failures,
        diagnostics=LookupFailureLog(Path(args.lookup_failure_log)),
        on_run_complete=lambda: missing_playtime_log.refresh_async(library.games),
    )
    thumbnail_cache = ThumbnailCache(Path(args.thumbnail_cache), forbidden_root=steam_root)
    thumbnails = ThumbnailService(
        scanner, thumbnail_cache,
        default_thumbnail_provider(steamgriddb_api_key=args.steamgriddb_api_key, actual_playtime=actual_playtime),
    )
    # Deleting an added game must leave nothing behind under its AppID.
    manual_games = ManualGameService(manual_games_store, library, (user_overrides, thumbnails, cache, scan_failures))
    override_archive = OverrideArchiveService(user_overrides, completionist_overrides, manual_games_store,
                                              thumbnail_cache, library)

    splash.update_text("Scanning Steam library...")
    games = library.rescan()
    if not args.no_fetch:
        enrichment.start(games)
    missing_playtime_log.refresh_async(games)

    # Downloads any artwork not cached yet, so the library's "no thumbnail" state is accurate
    # instead of just reflecting whichever cards happened to be rendered already.
    thumbnail_warmup = ThumbnailWarmupService(thumbnails)
    if not args.no_fetch:
        thumbnail_warmup.start(g.appid for g in games if not g.manual)

    # Its first check (run immediately on start) also refreshes the owned-games list from the Steam Web API.
    splash.update_text("Checking for new games...")
    new_games_watcher = NewGamesWatcher(library, scanner, owned_games_cache if not args.no_fetch else None)
    new_games_watcher.start()

    app = create_app(library, scanner, enrichment, TimeBudgetParser(), GameRecommender(), thumbnails,
                     missing_playtime_log, actual_playtime, user_overrides, manual_games,
                     new_games_watcher, thumbnail_warmup, steam_root_settings, override_archive,
                     allow_fetch=not args.no_fetch,
                     game_refresh=GameRefreshService(library, scanner, enrichment, thumbnails))

    splash.update_text("Opening Steam Dial...")
    if args.browser:
        log.info("Steam Dial running at http://%s:%d", args.host, args.port)
        # app.run() blocks until exit, and the browser tab is out of our control, so this is the last chance.
        splash.close()
        app.run(host=args.host, port=args.port, debug=False, use_reloader=False)
    else:
        _run_in_window(app, args.host, args.port, splash)


DEFAULT_ICON = RESOURCE_DIR / "assets" / "app-icon.ico"
WINDOW_STATE_PATH = DATA_DIR / "window_state.json"
WINDOW_MIN_SIZE = (900, 600)


def _load_window_size() -> tuple[int, int]:
    try:
        state = json.loads(WINDOW_STATE_PATH.read_text(encoding="utf-8"))
        width, height = int(state["width"]), int(state["height"])
        return max(width, WINDOW_MIN_SIZE[0]), max(height, WINDOW_MIN_SIZE[1])
    except Exception:
        return 1280, 860


def _save_window_size(window) -> None:
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        WINDOW_STATE_PATH.write_text(
            json.dumps({"width": window.width, "height": window.height}), encoding="utf-8",
        )
    except Exception:
        log.exception("Failed to save window size")


def _run_in_window(app: Flask, host: str, port: int, splash: SplashScreen) -> None:
    """Serves Flask on a background thread and shows it in a native OS window (no browser tab/chrome)."""
    import webview

    if os.name == "nt":
        import ctypes
        # Gives the taskbar a distinct app identity, so it stops grouping/iconing this window under python.exe.
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("SteamDial.App")

    # pywebview cancels every download by default; enabling it shows a native Save dialog,
    # which the Settings "Export overrides" button relies on.
    webview.settings["ALLOW_DOWNLOADS"] = True

    server = threading.Thread(
        target=app.run, kwargs={"host": host, "port": port, "debug": False, "use_reloader": False}, daemon=True,
    )
    server.start()
    log.info("Steam Dial running in its own window (http://%s:%d)", host, port)
    title = "Steam Dial"
    width, height = _load_window_size()
    window = webview.create_window(
        title, f"http://{host}:{port}", width=width, height=height, min_size=WINDOW_MIN_SIZE,
        background_color="#0e141b",
    )
    if window is not None:
        window.events.closing += lambda: _save_window_size(window)
        # `loaded` (DOM ready) rather than `shown`, so the splash hands over to a painted page.
        window.events.loaded += splash.close
        if os.name == "nt":
            window.events.shown += lambda: _enable_dark_title_bar(title)
            window.events.shown += lambda: _set_window_icon(title, DEFAULT_ICON)
    # private_mode defaults to True, which gives WebView2 a fresh, auto-deleted profile every
    # launch (PyInstaller onefile's changing _MEIPASS makes this worse) — localStorage prefs
    # like sort/filter selections would never survive a restart without this.
    webview.start(private_mode=False, storage_path=str(DATA_DIR / "webview_cache"))


def _enable_dark_title_bar(window_title: str) -> None:
    """Dark-themes the native window's title bar/border via the Windows DWM API (Windows 10 20H1+)."""
    import ctypes

    dwmapi = ctypes.windll.dwmapi
    hwnd = ctypes.windll.user32.FindWindowW(None, window_title)
    if not hwnd:
        return
    use_dark_mode = ctypes.c_int(1)
    for attribute in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE: 20 on Win10 20H1+, 19 on earlier builds
        if dwmapi.DwmSetWindowAttribute(hwnd, attribute, ctypes.byref(use_dark_mode), ctypes.sizeof(use_dark_mode)) == 0:
            break


def _set_window_icon(window_title: str, icon_path: Path) -> None:
    """Sets the window/taskbar icon via WM_SETICON (pywebview's own `icon` start() arg is GTK/QT-only)."""
    import ctypes

    if not icon_path.is_file():
        return
    user32 = ctypes.windll.user32
    user32.FindWindowW.restype = ctypes.c_void_p
    hwnd = user32.FindWindowW(None, window_title)
    if not hwnd:
        return
    IMAGE_ICON, LR_LOADFROMFILE, LR_DEFAULTSIZE = 1, 0x0010, 0x0040
    user32.LoadImageW.restype = ctypes.c_void_p
    hicon = user32.LoadImageW(None, str(icon_path), IMAGE_ICON, 0, 0, LR_LOADFROMFILE | LR_DEFAULTSIZE)
    if not hicon:
        return
    user32.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_void_p]
    user32.SendMessageW.restype = ctypes.c_void_p
    WM_SETICON, ICON_SMALL, ICON_BIG = 0x0080, 0, 1
    user32.SendMessageW(hwnd, WM_SETICON, ICON_SMALL, hicon)
    user32.SendMessageW(hwnd, WM_SETICON, ICON_BIG, hicon)
    # The taskbar button reads the *class* icon, not just WM_SETICON, so set both.
    GCLP_HICON, GCLP_HICONSM = -14, -34
    user32.SetClassLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
    user32.SetClassLongPtrW.restype = ctypes.c_void_p
    user32.SetClassLongPtrW(hwnd, GCLP_HICON, hicon)
    user32.SetClassLongPtrW(hwnd, GCLP_HICONSM, hicon)



if __name__ == "__main__":
    main()
