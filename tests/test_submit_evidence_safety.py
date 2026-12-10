"""Recovery directive P0: submission evidence (regression tests).

Each case reproduces a hole at 3682bb5: a page with no lastmod went out on any audit within 8 days, an unparseable or
future lastmod was compared as text, a canonical the audit could not read (NULL) counted as 'not other', a page whose
text changed under an unchanged lastmod was never sent again, and the valuable pages among those were not re-read."""
import datetime as dt
import json
import sqlite3
import unittest

from engine import audit, config, store, submit
from unittest.mock import patch

from engine import indexnow
from test_indexnow_shared_key_and_bing_allowance import BASE, SHARED, SITE, FakeIndexNow, KeysFile, Web, add_pages

NOW = dt.datetime.now(dt.timezone.utc)


def iso(days=0, hours=0):
    return (NOW - dt.timedelta(days=days, hours=hours)).isoformat(timespec="seconds")


def new_db():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(store.SCHEMA)
    for m in store.MIGRATIONS:
        db.execute(m)
    return db


SKETCH = json.dumps(list(range(1, 101)))


class Evidence(unittest.TestCase):
    def setUp(self):
        self.db = new_db()
        self.addCleanup(self.db.close)

    def page(self, n, checked_days, lastmod="__same__", canonical="self", sketch=SKETCH, status=200):
        url = f"https://{SITE}/p{n}/"
        lm = iso(30) if lastmod == "__same__" else lastmod
        self.db.execute("INSERT INTO urls(url, site, kind, lastmod, in_sitemap) VALUES(?,?,'post',?,1)", (url, SITE, lm))
        self.db.execute("INSERT INTO audits(url, checked_at, lastmod_at_check, status, hops, noindex, robots_google, robots_bing, "
                        "words, canonical_state, sketch) VALUES(?,?,?,?,0,0,1,1,500,?,?)",
                        (url, iso(checked_days), lm, status, canonical, sketch))
        return url

    def urls(self):
        return {r["url"] for r in submit.indexable_rows(self.db, SITE)}


class Timestamps(Evidence):
    def test_missing_lastmod_needs_a_very_recent_read(self):
        ok = self.page(1, 1, lastmod=None)
        self.page(2, config.SUBMIT_NO_LASTMOD_DAYS + 2, lastmod=None)               # 3682bb5 sent this one
        self.assertEqual(self.urls(), {ok})

    def test_an_unparseable_lastmod_is_treated_as_unknown(self):
        ok = self.page(1, 1, lastmod="yesterday-ish")
        self.page(2, 5, lastmod="not a date")
        self.assertEqual(submit.lastmod_state("not a date"), "invalid")
        self.assertEqual(self.urls(), {ok})

    def test_a_future_lastmod_is_treated_as_unknown(self):
        future = (NOW + dt.timedelta(days=30)).isoformat(timespec="seconds")
        ok = self.page(1, 1, lastmod=future)
        self.page(2, 5, lastmod=future)
        self.assertEqual(submit.lastmod_state(future), "future")
        self.assertEqual(self.urls(), {ok})

    def test_a_little_clock_skew_is_not_the_future(self):
        self.assertEqual(submit.lastmod_state((NOW + dt.timedelta(hours=2)).isoformat()), "ok")

    def test_an_audit_stamped_in_the_future_is_not_fresh(self):
        url = self.page(1, 0)
        self.db.execute("UPDATE audits SET checked_at=? WHERE url=?", ((NOW + dt.timedelta(days=2)).isoformat(), url))
        self.assertEqual(self.urls(), set())

    def test_a_future_lastmod_never_counts_as_a_move(self):
        future = (NOW + dt.timedelta(days=30)).isoformat(timespec="seconds")
        url = self.page(1, 1, lastmod=future)
        self.db.execute("INSERT INTO submissions(url, channel, submitted_at, lastmod, http_status, content_sig) "
                        "VALUES(?,?,?,?,?,?)", (url, "indexnow", iso(1), iso(40), 200, SKETCH))
        self.assertEqual(submit.due(self.db, submit.indexable_rows(self.db, SITE), "indexnow"), [])


class Canonical(Evidence):
    def test_only_a_known_canonical_is_submitted(self):
        selfc = self.page(1, 1, canonical="self")
        none = self.page(2, 1, canonical="missing")             # no canonical declared: known, the engine picks it
        self.page(3, 1, canonical=None)                          # never read: unknown (3682bb5 submitted it)
        self.page(4, 1, canonical="other")
        self.page(5, 1, canonical="")
        self.assertEqual(self.urls(), {selfc, none})


