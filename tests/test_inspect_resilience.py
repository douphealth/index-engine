"""Google URL Inspection survives a burst of network errors (engine/google.py inspect_due).

On 30 Nov 2026, 64 inspection threads opened TLS connections at once and 264 of the first ~300 calls failed with
SSLError in about a minute, while the same run then made 655 calls without one failure. Each failed URL was written as
an error, counted against the day's quota and skipped for about 44 hours. Now each property starts with 3 calls in
flight and ramps up, a URL that fails on the network is tried again within the run, a burst pauses new calls, a call
that never reached Google costs no quota, and what still fails is tried again 30 minutes later between runs."""
import datetime as dt
import sqlite3
import ssl
import threading
import time
import unittest
from collections import defaultdict
from unittest.mock import patch

import requests
import urllib3

from engine import config, google, store, util

A, B = "a.example", "b.example"
PROPS = {A: "sc-domain:a.example", B: "sc-domain:b.example"}


def memory_db():
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.executescript(store.SCHEMA)
    for migration in store.MIGRATIONS:
        try:
            db.execute(migration)
        except sqlite3.OperationalError:
            pass
    return db


def ssl_error():
    """What requests raises when a TLS handshake to Google is cut: SSLError(MaxRetryError(SSLError(SSLEOFError)))."""
    inner = ssl.SSLEOFError(8, "[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol (_ssl.c:1000)")
    return requests.exceptions.SSLError(urllib3.exceptions.MaxRetryError(
        None, "/v1/urlInspection/index:inspect", reason=urllib3.exceptions.SSLError(inner)))


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += max(0.0, s)


class FakeInspector:
    """inspect() raises `error()` for the first `fail_first` calls (or always for URLs in `always_fail`), then answers.
    Records how many calls each property had in flight when each call started."""

    def __init__(self, fail_first=0, always_fail=(), error=ssl_error, delay=0.003):
        self.fail_first, self.always_fail, self.error, self.delay = fail_first, set(always_fail), error, delay
        self.lock, self.calls, self.answered = threading.Lock(), 0, 0
        self.inflight, self.started = defaultdict(int), defaultdict(list)   # prop -> [in flight at each call's start]
        self.max_total, self.total_inflight = 0, 0

    def inspect(self, prop, url):
        with self.lock:
            self.calls += 1
            n = self.calls
            self.inflight[prop] += 1
            self.total_inflight += 1
            self.max_total = max(self.max_total, self.total_inflight)
            self.started[prop].append(self.inflight[prop])
        try:
            time.sleep(self.delay)
            if n <= self.fail_first or url in self.always_fail:
                raise self.error()
            with self.lock:
                self.answered += 1
            return {"verdict": "NEUTRAL", "coverage": "Crawled - currently not indexed", "link": None}
        finally:
            with self.lock:
                self.inflight[prop] -= 1
                self.total_inflight -= 1


class Base(unittest.TestCase):
    def setUp(self):
        self.db = memory_db()
        self.clock, self.logs = FakeClock(), []
        for target, name, value in ((google, "_clock", self.clock), (google, "_sleep", self.clock.sleep),
                                    (google, "MIN_GAP_S", 0), (google, "log", self.logs.append),
                                    (util, "log", self.logs.append)):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def add_urls(self, site, n):
        urls = [f"https://{site}/p{i}/" for i in range(n)]
        self.db.executemany("INSERT INTO urls(url, site, kind, in_sitemap) VALUES(?,?,'post',1)", [(u, site) for u in urls])
        store.set_meta(self.db, site, gsc_property=PROPS[site])
        self.db.commit()
        return urls

    def quota(self, site):
        return store.quota_used(self.db, util.pacific_day(), PROPS[site])[0]

    def count(self, sql):
        return self.db.execute(sql).fetchone()[0]


