"""llms.txt: read once a run, checked against the engine's own audit, and a corrected copy previewed for the owner to
paste in by hand (engine/aeo.py fetch_llms, llms_check, llms_preview). The engine never publishes llms.txt."""
import pathlib
import re
import socket
import sqlite3
import unittest
from unittest.mock import patch

import requests

from engine import actioncards, aeo, store

SITE = "site.example"
BASE = f"https://{SITE}"


def memory_db():
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.executescript(store.SCHEMA)
    for sql in store.MIGRATIONS:
        try:
            db.execute(sql)
        except sqlite3.OperationalError:
            pass
    return db


def add_page(db, path, *, status=200, noindex=0, canonical="self", clicks=0, impr=0, title=None, desc=None, hops=0,
             final=None, error=None, audited=True):
    url = BASE + path
    db.execute("INSERT INTO urls(url, site, in_sitemap) VALUES(?,?,1)", (url, SITE))
    if audited:
        db.execute("INSERT INTO audits(url, checked_at, status, final_url, hops, ctype, noindex, robots_google, robots_bing, "
                   "canonical_state, title, description, error) VALUES(?,?,?,?,?,'text/html; charset=utf-8',?,1,1,?,?,?,?)",
                   (url, "2026-12-01T00:00:00+00:00", status, final or url, hops, noindex, canonical,
                    title if title is not None else f"Title {path}", desc, error))
    if clicks or impr:
        db.execute("INSERT INTO perf(url, site, gsc_clicks, gsc_impr, bing_clicks, bing_impr) VALUES(?,?,?,?,0,0)",
                   (url, SITE, clicks, impr))
    return url


def store_llms(db, text, kind="file", status=200, at="2026-12-03T06:00:00+00:00"):
    db.execute("INSERT OR REPLACE INTO llms_txt(site, fetched_at, status, kind, sha, text) VALUES(?,?,?,?,?,?)",
               (SITE, at, status, kind, "abc" if text else None, text))


class NoNetwork:
    """Any attempt to reach the network fails the test."""

    def __enter__(self):
        def refuse(*a, **k):
            raise AssertionError("network call")
        self.patches = [patch.object(requests.Session, "request", refuse), patch.object(socket, "create_connection", refuse),
                        patch.object(socket.socket, "connect", refuse)]
        for p in self.patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in self.patches:
            p.stop()


