"""Read calls to Google, Bing and WordPress survive a dropped connection or a 5xx (util.retrying).

Before: one 503 from GetCrawlStats or GetFeeds skipped that site's Bing data for the run (27 and 26 Nov 2026), a
GetUserSites connection failure dropped Bing for a fresh tick (25 Nov), and RemoteDisconnected cost the link autopilot
two sites' post content (28 Nov). Writes are repeated only when they never reached the server, so nothing is sent twice."""
import http.client
import unittest
from unittest.mock import patch

import requests
import urllib3

from engine import bing, google, util, wp


class Resp:
    def __init__(self, status=200, body=None, text=""):
        self.status_code, self._body, self.text, self.headers = status, body, text, {}

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


class Session:
    """Answers each call with the next item of `script`: a Resp, or an exception to raise."""

    def __init__(self, *script):
        self.script, self.calls = list(script), []

    def _next(self, method, url, kw):
        self.calls.append((method, url, kw))
        item = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(item, BaseException):
            raise item
        return item

    def get(self, url, **kw):
        return self._next("GET", url, kw)

    def post(self, url, **kw):
        return self._next("POST", url, kw)

    def put(self, url, **kw):
        return self._next("PUT", url, kw)

    def request(self, method, url, **kw):
        return self._next(method, url, kw)


def connection_error():
    return requests.exceptions.ConnectionError(urllib3.exceptions.ProtocolError(
        "Connection aborted.", http.client.RemoteDisconnected("Remote end closed connection without response")))


def connect_timeout():
    return requests.exceptions.ConnectTimeout(urllib3.exceptions.ConnectTimeoutError(None, "connect timed out"))


def read_timeout():
    return requests.exceptions.ReadTimeout(urllib3.exceptions.ReadTimeoutError(None, "/x", "Read timed out."))


class Base(unittest.TestCase):
    def setUp(self):
        self.sleeps, self.logs = [], []
        for target, name, value in ((util.time, "sleep", self.sleeps.append), (util, "log", self.logs.append)):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)


class Retrying(Base):
    def test_a_server_error_then_an_answer_returns_the_answer(self):
        s = Session(Resp(503), Resp(200, {"ok": 1}))
        self.assertEqual(util.retrying(lambda: s.get("u")).json(), {"ok": 1})
        self.assertEqual(len(s.calls), 2)
        self.assertEqual(len(self.sleeps), 1)
        self.assertTrue(0 <= self.sleeps[0] <= 2.0, "full jitter: a random pause of up to base * 2**attempt")

    def test_three_connection_errors_raise_the_last_and_say_so_once(self):
        s = Session(connection_error())
        with self.assertRaises(requests.exceptions.ConnectionError):
            util.retrying(lambda: s.get("u"), what="[x] read")
        self.assertEqual(len(s.calls), 3)
        self.assertEqual(len(self.sleeps), 2)
        self.assertTrue(all(0 <= x <= 4.0 for x in self.sleeps))
        self.assertEqual(self.logs, ["[x] read: no answer after 3 attempts "
                                     "(ConnectionError/RemoteDisconnected: Remote end closed connection without response)"])

    def test_the_last_server_error_response_is_returned(self):
        s = Session(Resp(502))
        self.assertEqual(util.retrying(lambda: s.get("u")).status_code, 502)
        self.assertEqual(len(s.calls), 3)

    def test_a_client_error_or_other_exception_is_not_retried(self):
        s = Session(Resp(404))
        self.assertEqual(util.retrying(lambda: s.get("u")).status_code, 404)
        s = Session(ValueError("bad json"))
        with self.assertRaises(ValueError):
            util.retrying(lambda: s.get("u"))
        self.assertEqual(len(s.calls), 1)

    def test_pauses_are_capped(self):
        s = Session(connection_error())
        with patch.object(util.random, "uniform", lambda a, b: b), self.assertRaises(requests.exceptions.ConnectionError):
            util.retrying(lambda: s.get("u"), attempts=6, base=2.0, cap=20.0)
        self.assertEqual(self.sleeps, [2.0, 4.0, 8.0, 16.0, 20.0])

    def test_writes_are_repeated_only_when_they_never_left_the_pc(self):
        s = Session(connect_timeout(), Resp(200))
        self.assertEqual(util.retrying_write(lambda: s.post("u")).status_code, 200)
        self.assertEqual(len(s.calls), 2)
        for error in (read_timeout(), connection_error()):
            s = Session(error)
            with self.assertRaises(type(error)):
                util.retrying_write(lambda: s.post("u"))
            self.assertEqual(len(s.calls), 1, type(error).__name__)
        s = Session(Resp(503))
        self.assertEqual(util.retrying_write(lambda: s.post("u")).status_code, 503)
        self.assertEqual(len(s.calls), 1, "a 5xx answer to a write is not sent again")


