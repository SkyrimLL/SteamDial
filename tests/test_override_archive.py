import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock

from completionist_overrides import CompletionistOverrides
from manual_games import MANUAL_APPID_BASE, ManualGamesStore
from override_archive import OverrideArchiveError, OverrideArchiveService
from recommender import GameRecommender, TimeBudgetParser
from steamdial import create_app
from thumbnail_cache import ThumbnailCache
from user_overrides import GameOverride, UserOverrides

JPEG = b"\xff\xd8\xffjpeg"
PNG = b"\x89PNG\r\n\x1a\npng"
STEAM_APPID = 440


class Install:
    """One Steam Dial data folder with real stores, as the archive service sees it."""

    def __init__(self, root: Path):
        self.user_overrides = UserOverrides(root / "user_overrides.json")
        self.completionist = CompletionistOverrides(root / "completionist.json")
        self.manual_games = ManualGamesStore(root / "manual_games.json")
        self.thumbnails = ThumbnailCache(root / "thumbnails")
        self.library = Mock()
        self.service = OverrideArchiveService(self.user_overrides, self.completionist, self.manual_games,
                                              self.thumbnails, self.library)


class OverrideArchiveServiceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = Install(self.root / "source")
        self.target = Install(self.root / "target")

    def test_export_then_import_restores_everything_on_a_fresh_install(self):
        game = self.source.manual_games.add("Disco Elysium")
        self.source.user_overrides.set(STEAM_APPID, hidden=True, completed=False, completionist_hours=12.5)
        self.source.user_overrides.set(game.appid, hidden=False, completed=True, completionist_hours=None,
                                       actual_hours=40)
        self.source.completionist.merge({STEAM_APPID: 30.0})
        self.source.thumbnails.store_override(STEAM_APPID, JPEG)
        self.source.thumbnails.import_override(game.appid, ".png", PNG)

        summary = self.target.service.import_archive(self.source.service.export())

        self.assertEqual(summary.warnings, [])
        self.assertEqual(self.target.manual_games.snapshot(), {game.appid: "Disco Elysium"})
        self.target.library.add_new_games.assert_called_once()
        self.assertEqual(self.target.user_overrides.snapshot(), self.source.user_overrides.snapshot())
        self.assertEqual(CompletionistOverrides(self.target.completionist.path).get(STEAM_APPID), 30.0)
        self.assertEqual(self.target.thumbnails.get_override(STEAM_APPID).read_bytes(), JPEG)
        self.assertEqual(self.target.thumbnails.get_override(game.appid).read_bytes(), PNG)

    def test_added_games_are_matched_by_title_when_appids_differ(self):
        self.target.manual_games.add("Something Else")  # takes the AppID the source used
        existing = self.target.manual_games.add("hades")
        game = self.source.manual_games.add("Hades")
        self.source.user_overrides.set(game.appid, hidden=True, completed=False, completionist_hours=None)
        self.source.thumbnails.store_override(game.appid, JPEG)

        summary = self.target.service.import_archive(self.source.service.export())

        self.assertEqual(summary.manual_games_added, 0)
        self.assertEqual(self.target.manual_games.snapshot()[MANUAL_APPID_BASE], "Something Else")
        self.assertTrue(self.target.user_overrides.get(existing.appid).hidden)
        self.assertFalse(self.target.user_overrides.get(MANUAL_APPID_BASE).hidden)
        self.assertEqual(self.target.thumbnails.get_override(existing.appid).read_bytes(), JPEG)
        self.assertIsNone(self.target.thumbnails.get_override(MANUAL_APPID_BASE))

    def test_new_added_game_gets_a_fresh_appid_when_the_archived_one_is_taken(self):
        taken = self.target.manual_games.add("Local Only")
        game = self.source.manual_games.add("Tunic")
        self.assertEqual(game.appid, taken.appid)
        self.source.thumbnails.store_override(game.appid, JPEG)

        self.target.service.import_archive(self.source.service.export())

        games = {name: appid for appid, name in self.target.manual_games.snapshot().items()}
        self.assertEqual(games["Local Only"], taken.appid)
        self.assertNotEqual(games["Tunic"], taken.appid)
        self.assertEqual(self.target.thumbnails.get_override(games["Tunic"]).read_bytes(), JPEG)
        self.assertIsNone(self.target.thumbnails.get_override(taken.appid))

    def test_import_merges_and_archive_entries_win(self):
        self.target.user_overrides.set(1, hidden=True, completed=False, completionist_hours=None)
        self.target.user_overrides.set(STEAM_APPID, hidden=True, completed=False, completionist_hours=None)
        self.source.user_overrides.set(STEAM_APPID, hidden=False, completed=True, completionist_hours=None)

        self.target.service.import_archive(self.source.service.export())

        self.assertTrue(self.target.user_overrides.get(1).hidden)
        self.assertEqual(self.target.user_overrides.get(STEAM_APPID), GameOverride(completed=True))

    def test_completionist_merge_keeps_hand_edited_fields(self):
        path = self.target.completionist.path
        path.write_text(json.dumps({"note": "mine", "games": [
            {"appid": STEAM_APPID, "name": "TF2", "completionist_hours": None},
            {"appid": 7, "name": "Other", "completionist_hours": 3}]}), encoding="utf-8")
        store = CompletionistOverrides(path)

        store.merge({STEAM_APPID: 50.0, 8: 2.0})

        raw = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(raw["note"], "mine")
        self.assertEqual(raw["games"][0], {"appid": STEAM_APPID, "name": "TF2", "completionist_hours": 50.0})
        self.assertEqual(raw["games"][1]["completionist_hours"], 3)
        self.assertEqual((store.get(STEAM_APPID), store.get(8), store.get(7)), (50.0, 2.0, 3.0))

    def test_unparseable_completionist_file_is_left_untouched_and_reported(self):
        self.target.completionist.path.write_text("{ not json", encoding="utf-8")
        self.source.completionist.merge({STEAM_APPID: 5.0})
        self.source.thumbnails.store_override(STEAM_APPID, JPEG)

        summary = self.target.service.import_archive(self.source.service.export())

        self.assertEqual(self.target.completionist.path.read_text(encoding="utf-8"), "{ not json")
        self.assertEqual(summary.thumbnails, 1)
        self.assertTrue(any("Completionist" in w for w in summary.warnings))

    def test_unsafe_or_invalid_entries_are_skipped(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("manifest.json", json.dumps({"format": "steamdial-overrides", "version": 1}))
            archive.writestr("thumbnails/../../evil.jpg", JPEG)
            archive.writestr("thumbnails/sub/12.jpg", JPEG)
            archive.writestr("thumbnails/13.jpg", PNG)  # wrong signature for its extension
            archive.writestr("thumbnails/14.gif", JPEG)
            archive.writestr("user_overrides.json", json.dumps({"games": {
                "15": {"completionist_hours": -1}, "16": {"actual_hours": "lots"}, "17": {"hidden": True}}}))

        summary = self.target.service.import_archive(buffer.getvalue())

        self.assertEqual(self.target.thumbnails.override_images(), {})
        self.assertEqual(set(self.target.user_overrides.snapshot()), {17})
        self.assertEqual(summary.thumbnails, 0)
        self.assertEqual(len(summary.warnings), 3)
        self.assertFalse((self.root / "evil.jpg").exists())

    def test_non_archives_are_rejected_without_changes(self):
        other_zip = io.BytesIO()
        with zipfile.ZipFile(other_zip, "w") as archive:
            archive.writestr("readme.txt", "hello")
        for data in (b"not a zip", other_zip.getvalue()):
            with self.subTest(data=data[:10]):
                with self.assertRaises(OverrideArchiveError):
                    self.target.service.import_archive(data)


class OverrideArchiveRouteTests(unittest.TestCase):
    def setUp(self):
        self.service = Mock()
        self.enrichment = Mock()
        self.enrichment.status.return_value = {"running": False}
        watcher = Mock()
        watcher.status.return_value = {"count": 0}
        warmup = Mock()
        warmup.is_running.return_value = False
        self.missing_log = Mock()
        self.client = create_app(
            Mock(), Mock(), self.enrichment, TimeBudgetParser(), GameRecommender(), Mock(), self.missing_log,
            Mock(), Mock(), Mock(), watcher, warmup, Mock(), self.service, allow_fetch=True,
        ).test_client()

    def test_export_downloads_a_zip_attachment(self):
        self.service.export.return_value = b"PK zip bytes"
        response = self.client.get("/api/overrides/export")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "application/zip")
        self.assertIn("attachment", response.headers["Content-Disposition"])
        self.assertIn(".zip", response.headers["Content-Disposition"])
        self.assertEqual(response.data, b"PK zip bytes")

    def test_import_reports_summary_and_refreshes_lookups_for_added_games(self):
        from override_archive import ImportSummary
        self.service.import_archive.return_value = ImportSummary(thumbnails=2, manual_games_added=1)
        response = self.client.post("/api/overrides/import",
                                    data={"archive": (io.BytesIO(b"zip"), "backup.zip")})
        self.assertEqual(response.status_code, 200)
        self.assertEqual((response.json["thumbnails"], response.json["manual_games_added"]), (2, 1))
        self.service.import_archive.assert_called_once_with(b"zip")
        self.enrichment.start.assert_called_once()

    def test_import_rejects_missing_or_invalid_archive(self):
        self.assertEqual(self.client.post("/api/overrides/import").status_code, 400)
        self.service.import_archive.side_effect = OverrideArchiveError("not an archive")
        response = self.client.post("/api/overrides/import",
                                    data={"archive": (io.BytesIO(b"x"), "backup.zip")})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json["error"], "not an archive")


if __name__ == "__main__":
    unittest.main()
