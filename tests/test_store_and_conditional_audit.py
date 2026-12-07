"""Phase 1 infrastructure: the schema stamp (PRAGMA user_version), set_meta under one write lock, quota_add committed
at once, BingClient on the pooled per-thread session, and conditional audit re-reads (ETag / Last-Modified -> 304)."""
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from engine import audit, bing, store, util
from engine.util import now_iso


class Raw:
    def __init__(self, body):
        self.body = body

    def read(self, n, decode_content=True):
        return self.body[:n]


class Resp:
    def __init__(self, status=200, body=b"", headers=None, url="https://example.com/a/", history=()):
        self.status_code, self.raw, self.url, self.history = status, Raw(body), url, list(history)
        self.headers = {"Content-Type": "text/html; charset=utf-8", **(headers or {})}
        self.encoding = "utf-8"

    def close(self):
        pass


class Rp:
    def can_fetch(self, agent, url):
        return True


PAGE = (b"<html><head><title>Alpha guide</title><link rel='canonical' href='https://example.com/a/'></head><body>"
        b"<article class='entry-content'><h1>Alpha</h1><p>" + b"word " * 400 +
        b"<a href='/b/'>b</a></p></article></body></html>")


class Tmp(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "t.db"
        self.db = store.connect(self.path)

    def tearDown(self):
        self.db.close()
        self.dir.cleanup()


class SchemaStamp(Tmp):
    def test_connect_stamps_and_then_skips_the_migrations(self):
        self.assertEqual(self.db.execute("PRAGMA user_version").fetchone()[0], store.SCHEMA_STAMP)
        with patch.object(store, "migrate", wraps=store.migrate) as mig:
            store.connect(self.path).close()
        mig.assert_not_called()

    def test_a_deleted_table_is_recreated(self):
        self.db.execute("DROP TABLE content_memo")         # documented as safe to delete
        self.db.commit()
        db2 = store.connect(self.path)
        self.assertTrue(db2.execute("SELECT 1 FROM sqlite_master WHERE name='content_memo'").fetchone())
        db2.close()

    def test_an_older_stamp_runs_every_migration(self):
        self.db.execute("PRAGMA user_version=1")
        self.db.commit()
        with patch.object(store, "migrate", wraps=store.migrate) as mig:
            store.connect(self.path).close()
        mig.assert_called_once()

    def test_new_audit_columns_exist(self):
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(audits)")}
        self.assertTrue({"etag", "last_modified", "body_at"} <= cols)

    def test_every_schema_table_is_known(self):
        self.assertIn("action_ledger", store.TABLES)
        self.assertIn("ticks", store.TABLES)               # created by a MIGRATION, not SCHEMA


class MetaAndQuota(Tmp):
    def test_set_meta_merges_keys(self):
        store.set_meta(self.db, "a.com", x=1)
        store.set_meta(self.db, "a.com", y=2)
        self.assertEqual(store.get_meta(self.db, "a.com"), {"x": 1, "y": 2})
        self.assertFalse(self.db.in_transaction)

    def test_set_meta_inside_an_open_transaction_commits_it_as_before(self):
        self.db.execute("INSERT INTO manual_queue(url, queued_at) VALUES('u', 't')")
        store.set_meta(self.db, "a.com", x=1)
        other = sqlite3.connect(str(self.path))
        self.assertEqual(other.execute("SELECT COUNT(*) FROM manual_queue").fetchone()[0], 1)
        other.close()

    def test_set_meta_rolls_back_its_own_lock_on_error(self):
        with patch.object(store.json, "dumps", side_effect=ValueError("boom")):
            with self.assertRaises(ValueError):
                store.set_meta(self.db, "a.com", x=1)
        self.assertFalse(self.db.in_transaction)

    def test_quota_add_is_visible_to_another_connection_at_once(self):
        store.quota_add(self.db, "2026-12-07", "sc-domain:a.com", 3)
        other = store.connect(self.path)
        self.assertEqual(store.quota_used(other, "2026-12-07", "sc-domain:a.com"), (3, False))
        other.close()


class BingSession(unittest.TestCase):
    def test_without_a_session_each_thread_uses_its_pooled_session(self):
        client = bing.BingClient("k" * 32)
        seen = []
        t = threading.Thread(target=lambda: seen.append(client.http))
        t.start()
        t.join()
        self.assertIs(client.http, util.http())
        self.assertIsNot(seen[0], client.http)              # another thread, its own session

    def test_a_given_session_is_kept(self):
        s = object()
        self.assertIs(bing.BingClient("k" * 32, http=s).http, s)


class ConditionalAudit(Tmp):
    def fetch(self, responses, prior=None):
        calls = []

        def fake_get(url, **kw):
            calls.append(kw.get("headers"))
            return responses.pop(0)
        with patch.object(audit, "get", side_effect=fake_get), patch.object(audit.time, "sleep"):
            rec = audit.fetch_page("https://example.com/a/", Rp(), prior=prior)
        return rec, calls

    def stored(self, **kw):
        rec, _ = self.fetch([Resp(200, PAGE, {"ETag": '"v1"', "Last-Modified": "Mon, 01 Dec 2026 10:00:00 GMT"})])
        self.db.execute("INSERT INTO urls(url, site, in_sitemap) VALUES(?, 'example.com', 1)", (rec["url"],))
        audit.save(self.db, rec, None)
        self.db.commit()
        row = dict(self.db.execute("SELECT * FROM audits WHERE url=?", (rec["url"],)).fetchone())
        row.update(kw)
        return row

    def test_a_full_200_keeps_its_validators(self):
        row = self.stored()
        self.assertEqual((row["etag"], row["last_modified"]), ('"v1"', "Mon, 01 Dec 2026 10:00:00 GMT"))
        self.assertEqual(row["body_at"], row["checked_at"])

    def test_304_keeps_the_stored_row_and_its_links(self):
        prior = self.stored()
        rec, calls = self.fetch([Resp(304, b"", {"ETag": '"v1"'})], prior)
        self.assertEqual(calls[0], {"If-None-Match": '"v1"', "If-Modified-Since": "Mon, 01 Dec 2026 10:00:00 GMT"})
        self.assertTrue(rec["not_modified"])
        audit.save(self.db, rec, None)
        row = dict(self.db.execute("SELECT * FROM audits WHERE url=?", (prior["url"],)).fetchone())
        for k in ("status", "title", "h1", "words", "sketch", "canonical_state", "out_links", "body_at", "etag"):
            self.assertEqual(row[k], prior[k], k)
        self.assertNotEqual(row["checked_at"], None)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM links WHERE src=?", (prior["url"],)).fetchone()[0], 1)

    def test_304_after_a_redirect_is_read_again_in_full(self):
        prior = self.stored()
        rec, calls = self.fetch([Resp(304, b"", history=[object()]), Resp(200, PAGE)], prior)
        self.assertEqual(len(calls), 2)
        self.assertIsNone(calls[1])
        self.assertFalse(rec.get("not_modified"))
        self.assertEqual(rec["status"], 200)

    def test_304_naming_a_robots_rule_is_read_again_in_full(self):
        prior = self.stored()
        rec, calls = self.fetch([Resp(304, b"", {"X-Robots-Tag": "noindex"}), Resp(200, PAGE)], prior)
        self.assertEqual(len(calls), 2)
        self.assertFalse(rec.get("not_modified"))

    def test_no_conditional_request_when_the_body_is_old_or_the_answer_was_not_a_plain_200(self):
        base = {"status": 200, "hops": 0, "error": None, "etag": '"v"', "last_modified": None, "body_at": now_iso()}
        self.assertEqual(audit.conditional_headers(base), {"If-None-Match": '"v"'})
        self.assertIsNone(audit.conditional_headers({**base, "body_at": "2026-01-01T00:00:00+00:00"}))
        self.assertIsNone(audit.conditional_headers({**base, "status": 404}))
        self.assertIsNone(audit.conditional_headers({**base, "hops": 1}))
        self.assertIsNone(audit.conditional_headers({**base, "etag": None}))
        self.assertIsNone(audit.conditional_headers({**base, "body_at": None}))
        self.assertIsNone(audit.conditional_headers(None))

    def test_priors_leave_out_pages_whose_aeo_features_are_stale(self):
        prior = self.stored()
        work = {"example.com": [(2, prior["url"], "example.com", None)]}
        self.assertIn(prior["url"], audit._priors(self.db, work, set()))
        self.db.execute("UPDATE aeo_pages SET version='old' WHERE url=?", (prior["url"],))
        self.assertNotIn(prior["url"], audit._priors(self.db, work, set()))

    def test_priors_leave_out_query_pages_without_kept_words(self):
        prior = self.stored()
        work = {"example.com": [(2, prior["url"], "example.com", None)]}
        self.assertNotIn(prior["url"], audit._priors(self.db, work, {prior["url"]}))


if __name__ == "__main__":
    unittest.main()
