import tempfile
import time
import unittest
from pathlib import Path

from cache_manager import GameCache
from enrichment import OFFLINE_GAVE_UP_MESSAGE, SKIPPED_OFFLINE_REASON, PlaytimeEnrichmentService
from library_service import LibraryService
from lookup_failure_log import LookupFailureLog
from models import PlaytimeEstimate, SteamGame
from playtime_providers import LookupUnavailable
from scan_failures import ScanFailureLog


def game(appid: int) -> SteamGame:
    return SteamGame(appid=appid, name=f"Game {appid}", installed=True)


class ScriptedProvider:
    """Plays back per-call outcomes: an Exception instance is raised, anything else is returned."""

    name = "scripted"

    def __init__(self, outcomes):
        self._outcomes = list(outcomes)
        self.calls = []

    def lookup(self, appid, title):
        self.calls.append(appid)
        outcome = self._outcomes.pop(0) if self._outcomes else PlaytimeEstimate(main_hours=1.0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class FakeScanner:
    def __init__(self, games):
        self._games = games

    def scan(self):
        return list(self._games)


class EnrichmentRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.cache = GameCache(root / "cache.json")
        self.failures = ScanFailureLog(root / "scan_failures.json")
        self.failures_path = root / "scan_failures.json"
        self.diagnostics = LookupFailureLog(root / "lookup_failures.jsonl")
        self.sleeps = []

    def service(self, provider, **kwargs):
        return PlaytimeEnrichmentService(
            self.cache, provider, delay_s=0, failures=self.failures, diagnostics=self.diagnostics,
            cooldown_s=10, max_cooldown_s=25, sleep=self.sleeps.append, **kwargs)

    def run_to_end(self, service, games, force=False):
        self.assertTrue(service.start(games, force=force))
        deadline = time.monotonic() + 5
        while service.status()["running"] and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertFalse(service.status()["running"], "enrichment did not finish in time")
        return service.status()

    def test_a_crashing_entry_is_tagged_and_skipped_without_stopping_the_run(self):
        provider = ScriptedProvider([None, ValueError("bad data"), PlaytimeEstimate(main_hours=2.0)])
        with self.assertLogs("enrichment", level="ERROR"):
            status = self.run_to_end(self.service(provider), [game(1), game(2), game(3)])
        self.assertEqual(provider.calls, [1, 2, 3])
        self.assertEqual(status["failed"], 1)
        self.assertEqual(status["message"], "complete; 1 failed")
        self.assertIsNotNone(self.cache.get(3))
        self.assertIsNone(self.cache.get(2))
        self.assertIn("bad data", self.failures.get(2).reason)
        self.assertEqual(set(self.failures.snapshot()), {2})
        self.assertEqual(self.diagnostics.summary()["by_provider_kind"], {"scripted:crash": 1})

    def test_an_outage_pauses_then_resumes_once_sources_come_back(self):
        down = LookupUnavailable("offline")
        provider = ScriptedProvider([down, down])
        with self.assertLogs("enrichment", level="WARNING"):
            status = self.run_to_end(self.service(provider, max_consecutive_failures=2),
                                     [game(i) for i in range(1, 6)])
        self.assertEqual(provider.calls, [1, 2, 3, 4, 5])
        self.assertIn(10, self.sleeps)
        self.assertFalse(status["offline"])
        self.assertEqual(status["message"], "complete; 2 failed")
        self.assertEqual(set(self.failures.snapshot()), {1, 2})

    def test_a_persistent_outage_gives_up_and_tags_the_unattempted_games(self):
        down = LookupUnavailable("offline")
        provider = ScriptedProvider([down] * 10)
        with self.assertLogs("enrichment", level="WARNING"):
            status = self.run_to_end(
                self.service(provider, max_consecutive_failures=2, max_recoveries=2),
                [game(i) for i in range(1, 9)])
        # Two cooldowns (10s, then doubled to 20s), then one more failed streak ends the run.
        self.assertEqual([s for s in self.sleeps if s], [10, 20])
        self.assertEqual(provider.calls, [1, 2, 3, 4, 5, 6])
        self.assertTrue(status["offline"])
        self.assertTrue(status["message"].startswith(OFFLINE_GAVE_UP_MESSAGE))
        self.assertIn("offline", status["message"])
        self.assertEqual(status["failed"], 8)
        self.assertEqual(self.failures.get(8).reason, SKIPPED_OFFLINE_REASON)
        # The tags survive a restart.
        self.assertEqual(set(ScanFailureLog(self.failures_path).snapshot()), set(range(1, 9)))

    def test_failed_games_are_retried_last_on_the_next_scan_and_untagged_on_success(self):
        self.cache.put(1, "Game 1", PlaytimeEstimate(main_hours=3.0))
        self.failures.record(1, "Game 1", "offline")
        provider = ScriptedProvider([])
        self.run_to_end(self.service(provider), [game(1), game(2)])
        self.assertEqual(provider.calls, [2, 1])
        self.assertEqual(self.failures.snapshot(), {})

    def test_a_stale_fallback_estimate_is_rechecked_but_a_primary_source_one_is_not(self):
        self.cache.put(1, "Game 1", PlaytimeEstimate(main_hours=1.5, source="steamspy"))
        self.cache.put(2, "Game 2", PlaytimeEstimate(main_hours=3.0, source="howlongtobeat"))
        upgraded = PlaytimeEstimate(main_hours=1.6, completionist_hours=4.1, source="howlongtobeat")
        provider = ScriptedProvider([upgraded])
        time.sleep(0.01)
        self.run_to_end(self.service(provider, retry_missing_after_s=0), [game(1), game(2)])
        self.assertEqual(provider.calls, [1])
        self.assertEqual(self.cache.get(1).estimate.completionist_hours, 4.1)

    def test_a_rate_limited_game_is_retried_after_a_wait_and_the_run_slows_down(self):
        throttled = LookupUnavailable("HLTB request failed (HTTP 429, 403)", provider="scripted", http_status=429)
        provider = ScriptedProvider([throttled, PlaytimeEstimate(main_hours=2.0)])
        with self.assertLogs("enrichment", level="WARNING"):
            status = self.run_to_end(self.service(provider, throttle_wait_s=15), [game(1), game(2)])
        self.assertEqual(provider.calls, [1, 1, 2])
        self.assertEqual(status["failed"], 0)
        self.assertEqual(self.failures.snapshot(), {})
        # Waited before the retry, then paced at 1s (up from delay_s=0) for the rest of the run.
        self.assertEqual(self.sleeps, [15, 1.0, 1.0])
        self.assertEqual(self.diagnostics.summary()["by_provider_kind"], {"scripted:throttled": 1})

    def test_a_game_still_rate_limited_after_its_retries_is_tagged(self):
        throttled = LookupUnavailable("HLTB request failed (HTTP 429)", provider="scripted", http_status=429)
        provider = ScriptedProvider([throttled] * 3)
        with self.assertLogs("enrichment", level="WARNING"):
            status = self.run_to_end(self.service(provider, throttle_retries=2), [game(1)])
        self.assertEqual(provider.calls, [1, 1, 1])
        self.assertEqual(status["failed"], 1)
        self.assertIn("429", self.failures.get(1).reason)


class LibraryScanFailureTagTests(unittest.TestCase):
    def test_game_dicts_flag_failed_lookups(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            failures = ScanFailureLog(root / "scan_failures.json")
            failures.record(2, "Game 2", "Sources unreachable: steamspy")
            library = LibraryService(FakeScanner([game(1), game(2)]), GameCache(root / "cache.json"),
                                     scan_failures=failures)
            library.rescan()
            by_id = {g["appid"]: g for g in library.game_dicts()}
        self.assertFalse(by_id[1]["scan_failed"])
        self.assertEqual(by_id[1]["playtime_status"], "pending")
        self.assertTrue(by_id[2]["scan_failed"])
        self.assertEqual(by_id[2]["playtime_status"], "failed")
        self.assertEqual(by_id[2]["scan_error"], "Sources unreachable: steamspy")


if __name__ == "__main__":
    unittest.main()