class Check(unittest.TestCase):
    def setUp(self):
        self.db = memory_db()
        self.addCleanup(self.db.close)
        add_page(self.db, "/", title="Site Example", desc="Guides to everything.", clicks=50)
        add_page(self.db, "/good/", clicks=30)
        add_page(self.db, "/hidden/", noindex=1, clicks=40)
        add_page(self.db, "/gone/", status=404, clicks=0)
        add_page(self.db, "/copy/", canonical="other")
        add_page(self.db, "/old/", hops=1, final=BASE + "/new/")
        add_page(self.db, "/new/", clicks=5)

    def test_a_listed_noindex_page_is_reported_and_left_out_of_the_preview(self):
        live = (f"# Site Example\n\n## Guides\n\n- [Good]({BASE}/good/): fine\n- [Hidden]({BASE}/hidden/): noindexed\n"
                f"- Gone page {BASE}/gone/\n- [Copy]({BASE}/copy/)\n- [Not ours](https://other.example/x/)\n")
        with NoNetwork():
            check = aeo.llms_check(self.db, SITE, live)
            prev = aeo.llms_preview(self.db, SITE, live, check)
        self.assertEqual(check["issues"]["noindex"], [BASE + "/hidden/"])
        self.assertEqual(check["issues"]["broken"], [BASE + "/gone/"])
        self.assertEqual(check["issues"]["canonical_other"], [BASE + "/copy/"])
        self.assertEqual(check["links"], 4, "only the site's own pages are counted")
        self.assertNotIn("/hidden/", prev["text"])
        self.assertNotIn("/gone/", prev["text"])
        self.assertIn(f"- [Good]({BASE}/good/): fine\n", prev["text"])
        self.assertIn("https://other.example/x/", prev["text"], "other sites' links are the owner's business")
        self.assertEqual([(r["url"], r["state"]) for r in prev["removed"]],
                         [(BASE + "/hidden/", "noindex"), (BASE + "/gone/", "broken"), (BASE + "/copy/", "canonical_other")])
        row = self.db.execute("SELECT noindex FROM audits WHERE url=?", (BASE + "/hidden/",)).fetchone()
        self.assertEqual(row[0], 1, "the noindex itself is never touched")

    def test_the_module_has_no_write_path_to_any_site(self):
        src = pathlib.Path(aeo.__file__).read_text(encoding="utf-8")
        self.assertFalse(re.search(r"\.(post|put|patch|delete)\(", src), "no HTTP write calls")
        self.assertFalse(re.search(r"\bfrom \. import [^\n]*\b(wp|publish|cfapi|links|cleanup|prune)\b", src))
        self.assertEqual(len(re.findall(r"session\.get\(", src)), 1, "the one read: /llms.txt")

    def test_a_redirected_link_points_at_where_it_lands(self):
        top = f"- {BASE}/\n- {BASE}/good/\n"
        live = top + f"- Old guide: {BASE}/old/\n- [Old]({BASE}/old/) and [Older]({BASE}/old/more/)\n"
        add_page(self.db, "/old/more/")
        check = aeo.llms_check(self.db, SITE, live)
        self.assertEqual(check["issues"]["redirected"], [[BASE + "/old/", BASE + "/new/"]])
        prev = aeo.llms_preview(self.db, SITE, live, check)
        self.assertEqual(prev["text"],
                         top + f"- Old guide: {BASE}/new/\n- [Old]({BASE}/new/) and [Older]({BASE}/old/more/)\n")
        self.assertEqual(prev["rewritten"], [{"from": BASE + "/old/", "to": BASE + "/new/"}])

    def test_well_visited_pages_it_misses_are_appended_others_are_not(self):
        add_page(self.db, "/twelve/", clicks=12, title="Twelve [guide]", desc="A page with twelve clicks.")
        add_page(self.db, "/three/", clicks=3)
        live = f"# Site Example\n\n- [Home]({BASE}/)\n- [Good]({BASE}/good)"
        check = aeo.llms_check(self.db, SITE, live)
        self.assertEqual([m["url"] for m in check["missing"]], [BASE + "/twelve/"],
                         "12 clicks is listed as missing; 3 clicks, noindexed and already listed pages are not")
        prev = aeo.llms_preview(self.db, SITE, live, check)
        self.assertEqual(prev["text"], live + "\n\n## Most visited pages\n\n"
                         f"- [Twelve (guide)]({BASE}/twelve/): A page with twelve clicks.\n")
        self.assertEqual(prev["added"], [BASE + "/twelve/"])
        again = aeo.llms_preview(self.db, SITE, prev["text"], aeo.llms_check(self.db, SITE, prev["text"]))
        self.assertEqual(again["text"], prev["text"], "a second pass changes nothing")

    def test_a_page_without_description_gets_no_suffix(self):
        add_page(self.db, "/bare/", clicks=11, title="", desc=None)
        prev = aeo.llms_preview(self.db, SITE, "# X\n", aeo.llms_check(self.db, SITE, "# X\n"))
        self.assertIn(f"- {BASE}/bare/\n", prev["text"])
        self.assertIn(f"- [Title /good/]({BASE}/good/)\n", prev["text"])

    def test_without_a_live_file_a_preview_is_drafted_from_indexable_pages(self):
        add_page(self.db, "/unread/", audited=False)
        with NoNetwork():
            check = aeo.llms_check(self.db, SITE, "")
            prev = aeo.llms_preview(self.db, SITE, None, check)
        self.assertTrue(prev["text"].startswith("# Site Example\n\n> Guides to everything.\n\n## Main pages\n\n"))
        listed = [n for _, n in aeo._own_links(prev["text"], SITE)]
        self.assertEqual(listed, [BASE + "/", BASE + "/good/", BASE + "/new/"], "by clicks, indexable pages only")
        for bad in ("/hidden/", "/gone/", "/copy/", "/old/", "/unread/"):
            self.assertNotIn(BASE + bad + ")", prev["text"])

    def test_nothing_to_change_leaves_the_live_text_as_it_is(self):
        live = f"# Site Example\r\n\r\n> Hello.\r\n\r\n- [Home]({BASE}/)\r\n- [Good]({BASE}/good/)\r\n- [Gone? no]({BASE}/new/)"
        prev = aeo.llms_preview(self.db, SITE, live, aeo.llms_check(self.db, SITE, live))
        self.assertEqual(prev["text"], live)
        self.assertEqual((prev["removed"], prev["rewritten"], prev["added"]), ([], [], []))

    def test_a_listed_page_the_engine_does_not_know_is_counted_not_judged(self):
        live = f"- {BASE}/\n- {BASE}/unknown-page/\n- {BASE}/good\n- http://www.{SITE}/good/\n"
        check = aeo.llms_check(self.db, SITE, live)
        self.assertEqual(check["issues"]["unknown"], 1)
        self.assertEqual(check["states"][BASE + "/good"], "ok", "a missing end slash still finds the page")
        self.assertEqual(check["states"][f"http://www.{SITE}/good/"], "ok", "so do http and www")
        self.assertEqual(aeo.llms_preview(self.db, SITE, live, check)["text"], live)


