"""A used-up Bing lookup allowance pauses the crawl checks until Bing's day ends, instead of asking on every tick.

On 30 Nov 2026 every idle tick from 20:51 UTC on (22:51, 23:01, 23:11, 23:21 on the PC) logged "GetUrlInfo throttled
after 0 checks (... ThrottleUser)": the account's daily lookups were used up (they had stopped at about 450-470 a day
on 28-30 Nov) and the engine asked again every ten minutes. Since then a ThrottleUser on the first lookup of a check is
remembered (meta __engine__ bing_url_info_paused) until the next 00:00 UTC, which is where the engine already takes
Bing's daily allowance to start again (submit._bing_sent_today)."""
import datetime as dt
import sqlite3
import unittest
from unittest.mock import patch

from engine import bing, store

SITE = "example.test"
THROTTLE_USER = 'GetUrlInfo HTTP 400: {"ErrorCode":4,"Message":"ERROR!!! ThrottleUser"}'


def memory_db():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(store.SCHEMA)
    for migration in store.MIGRATIONS:
        try:
            db.execute(migration)
        except sqlite3.OperationalError:
            pass
    return db


def submitted(db, n, days_ago=3):
    """n URLs sent to Bing `days_ago` days ago and never checked: due a crawl check."""
    at = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days_ago)).isoformat(timespec="seconds")
    for i in range(n):
        url = f"https://{SITE}/p{i}/"
        db.execute("INSERT INTO urls(url, site, kind, in_sitemap) VALUES(?,?,'post',1)", (url, SITE))
        db.execute("INSERT INTO submissions(url, channel, submitted_at, http_status) VALUES(?,?,?,200)", (url, "bing", at))
    db.commit()


class Client:
    """GetUrlInfo stand-in: answers `ok` lookups, then raises `error` on every later one."""

    def __init__(self, ok=0, error=THROTTLE_USER):
        self.ok, self.error, self.calls = ok, error, 0

    def url_info(self, site_url, url):
        self.calls += 1
        if self.calls > self.ok:
            raise RuntimeError(self.error)
        return {"LastCrawledDate": "/Date(1764000000000)/", "DiscoveryDate": "/Date(1763000000000)/", "HttpStatus": 200}


class DailyPause(unittest.TestCase):
    def setUp(self):
        self.db = memory_db()
        self.addCleanup(self.db.close)
        submitted(self.db, 5)
        for p in (patch.object(bing, "PAUSE_S", 0), patch.object(bing, "log", lambda *a, **k: None)):
            p.start()
            self.addCleanup(p.stop)

    def check(self, client):
        return bing.check_url_info(self.db, client, {SITE: f"https://{SITE}/"})

    def test_a_throttle_user_on_the_first_lookup_pauses_the_checks_until_midnight_utc(self):
        client = Client()
        self.assertEqual(self.check(client), 0)
        paused = bing.url_info_paused(self.db)
        until = dt.datetime.fromisoformat(paused["until"])
        now = dt.datetime.now(dt.timezone.utc)
        self.assertEqual((until.hour, until.minute, until.utcoffset()), (0, 0, dt.timedelta(0)))
        self.assertTrue(dt.timedelta(0) < until - now <= dt.timedelta(days=1))
        self.assertEqual(paused["why"], "ThrottleUser")
        for _ in range(3):                                   # the next ticks and the daily run ask nothing
            self.assertEqual(self.check(client), 0)
        self.assertEqual(client.calls, 1)
        self.assertIn("(00:00 UTC)", bing.pause_note(paused))

    def test_the_checks_resume_once_bings_day_has_ended(self):
        past = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)).isoformat(timespec="seconds")
        store.set_meta(self.db, "__engine__", **{bing.PAUSED_KEY: {"at": past, "until": past, "why": "ThrottleUser"}})
        self.assertIsNone(bing.url_info_paused(self.db))
        client = Client(ok=5)
        self.assertEqual(self.check(client), 5)
        self.assertEqual(client.calls, 5)

    def test_a_throttle_after_some_answers_ends_only_this_check(self):
        client = Client(ok=2)
        self.assertEqual(self.check(client), 2)
        self.assertIsNone(bing.url_info_paused(self.db), "a burst limit, not the day's allowance: the next tick asks again")
        self.assertEqual(self.check(Client(ok=3)), 3)

    def test_other_throttles_and_errors_do_not_pause(self):
        self.check(Client(error='GetUrlInfo HTTP 400: {"ErrorCode":4,"Message":"ERROR!!! ThrottleHost"}'))
        self.assertIsNone(bing.url_info_paused(self.db))
        self.check(Client(error="GetUrlInfo HTTP 500: oops"))
        self.assertIsNone(bing.url_info_paused(self.db))

    def test_next_bing_day_is_the_next_midnight_utc(self):
        late = dt.datetime(2026, 11, 30, 23, 59, 30, tzinfo=dt.timezone.utc)
        self.assertEqual(bing.next_bing_day(late), dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc))
        self.assertEqual(bing.next_bing_day(dt.datetime(2026, 12, 1, 0, 0, tzinfo=dt.timezone.utc)),
                         dt.datetime(2026, 12, 2, tzinfo=dt.timezone.utc))


if __name__ == "__main__":
    unittest.main()