class ChangedContent(Evidence):
    def sent(self, url, sig, lastmod=None):
        lm = lastmod or self.db.execute("SELECT lastmod FROM urls WHERE url=?", (url,)).fetchone()[0]
        self.db.execute("INSERT INTO submissions(url, channel, submitted_at, lastmod, http_status, content_sig) "
                        "VALUES(?,?,?,?,?,?)", (url, "indexnow", iso(2), lm, 200, sig))

    def test_changed_text_under_the_same_lastmod_is_due_again(self):
        url = self.page(1, 1)
        self.sent(url, json.dumps(list(range(500, 600))))       # what was sent shares nothing with the page now
        self.assertEqual([u for u, _ in submit.due(self.db, submit.indexable_rows(self.db, SITE), "indexnow")], [url])

    def test_a_small_change_is_not(self):
        url = self.page(1, 1)
        self.sent(url, json.dumps(list(range(1, 96)) + [1000, 1001, 1002, 1003, 1004]))
        self.assertEqual(submit.due(self.db, submit.indexable_rows(self.db, SITE), "indexnow"), [])

    def test_no_stored_signature_changes_nothing(self):
        url = self.page(1, 1)
        self.sent(url, None)
        self.assertEqual(submit.due(self.db, submit.indexable_rows(self.db, SITE), "indexnow"), [])

    def test_resemblance(self):
        a = json.dumps([1, 2, 3, 4])
        self.assertEqual(submit.resemblance(a, a), 1.0)
        self.assertEqual(submit.resemblance(a, json.dumps([5, 6, 7, 8])), 0.0)
        self.assertIsNone(submit.resemblance(a, "garbage"))
        self.assertIsNone(submit.resemblance(None, a))


class ReAudit(Evidence):
    def test_valuable_pages_with_an_undatable_lastmod_are_read_again_within_the_window(self):
        valuable = self.page(1, 4, lastmod=None)
        self.db.execute("INSERT INTO perf(url, gsc_impr) VALUES(?, 40)", (valuable,))
        sent = self.page(2, 4, lastmod=None)
        self.db.execute("INSERT INTO submissions(url, channel, submitted_at, lastmod, http_status) VALUES(?,?,?,?,?)",
                        (sent, "indexnow", iso(10), None, 200))        # no value, already accepted once: waits
        fresh = self.page(3, 1, lastmod=None)                          # read yesterday: not yet
        dated = self.page(4, 4)                                         # a trustworthy lastmod: the 7-day rule applies
        due = {url for _, url, _, _ in audit.due_rows(self.db, [SITE])[SITE]} if audit.due_rows(self.db, [SITE]) else set()
        self.assertIn(valuable, due)
        self.assertNotIn(sent, due)
        self.assertNotIn(fresh, due)
        self.assertNotIn(dated, due)

    def test_the_extra_reads_are_bounded_per_run(self):
        for i in range(config.AUDIT_UNCERTAIN_PER_RUN + 20):
            self.page(100 + i, 4, lastmod=None)                       # never accepted: all worth a read
        due = audit.due_rows(self.db, [SITE])[SITE]
        self.assertEqual(len(due), config.AUDIT_UNCERTAIN_PER_RUN)


class Channels(KeysFile):
    def run_submit(self, files, inow=None):
        inow = inow or FakeIndexNow()
        with patch.object(indexnow, "get", Web(files)), patch.object(indexnow.time, "sleep", lambda s: None):
            return submit.run(self.db, [SITE], indexnow_client=inow), inow

    def test_a_rate_limited_batch_is_not_recorded_as_accepted_and_goes_out_later(self):
        add_pages(self.db, 5)
        self.write({"*": {"key": SHARED}})
        summary, inow = self.run_submit({f"{BASE}/{SHARED}.txt": SHARED}, inow=FakeIndexNow(429))
        self.assertEqual(summary[SITE], {"indexnow": 0})
        codes = {r[0] for r in self.db.execute("SELECT http_status FROM submissions")}
        self.assertEqual(codes, {429})
        summary, inow = self.run_submit({f"{BASE}/{SHARED}.txt": SHARED})
        self.assertEqual(summary[SITE], {"indexnow": 5})
        summary, inow = self.run_submit({f"{BASE}/{SHARED}.txt": SHARED})          # a duplicate run sends nothing
        self.assertEqual(inow.calls, [])

    def test_the_sent_text_signature_is_stored_with_the_acceptance(self):
        add_pages(self.db, 1)
        self.db.execute("UPDATE audits SET sketch=?", (SKETCH,))
        self.write({"*": {"key": SHARED}})
        self.run_submit({f"{BASE}/{SHARED}.txt": SHARED})
        self.assertEqual(self.db.execute("SELECT content_sig FROM submissions").fetchone()[0], SKETCH)

    def test_a_partial_gate_verdict_submits_only_its_pass_lines(self):
        import subprocess
        items = [(f"{BASE}/a/", None), (f"{BASE}/b/", None), (f"{BASE}/c/", None)]
        out = f"PASS {BASE}/a/\nBLOCK {BASE}/b/\nSAFE TO SUBMIT: 1 of 3\n"            # c has no verdict line
        with patch.dict(config.SITE_GATES, {SITE: __file__}), \
                patch.object(submit.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, out, "")):
            self.assertEqual(submit.site_gate(SITE, items), [(f"{BASE}/a/", None)])
        cut = f"PASS {BASE}/a/\n"                                                      # cut off: no total line
        with patch.dict(config.SITE_GATES, {SITE: __file__}), \
                patch.object(submit.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, cut, "")):
            self.assertEqual(submit.site_gate(SITE, items), [])


if __name__ == "__main__":
    unittest.main()
