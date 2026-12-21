import tempfile
import unittest
from pathlib import Path

import requests

from lookup_failure_log import LookupFailureLog
from playtime_providers import (ChainedPlaytimeProvider, HowLongToBeatProvider, LookupUnavailable,
                                SteamSpyProvider, _hltb_library_logger)


class FakeResponse:
    def __init__(self, status_code, headers=None, payload=None):
        self.status_code = status_code
        self.headers = headers or {}
        self._payload = payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} error", response=self)

    def json(self):
        if self._payload is None:
            # What requests really raises; it subclasses both ValueError and OSError.
            raise requests.exceptions.JSONDecodeError("Expecting value", "", 0)
        return self._payload


class FakeSession:
    def __init__(self, response=None, error=None):
        self._response = response
        self._error = error

    def get(self, *args, **kwargs):
        if self._error is not None:
            raise self._error
        return self._response


class BrokenProvider:
    name = "broken"

    def lookup(self, appid, title):
        raise LookupUnavailable("broken error: ValueError: nope", provider=self.name, cause=ValueError("nope"))


class FailureClassificationTests(unittest.TestCase):
    def detail(self, session):
        with self.assertRaises(LookupUnavailable) as ctx:
            SteamSpyProvider(session=session).lookup(1, "x")
        return ctx.exception.details[0]

    def test_http_429_is_reported_as_throttling_with_retry_after(self):
        detail = self.detail(FakeSession(FakeResponse(429, {"Retry-After": "60"})))
        self.assertEqual((detail["kind"], detail["http_status"], detail["retry_after"]), ("throttled", 429, "60"))

    def test_non_json_answer_is_a_bad_response(self):
        self.assertEqual(self.detail(FakeSession(FakeResponse(200)))["kind"], "bad_response")

    def test_timeouts_and_connection_errors_are_told_apart(self):
        self.assertEqual(self.detail(FakeSession(error=requests.Timeout()))["kind"], "timeout")
        self.assertEqual(self.detail(FakeSession(error=requests.ConnectionError()))["kind"], "connection")

    def test_chain_keeps_every_sources_details(self):
        throttled = SteamSpyProvider(session=FakeSession(FakeResponse(429)))
        with self.assertRaises(LookupUnavailable) as ctx:
            ChainedPlaytimeProvider([BrokenProvider(), throttled]).lookup(1, "x")
        kinds = [(d["provider"], d["kind"]) for d in ctx.exception.details]
        self.assertEqual(kinds, [("broken", "bad_response"), ("steamspy", "throttled")])
        self.assertIn("broken error", str(ctx.exception))

    def test_hltb_throttling_hidden_behind_a_none_result_is_reported_as_429(self):
        class ThrottledClient:
            def search(self, title):
                library_log = _hltb_library_logger()
                library_log.debug("send_website_get_auth_token bad request 429")
                library_log.debug("send_web_request bad request 403")
                return None

        provider = HowLongToBeatProvider(client=ThrottledClient())
        with self.assertRaises(LookupUnavailable) as ctx:
            provider.lookup(1, "Portal 2")
        self.assertTrue(ctx.exception.throttled)
        self.assertEqual(ctx.exception.details[0]["http_status"], 429)
        self.assertIn("HTTP 429, 403", str(ctx.exception))


class LookupFailureLogTests(unittest.TestCase):
    def test_entries_are_appended_summarised_and_rotated(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "failures.jsonl"
            failure_log = LookupFailureLog(path, max_bytes=10_000)
            details = [{"provider": "steamspy", "kind": "throttled", "http_status": 429}]
            failure_log.write(1, "A", "SteamSpy error", details)
            failure_log.write(2, "B", "SteamSpy error", details)
            summary = failure_log.summary()
            self.assertEqual(summary["entries"], 2)
            self.assertEqual(summary["by_provider_kind"], {"steamspy:throttled": 2})
            self.assertEqual(summary["by_http_status"], {"429": 2})

            LookupFailureLog(path, max_bytes=1).write(3, "C", "later")
            self.assertTrue((Path(tmp) / "failures.1.jsonl").is_file())
            self.assertEqual(LookupFailureLog(path).summary()["entries"], 1)


if __name__ == "__main__":
    unittest.main()