class FakeResponse:
    def __init__(self, status, ctype, body):
        self.status_code, self.headers, self.body = status, {"Content-Type": ctype}, body.encode("utf-8")

    def iter_content(self, size):
        for i in range(0, len(self.body), size):
            yield self.body[i:i + size]

    def close(self):
        pass


class FakeSession:
    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def get(self, url, **kw):
        self.calls.append((url, kw))
        a = self.answers[url]
        if isinstance(a, Exception):
            raise a
        return FakeResponse(*a)


class Fetch(unittest.TestCase):
    def setUp(self):
        self.db = memory_db()
        self.addCleanup(self.db.close)

    def fetch(self, answers, sites):
        s = FakeSession({f"https://{k}/llms.txt": v for k, v in answers.items()})
        with patch.object(aeo, "now_iso", lambda: "2026-12-03T07:00:00+00:00"):
            aeo.fetch_llms(self.db, sites, session=s)
        return s

    def row(self, site):
        return self.db.execute("SELECT fetched_at, status, kind, sha, text FROM llms_txt WHERE site=?", (site,)).fetchone()

    def test_each_answer_is_classified_and_stored(self):
        s = self.fetch({"a.example": (200, "text/plain; charset=utf-8", "# A\n- https://a.example/x/\n"),
                        "b.example": (200, "text/html", "<!doctype html><p>Not found</p>"),
                        "c.example": (200, "text/plain", "  <html>soft 404</html>"),
                        "d.example": (404, "text/html", "<p>404</p>"),
                        "e.example": (410, "text/plain", "gone")}, ["a.example", "b.example", "c.example", "d.example",
                                                                    "e.example"])
        self.assertEqual(len(s.calls), 5, "one GET per site")
        url, kw = s.calls[0]
        self.assertEqual((kw["timeout"], kw["headers"]["User-Agent"]), (30, aeo.config.UA))
        a = self.row("a.example")
        self.assertEqual((a["kind"], a["status"], a["text"], a["fetched_at"]),
                         ("file", 200, "# A\n- https://a.example/x/\n", "2026-12-03T07:00:00+00:00"))
        self.assertEqual(len(a["sha"]), 16)
        self.assertEqual([self.row(x)["kind"] for x in ("b.example", "c.example", "d.example", "e.example")],
                         ["html", "html", "missing", "missing"])
        self.assertIsNone(self.row("b.example")["text"], "a page served instead of the file is not kept")

    def test_a_failed_read_keeps_the_previous_copy_and_its_time(self):
        self.db.execute("INSERT INTO llms_txt(site, fetched_at, status, kind, sha, text) VALUES(?,?,?,?,?,?)",
                        ("a.example", "2026-12-01T07:00:00+00:00", 200, "file", "old", "# Old\n"))
        self.fetch({"a.example": requests.Timeout("slow"), "b.example": (503, "text/plain", "busy")},
                   ["a.example", "b.example"])
        self.assertEqual(tuple(self.row("a.example")), ("2026-12-01T07:00:00+00:00", 200, "file", "old", "# Old\n"))
        b = self.row("b.example")
        self.assertEqual((b["kind"], b["status"], b["text"]), ("error", 503, None), "no earlier copy: the failure is kept")

    def test_the_text_is_capped(self):
        self.fetch({"a.example": (200, "text/plain", "x" * (aeo.LLMS_MAX_CHARS + 5000))}, ["a.example"])
        self.assertEqual(len(self.row("a.example")["text"]), aeo.LLMS_MAX_CHARS)