class BurstOfTLSErrors(Base):
    def test_every_url_gets_a_verdict_after_the_first_40_calls_fail(self):
        urls = self.add_urls(A, 60) + self.add_urls(B, 60)
        client = FakeInspector(fail_first=40)
        got = google.inspect_due(self.db, client, PROPS)
        self.assertEqual(self.count("SELECT COUNT(*) FROM gsc WHERE verdict IS NOT NULL"), len(urls), "every URL has a verdict")
        self.assertEqual(self.count("SELECT COUNT(*) FROM gsc WHERE error IS NOT NULL"), 0, "no error rows remain")
        self.assertEqual(self.quota(A) + self.quota(B), client.answered, "a TLS handshake that failed costs no quota")
        self.assertEqual(client.answered, len(urls))
        for prop, started in client.started.items():
            self.assertLessEqual(max(started[:10]), 3, f"{prop} starts with at most 3 calls in flight")
            self.assertLessEqual(max(started), config.INSPECT_WORKERS_PER_PROPERTY)
        self.assertTrue([x for x in self.logs if "network errors within 10 s: new inspections pause" in x], "the breaker engaged")
        self.assertIn("[google] 40 network errors (SSLError 40): 40 answered on retry, 0 left for the next tick", self.logs)
        self.assertEqual(got, dict(got, attempted=120, answered=120, transient_errors=40, retried_ok=40, left=0))
        last = store.get_meta(self.db, "__engine__")["last_inspection"]
        self.assertEqual((last["attempted"], last["left"], last["retried_ok"]), (120, 0, 40))
        self.assertFalse([x for x in self.logs if "x error" in x], "no 'Nx error' lines")
        self.assertEqual(self.count("SELECT COUNT(*) FROM alerts"), 0)

    def test_a_url_that_keeps_failing_gets_the_real_cause_after_its_last_attempt(self):
        urls = self.add_urls(A, 100)
        client = FakeInspector(always_fail=urls[:30])
        got = google.inspect_due(self.db, client, {A: PROPS[A]})
        self.assertEqual((got["attempted"], got["answered"], got["left"]), (100, 70, 30))
        self.assertEqual(client.calls, 70 + 30 * google.MAX_ATTEMPTS, "each failing URL is tried 3 times in the run")
        errors = {r[0] for r in self.db.execute("SELECT error FROM gsc WHERE error IS NOT NULL")}
        self.assertEqual(errors, {"SSLError/SSLEOFError: UNEXPECTED_EOF_WHILE_READING"})
        self.assertEqual(self.quota(A), 70)
        rows = self.db.execute("SELECT kind, severity, site, url, message FROM alerts").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["kind"], rows[0]["severity"], rows[0]["site"], rows[0]["url"]), ("inspection_errors", "warn", "", None))
        self.assertEqual(rows[0]["message"], "30 of 100 Google inspections failed (SSLError); they are retried within 30 minutes.")
        self.assertEqual(google.pending_retries(self.db), 30)

    def test_two_failures_in_a_hundred_raise_no_alert(self):
        urls = self.add_urls(A, 100)
        google.inspect_due(self.db, FakeInspector(always_fail=urls[:2]), {A: PROPS[A]})
        self.assertEqual(self.count("SELECT COUNT(*) FROM alerts"), 0)
        self.assertEqual(store.get_meta(self.db, "__engine__")["last_inspection"]["left"], 2)

    def test_quota_is_counted_only_when_the_request_reached_google(self):
        def read_timeout():
            return requests.exceptions.ReadTimeout(urllib3.exceptions.ReadTimeoutError(None, "/x", "Read timed out."))

        def connect_timeout():
            return requests.exceptions.ConnectTimeout(urllib3.exceptions.ConnectTimeoutError(None, "Connection timed out"))

        for error, expected in ((read_timeout, 3), (connect_timeout, 0)):
            with self.subTest(error=error.__name__):
                self.db.execute("DELETE FROM quota")
                self.db.execute("DELETE FROM gsc")
                self.db.execute("DELETE FROM urls")
                self.add_urls(A, 1)
                google.inspect_due(self.db, FakeInspector(always_fail=[f"https://{A}/p0/"], error=error), {A: PROPS[A]})
                self.assertEqual(self.quota(A), expected)

    def test_a_server_error_answer_is_retried_and_counted(self):
        urls = self.add_urls(A, 1)
        answers = iter([{"error": "HTTP 503: unavailable", "http": 503}, {"verdict": "PASS", "coverage": "Submitted and indexed"}])

        class Client:
            def inspect(self, prop, url):
                return next(answers)

        got = google.inspect_due(self.db, Client(), {A: PROPS[A]})
        self.assertEqual((got["answered"], got["retried_ok"], self.quota(A)), (1, 1, 2))
        self.assertIsNone(self.db.execute("SELECT error FROM gsc WHERE url=?", (urls[0],)).fetchone()[0])


