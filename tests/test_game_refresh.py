import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from cache_manager import GameCache
from enrichment import PlaytimeEnrichmentService
from library_service import LibraryService
from models import PlaytimeEstimate, SteamGame
from recommender import GameRecommender, TimeBudgetParser
from scan_failures import ScanFailureLog
from steamdial import create_app


class GameRefreshApiTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.cache = GameCache(root / "cache.json")
        self.cache.put(1, "Game 1", PlaytimeEstimate(main_hours=5.0, completionist_hours=9.0))
        self.cache.put(2, "Game 2", PlaytimeEstimate(main_hours=2.0, completionist_hours=3.0))
        self.failures = ScanFailureLog(root / "failures.json")
        self.scanner = Mock()
        self.scanner.scan.return_value = [SteamGame(1, "Game 1", installed=False),
                                          SteamGame(2, "Game 2", installed=True)]
        self.manual_store = Mock()
        self.manual_store.games.return_value = [SteamGame(9, "My Game", installed=True, manual=True)]
        self.library = LibraryService(self.scanner, self.cache, manual_games=self.manual_store,
                                      scan_failures=self.failures)
        self.library.rescan()
        self.provider = Mock()
        self.provider.lookup.return_value = PlaytimeEstimate(main_hours=6.0, completionist_hours=20.0)
        self.enrichment = PlaytimeEnrichmentService(self.cache, self.provider, failures=self.failures)
        self.thumbnails = Mock()
        self.thumbnails.local_only.return_value = None
        self.missing_log = Mock()
        self.client = self.make_client(allow_fetch=True)

    def make_client(self, allow_fetch):
        warmup = Mock()
        warmup.is_running.return_value = False
        watcher = Mock()
        watcher.status.return_value = {"count": 0}
        return create_app(
            self.library, self.scanner, self.enrichment, TimeBudgetParser(), GameRecommender(),
            self.thumbnails, self.missing_log, Mock(), Mock(), Mock(), watcher, warmup, Mock(),
            allow_fetch=allow_fetch,
        ).test_client()

    def refresh(self, appid):
        return self.client.post(f"/api/game/{appid}/refresh")

    def test_refreshes_steam_entry_playtime_and_artwork_of_only_that_game(self):
        self.scanner.scan.return_value = [SteamGame(1, "Game 1", installed=True),
                                          SteamGame(2, "Game 2", installed=False)]
        response = self.refresh(1)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["playtime_refreshed"])
        self.assertTrue(response.json["thumbnail_refreshed"])
        self.assertTrue(response.json["game"]["installed"])
        self.assertEqual(response.json["game"]["completionist_hours"], 20.0)
        self.provider.lookup.assert_called_once_with(1, "Game 1")
        self.thumbnails.refresh.assert_called_once_with(1)
        self.assertTrue(self.library.find(1).installed)
        self.assertTrue(self.library.find(2).installed)  # other games untouched
        self.assertEqual(self.cache.get(2).estimate.completionist_hours, 3.0)
        self.missing_log.refresh_async.assert_called_once()

    def test_failed_lookup_is_reported_and_tagged_but_keeps_the_old_estimate(self):
        self.provider.lookup.side_effect = RuntimeError("boom")
        with self.assertLogs("enrichment", level="ERROR"):
            response = self.refresh(1)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json["playtime_refreshed"])
        self.assertIn("boom", response.json["playtime_error"])
        self.assertTrue(response.json["game"]["scan_failed"])
        self.assertEqual(response.json["game"]["completionist_hours"], 9.0)

    def test_manual_game_skips_steam_scan_and_artwork_download(self):
        response = self.refresh(9)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["playtime_refreshed"])
        self.assertFalse(response.json["thumbnail_refreshed"])
        self.thumbnails.refresh.assert_not_called()
        self.scanner.scan.reset_mock()
        self.refresh(9)
        self.scanner.scan.assert_not_called()

    def test_offline_mode_only_rereads_local_steam_data(self):
        self.client = self.make_client(allow_fetch=False)
        self.scanner.scan.return_value = [SteamGame(1, "Game 1", installed=True)]
        response = self.refresh(1)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json["online"])
        self.assertTrue(response.json["game"]["installed"])
        self.provider.lookup.assert_not_called()
        self.thumbnails.refresh.assert_not_called()

    def test_unknown_game_is_404(self):
        self.assertEqual(self.refresh(12345).status_code, 404)
        self.provider.lookup.assert_not_called()


if __name__ == "__main__":
    unittest.main()