class InTheAnalysis(unittest.TestCase):
    def setUp(self):
        self.db = memory_db()
        self.addCleanup(self.db.close)
        add_page(self.db, "/", title="Site Example", clicks=50)
        add_page(self.db, "/hidden/", noindex=1)
        add_page(self.db, "/top/", clicks=20)

    def test_not_read_yet_gives_no_block(self):
        a = aeo.analyze(self.db, SITE)
        self.assertIsNone(a["llms"])
        self.assertIsNone(a["summary"]["llms"])

    def test_block_summary_and_decision(self):
        store_llms(self.db, f"# Site\n- [Home]({BASE}/)\n- [Hidden]({BASE}/hidden/)\n")
        with NoNetwork():
            a = aeo.analyze(self.db, SITE)
        b = a["llms"]
        self.assertEqual(set(b) >= {"live", "issues", "missing", "preview", "diff", "note"}, True)
        self.assertEqual(b["live"], {"kind": "file", "status": 200, "fetched_at": "2026-12-03T06:00:00+00:00",
                                     "links": 2, "sha": "abc"})
        self.assertEqual(b["issues"]["noindex"], [BASE + "/hidden/"])
        self.assertEqual([m["url"] for m in b["missing"]], [BASE + "/top/"])
        self.assertIn("never publishes", b["note"])
        self.assertIn("-- [Hidden]", b["diff"])
        self.assertIn("+## Most visited pages", b["diff"])
        self.assertEqual(a["summary"]["llms"], {"kind": "file", "fetched_at": "2026-12-03T06:00:00+00:00",
                                                "noindex_listed": 1, "broken_listed": 0, "missing_top": 1})
        out = [d for d in aeo.decisions(SITE, a) if d["id"].endswith(":llms")]
        self.assertEqual(len(out), 1)
        d = out[0]
        self.assertEqual((d["id"], d["tier"], d["kind"], d["execution"]), (f"aeo:{SITE}:llms", 3, "aeo", "manual"))
        self.assertEqual(d["evidence"][0]["source"], "llms_txt")
        self.assertEqual(d["evidence"][0]["at"], "2026-12-03T06:00:00+00:00")
        self.assertIsNone(d["impact"]["value"])
        self.assertEqual(len(actioncards.clean(out, [SITE])), 1, "a valid decision")

    def test_a_site_without_the_file_gets_a_draft_and_no_decision(self):
        store_llms(self.db, None, kind="missing", status=404)
        a = aeo.analyze(self.db, SITE)
        self.assertTrue(a["llms"]["preview"].startswith("# Site Example\n"))
        self.assertEqual(a["llms"]["diff"], "")
        self.assertEqual([d for d in aeo.decisions(SITE, a) if d["id"].endswith(":llms")], [])

    def test_a_file_never_read_has_no_draft(self):
        store_llms(self.db, None, kind="error", status=500)
        a = aeo.analyze(self.db, SITE)
        self.assertEqual((a["llms"]["live"]["kind"], a["llms"]["preview"]), ("error", ""))


if __name__ == "__main__":
    unittest.main()