class PaceAndBreaker(unittest.TestCase):
    def test_pace_starts_low_ramps_on_answers_and_halves_on_errors(self):
        p = google.Pace(3, 12)
        for _ in range(9):
            p.ok()
        self.assertEqual(p.limit, 3)
        p.ok()
        self.assertEqual(p.limit, 4)
        p.fail()
        self.assertEqual(p.limit, 2)
        p.fail()
        p.fail()
        self.assertEqual(p.limit, 1)
        for _ in range(500):
            p.ok()
        self.assertEqual(p.limit, 12)

    def test_breaker_pauses_and_doubles_up_to_two_minutes(self):
        with patch.object(google, "log"):
            b = google.Breaker()
            for i in range(7):
                b.hit(100 + i)
            self.assertEqual(b.until, 0.0)
            b.hit(107)
            self.assertEqual(b.until, 127)
            pauses = []
            t = 127
            for _ in range(5):
                for _ in range(8):
                    b.hit(t)
                pauses.append(b.until - t)
                t = b.until
            self.assertEqual(pauses, [40, 80, 120, 120, 120])

    def test_errors_spread_out_never_trip_it(self):
        b = google.Breaker()
        for i in range(30):
            b.hit(100 + i * 2)                     # one every 2 s: at most 6 within 10 s
        self.assertEqual(b.times, 0)


class ErrorText(unittest.TestCase):
    def test_the_innermost_cause_is_kept(self):
        text = util.err_text(ssl_error())
        self.assertIn("SSLEOFError", text)
        self.assertEqual(text, "SSLError/SSLEOFError: UNEXPECTED_EOF_WHILE_READING")
        self.assertTrue(util.connect_phase(ssl_error()) and util.is_transient(ssl_error()))

    def test_long_messages_are_cut_and_keys_hidden(self):
        text = util.err_text(RuntimeError("GetUserSites?apikey=0123456789abcdef " + "x" * 500))
        self.assertLessEqual(len(text), 200)
        self.assertNotIn("0123456789abcdef", text)
        self.assertTrue(text.startswith("RuntimeError: GetUserSites?apikey=***"))