class Bing(Base):
    def client(self, *script):
        return bing.BingClient("0" * 32, http=Session(*script))

    def test_a_503_then_200_returns_the_data(self):
        c = self.client(Resp(503, text="busy"), Resp(200, {"d": [{"Date": "x"}]}))
        self.assertEqual(c.crawl_stats("https://a.example/"), [{"Date": "x"}])
        self.assertEqual(len(c.http.calls), 2)

    def test_three_connection_errors_raise(self):
        c = self.client(connection_error())
        with self.assertRaises(requests.exceptions.ConnectionError):
            c.feeds("https://a.example/")
        self.assertEqual(len(c.http.calls), 3)

    def test_a_throttled_url_info_call_is_made_once(self):
        c = self.client(Resp(400, text='{"ErrorCode":4,"Message":"ERROR!!! ThrottleUser"}'))
        with self.assertRaisesRegex(RuntimeError, "ThrottleUser"):
            c.url_info("https://a.example/", "https://a.example/p/")
        self.assertEqual(len(c.http.calls), 1)
        c = self.client(Resp(503))
        with self.assertRaises(RuntimeError):
            c.url_info("https://a.example/", "https://a.example/p/")
        self.assertEqual(len(c.http.calls), 1, "GetUrlInfo is never repeated")

    def test_a_client_error_is_never_retried(self):
        c = self.client(Resp(400, text="bad"))
        with self.assertRaises(RuntimeError):
            c.page_stats("https://a.example/")
        self.assertEqual(len(c.http.calls), 1)

    def test_a_url_batch_that_timed_out_reading_is_not_sent_again(self):
        c = self.client(read_timeout())
        with self.assertRaises(requests.exceptions.ReadTimeout):
            c.submit("https://a.example/", ["https://a.example/p/"])
        self.assertEqual(len(c.http.calls), 1)

    def test_a_url_batch_that_could_not_connect_is_sent_once_it_can(self):
        c = self.client(connect_timeout(), Resp(200, text="{}"))
        self.assertEqual(c.submit("https://a.example/", ["https://a.example/p/"]), (200, "{}"))
        c = self.client(connect_timeout(), Resp(200, text="{}"))
        self.assertEqual(c.submit_feed("https://a.example/", "https://a.example/sitemap.xml"), (200, "{}"))
        self.assertEqual(len(c.http.calls), 2)

    def test_the_key_never_reaches_the_log(self):
        c = self.client(connection_error())
        with self.assertRaises(requests.exceptions.ConnectionError):
            c.user_sites()
        self.assertTrue(self.logs)
        self.assertFalse([x for x in self.logs if "0" * 32 in x])


class Google(Base):
    def client(self, *script):
        c = google.GSCClient({"type": "service_account"})
        s = Session(*script)
        c._s = lambda: s
        return c, s

    def test_search_reads_survive_a_503(self):
        c, s = self.client(Resp(503), Resp(200, {"rows": [{"keys": ["2026-11-01"]}]}))
        self.assertEqual(c.search_dates("sc-domain:a.example", "2026-11-01", "2026-11-02"), [{"keys": ["2026-11-01"]}])
        self.assertEqual(len(s.calls), 2)
        c, s = self.client(connection_error(), Resp(200, {"rows": []}))
        self.assertEqual(c.search_pages("sc-domain:a.example", "2026-11-01", "2026-11-02"), [])
        c, s = self.client(Resp(502), Resp(200, {"rows": []}))
        self.assertEqual(c.search_queries("sc-domain:a.example", "2026-11-01", "2026-11-02"), [])
        c, s = self.client(Resp(504), Resp(200, {"sitemap": [{"path": "x"}]}))
        self.assertEqual(c.list_sitemaps("sc-domain:a.example"), [{"path": "x"}])

    def test_a_sitemap_submission_is_not_sent_twice(self):
        c, s = self.client(read_timeout())
        with self.assertRaises(requests.exceptions.ReadTimeout):
            c.submit_sitemap("sc-domain:a.example", "https://a.example/sitemap.xml")
        self.assertEqual(len(s.calls), 1)


class WordPress(Base):
    def client(self, *script):
        c = wp.WPClient.__new__(wp.WPClient)
        c.site, c.base, c.s = "a.example", "https://a.example", Session(*script)
        return c

    def test_a_dropped_connection_then_an_answer_succeeds(self):
        c = self.client(connection_error(), Resp(200, {"id": 7, "content": {"raw": "<p>x</p>"}, "modified_gmt": "m"}))
        self.assertEqual(c.raw(7, "posts"), ("<p>x</p>", "m"))
        self.assertEqual([m for m, _, _ in c.s.calls], ["GET", "GET"])

    def test_a_post_update_is_never_sent_twice(self):
        c = self.client(read_timeout())
        with self.assertRaises(requests.exceptions.ReadTimeout):
            c.update(7, "posts", "<p>new</p>")
        self.assertEqual(len(c.s.calls), 1)
        c = self.client(Resp(502, text="bad gateway"))
        with self.assertRaisesRegex(RuntimeError, "HTTP 502"):
            c.update(7, "posts", "<p>new</p>")
        self.assertEqual(len(c.s.calls), 1)

    def test_collection_reads_retry_a_server_error(self):
        c = self.client(Resp(503), Resp(200, []))
        self.assertEqual(c._get("posts", {}).status_code, 200)
        self.assertEqual(len(c.s.calls), 2)


if __name__ == "__main__":
    unittest.main()
