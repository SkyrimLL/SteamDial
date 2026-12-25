import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from cache_manager import GameCache
from library_service import LibraryService
from models import PlaytimeEstimate, SteamGame
from recommender import GameRecommender, TimeBudgetParser
from steamdial import create_app


def game(appid: int) -> SteamGame:
    return SteamGame(appid=appid, name=f"Game {appid}", installed=True)


class RescanScopeApiTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cache = GameCache(Path(tmp.name) / "cache.json")
        cache.put(1, "Game 1", PlaytimeEstimate(main_hours=5.0, completionist_hours=9.0))
        cache.put(2, "Game 2", PlaytimeEstimate(main_hours=1.5, source="steamspy"))
        scanner = Mock()
        scanner.scan.return_value = [game(1), game(2), game(3)]
        self.library = LibraryService(scanner, cache)
        self.enrichment = Mock()
        self.enrichment.status.return_value = {"running": False}
        self.thumbnails = Mock()
        self.warmup = Mock()
        self.warmup.is_running.return_value = False
        watcher = Mock()
        watcher.status.return_value = {"count": 0}
        self.client = create_app(
            self.library, scanner, self.enrichment, TimeBudgetParser(), GameRecommender(),
            self.thumbnails, Mock(), Mock(), Mock(), Mock(), watcher, self.warmup,
            Mock(), allow_fetch=True,
        ).test_client()

    def looked_up(self):
        games, = self.enrichment.start.call_args.args
        self.assertTrue(self.enrichment.start.call_args.kwargs["force"])
        return sorted(g.appid for g in games)

    def test_missing_scope_only_looks_up_games_without_a_time_for_the_basis_and_keeps_thumbnails(self):
        response = self.client.post("/api/rescan", json={"scope": "missing", "metric": "completionist_hours"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.looked_up(), [2, 3])
        self.thumbnails.invalidate_cache.assert_not_called()
        self.thumbnails.retry_missing.assert_called_once()
        self.assertEqual(sorted(self.warmup.start.call_args.args[0]), [1, 2, 3])

        self.client.post("/api/rescan", json={"scope": "missing", "metric": "main_hours"})
        self.assertEqual(self.looked_up(), [3])

    def test_all_scope_is_the_default_and_refreshes_everything(self):
        self.client.post("/api/rescan")
        self.assertEqual(self.looked_up(), [1, 2, 3])
        self.thumbnails.invalidate_cache.assert_called_once()

    def test_unknown_scope_or_metric_is_rejected_without_rescanning(self):
        self.assertEqual(self.client.post("/api/rescan", json={"scope": "some"}).status_code, 400)
        self.assertEqual(self.client.post("/api/rescan", json={"scope": "missing", "metric": "x"}).status_code, 400)
        self.enrichment.start.assert_not_called()


if __name__ == "__main__":
    unittest.main()