class RetryBetweenRuns(Base):
    def setUp(self):
        super().setUp()
        self.urls = self.add_urls(A, 60)

    def fail(self, urls, error, minutes_ago):
        at = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=minutes_ago)).isoformat()
        self.db.executemany("INSERT OR REPLACE INTO gsc(url, property, error, last_attempt_at) VALUES(?,?,?,?)",
                            [(u, PROPS[A], error, at) for u in urls])
        self.db.commit()

    def test_a_transient_error_is_due_after_30_minutes_a_refusal_after_a_day(self):
        url = self.urls[0]
        cases = (("SSLError: HTTPSConnectionPool(host='searchconsole.googleapis.com', port=443): Max retries exceeded", 40, True),
                 ("SSLError/SSLEOFError: UNEXPECTED_EOF_WHILE_READING", 20, False),
                 ("HTTP 503: unavailable", 40, True),
                 ("HTTP 400: URL is not part of the property", 40, False),
                 ("HTTP 400: URL is not part of the property", 25 * 60, True))
        for error, minutes, due in cases:
            with self.subTest(error=error, minutes=minutes):
                self.fail([url], error, minutes)
                self.assertEqual(url in google.inspection_candidates(self.db, A), due)
                picked = []
                with patch.object(google, "inspect_due", side_effect=lambda *a, **k: picked.extend(k["only_urls"]) or
                                  {"attempted": len(k["only_urls"]), "answered": 0}):
                    google.retry_transient(self.db, FakeInspector(), [A])
                self.assertEqual(url in picked, due and not error.startswith("HTTP 400"))

    def test_a_url_google_keeps_failing_waits_longer_each_time(self):
        """net-3: 10 URLs that always get HTTP 500 cost 3 quota units each every 30 minutes, about 1,440 a day; with the
        wait growing (30 min, 2 h, 8 h, then a day) a day of idle ticks costs a small share of that."""
        class Always500:
            calls = 0

            def inspect(self, prop, url):
                Always500.calls += 1
                return {"error": 'HTTP 500: {"error": {"code": 500, "message": "Internal error encountered."}}', "http": 500}
        urls = self.urls[:10]
        self.db.execute("DELETE FROM urls WHERE url NOT IN (%s)" % ",".join("?" * len(urls)), urls)
        client = Always500()
        google.inspect_due(self.db, client, {A: PROPS[A]}, only_urls=urls)      # the daily run's try
        self.assertEqual({r[0] for r in self.db.execute("SELECT error_count FROM gsc")}, {1})
        picked_ticks = 0
        for _ in range(47):                                                    # the rest of the day: a tick each 30 min
            self.db.execute("UPDATE gsc SET last_attempt_at=datetime(last_attempt_at, '-30 minutes')")
            self.db.commit()
            picked_ticks += bool(google.retry_transient(self.db, client, [A])["attempted"])
        used = self.quota(A)
        self.assertLessEqual(picked_ticks, 4, "30 min, 2 h, 8 h, then nothing more that day")
        self.assertLess(used, 200, f"{used} quota units spent on URLs that never answer")
        self.assertEqual(google.pending_retries(self.db), 10, "they stay pending, for the next day")
        # A URL that answers again starts from the short wait.
        ok = FakeInspector()
        self.db.execute("UPDATE gsc SET last_attempt_at=datetime(last_attempt_at, '-2 days')")
        google.inspect_due(self.db, ok, {A: PROPS[A]}, only_urls=urls[:1])
        self.assertEqual(self.db.execute("SELECT error_count FROM gsc WHERE url=?", (urls[0],)).fetchone()[0], 0)

    def test_error_classification(self):
        for text in ("SSLError: x", "ConnectionError/RemoteDisconnected: x", "ConnectTimeout/x", "ReadTimeout/x", "Timeout",
                     "ChunkedEncodingError: x", "RemoteDisconnected", "ProtocolError: x", "HTTP 429: x", "HTTP 502: x"):
            self.assertTrue(google.error_is_transient(text), text)
        for text in ("HTTP 400: x", "HTTP 404: x", "HTTP 403: x", "RuntimeError: x", "", None):
            self.assertFalse(google.error_is_transient(text), text)

    def test_at_most_40_urls_4_in_flight_never_inspected_first(self):
        self.fail(self.urls, "SSLError: x", 45)
        self.db.execute("UPDATE gsc SET inspected_at='2026-11-01T00:00:00+00:00' WHERE url=?", (self.urls[0],))
        self.db.commit()
        client = FakeInspector(delay=0.01)
        with patch.object(google, "inspect_due", wraps=google.inspect_due) as spy:
            got = google.retry_transient(self.db, client, [A, B])
        self.assertEqual(spy.call_args.kwargs["max_workers"], 4)
        self.assertEqual(len(spy.call_args.kwargs["only_urls"]), 40)
        self.assertNotIn(self.urls[0], spy.call_args.kwargs["only_urls"], "never-inspected pages go first")
        self.assertEqual(got, {"attempted": 40, "answered": 40, "still_failing": 0})
        self.assertEqual(client.calls, 40)
        self.assertLessEqual(client.max_total, 4)
        self.assertEqual(google.pending_retries(self.db), 20)

    def test_it_stops_at_the_quota(self):
        self.fail(self.urls, "ConnectionError/RemoteDisconnected: x", 45)
        store.quota_add(self.db, util.pacific_day(), PROPS[A], config.INSPECT_DAILY_LIMIT - config.INSPECT_SAFETY_MARGIN - 5)
        client = FakeInspector()
        got = google.retry_transient(self.db, client, [A])
        self.assertEqual((client.calls, got["attempted"]), (5, 5))
        store.quota_add(self.db, util.pacific_day(), PROPS[A], 0, exhausted=True)
        self.assertEqual(google.retry_transient(self.db, client, [A])["attempted"], 0)
        self.assertEqual(client.calls, 5)

    def test_sites_without_a_stored_property_are_left_alone(self):
        self.fail(self.urls, "SSLError: x", 45)
        store.set_meta(self.db, A, gsc_property=None)
        self.assertEqual(google.retry_transient(self.db, FakeInspector(), [A]),
                         {"attempted": 0, "answered": 0, "still_failing": 0})

    def test_pending_retries_counts_only_transient_rows(self):
        self.fail(self.urls[:7], "SSLError: x", 5)
        self.fail(self.urls[7:10], "HTTP 404: not found", 5)
        self.fail(self.urls[10:12], "HTTP 500: oops", 5)
        self.assertEqual(google.pending_retries(self.db), 9)


if __name__ == "__main__":
    unittest.main()
