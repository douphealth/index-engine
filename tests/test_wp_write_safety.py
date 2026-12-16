"""WordPress saves never silently undo another editor's change, and a one-link change keeps the post's modified date
where the AEO engine's helper offers it (engine/wp.py WPClient.update, links._apply_one, cleanup._apply_one)."""
import sqlite3
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import MagicMock, patch

from engine import cleanup, config, links, store, wp

S = "site.example"
SRC, TGT = f"https://{S}/source/", f"https://{S}/target/"
BODY = "<p>Read the anchor words guide before you start.</p>"


def new_db():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(store.SCHEMA)
    for sql in store.MIGRATIONS:
        try:
            db.execute(sql)
        except sqlite3.OperationalError:
            pass
    return db


class Resp:
    def __init__(self, status=200, body=None):
        self.status_code, self._body, self.text = status, body if body is not None else {}, ""

    def json(self):
        return self._body


def client(helper=None):
    """A WPClient without a login, its HTTP session mocked: GET /aeo/v1/ping answers `helper` (None: 404)."""
    c = wp.WPClient.__new__(wp.WPClient)
    c.site, c.base, c.ok = S, f"https://{S}", True
    c.s = MagicMock()
    c.s.get.return_value = Resp(200, {"version": 4, "features": helper}) if helper is not None else Resp(404)
    c.s.request.side_effect = lambda method, url, **kw: Resp(200, {"id": 7, "content": {"raw": kw["json"]["content"]}})
    return c


class UpdateTest(unittest.TestCase):
    def test_conflict_writes_nothing(self):
        c = client()
        with patch.object(wp.WPClient, "raw", return_value=("<p>someone else's edit</p>", "2026-12-09T08:00:00")):
            with self.assertRaises(wp.WriteConflict):
                c.update(7, "posts", "<p>new</p>", expect=BODY)
        c.s.request.assert_not_called()

    def test_unchanged_post_is_saved(self):
        c = client()
        with patch.object(wp.WPClient, "raw", return_value=(BODY, "2026-12-09T08:00:00")):
            c.update(7, "posts", "<p>new</p>", expect=BODY)
        method, url = c.s.request.call_args[0]
        self.assertEqual((method, url), ("POST", f"https://{S}/wp-json/wp/v2/posts/7"))
        self.assertEqual(c.s.request.call_args[1]["json"], {"content": "<p>new</p>"})

    def test_keep_modified_save_is_refused_without_the_helper(self):
        """P0 re-date churn: a save that must keep the date is never sent where the date would move."""
        c = client(["keep_modified", "seo_meta"])
        c.update(7, "posts", "<p>new</p>", keep_modified=True)
        self.assertTrue(c.s.request.call_args[1]["json"].get("aeo_keep_modified"))
        for helper in (["seo_meta"], None):
            c = client(helper)
            with self.assertRaises(wp.DateWouldMove):
                c.update(7, "posts", "<p>new</p>", keep_modified=True)
            c.s.request.assert_not_called()

    def test_moved_date_is_rolled_back_and_raised(self):
        c = client(["keep_modified"])
        posts = {"raw": BODY, "mod": "2026-12-01T00:00:00"}

        def request(method, url, **kw):
            if method == "POST":
                posts["raw"], posts["mod"] = kw["json"]["content"], "2026-12-16T07:00:00"
            return Resp(200, {"id": 7, "content": {"raw": posts["raw"]}, "modified_gmt": posts["mod"]})
        c.s.request.side_effect = request
        with patch.object(wp.WPClient, "raw", lambda self, pid, typ: (posts["raw"], posts["mod"])):
            with self.assertRaises(wp.DateMoved) as e:
                c.update(7, "posts", "<p>new</p>", expect=BODY, keep_modified=True)
        self.assertTrue(e.exception.rolled_back)
        self.assertEqual(posts["raw"], BODY)

    def test_no_keep_modified_unless_asked(self):
        c = client(["keep_modified"])
        c.update(7, "posts", "<p>new</p>")
        self.assertNotIn("aeo_keep_modified", c.s.request.call_args[1]["json"])
        c.s.get.assert_not_called()                     # the helper is not even asked

    def test_helper_is_asked_once(self):
        c = client(["keep_modified"])
        for _ in range(3):
            c.update(7, "posts", "<p>new</p>", keep_modified=True)
        self.assertEqual(c.s.get.call_count, 1)

    def test_helper_that_does_not_answer(self):
        c = client()
        c.s.get.side_effect = wp.requests.ConnectionError("down")
        self.assertEqual(c.helper_features(), frozenset())


class FakeWP:
    """A WordPress whose post changes under the engine (`edit_before_save`) the first time it is read."""
    def __init__(self, raw, edit_before_save=None):
        self.site, self.base, self.ok = S, f"https://{S}", True
        self.post, self.edit, self.saves, self.reads = raw, edit_before_save, [], 0

    def raw(self, pid, typ):
        self.reads += 1
        out = self.post
        if self.edit and self.reads == 1:
            self.post = self.edit                      # another engine saves right after our read
        return out, "2026-12-01T00:00:00"

    def helper_features(self):
        return frozenset({"keep_modified"})

    def update(self, pid, typ, raw, expect=None, keep_modified=False, url=None):
        self.urls = getattr(self, "urls", []) + [url]
        if expect is not None and self.post != expect:
            raise wp.WriteConflict("changed")
        self.saves.append((raw, keep_modified))
        self.post = raw


class LinkApplyTest(unittest.TestCase):
    def setUp(self):
        self.db = new_db()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for target, attr, value in ((config, "OUT", Path(tmp.name)), (links, "purge", lambda *a: "purged"),
                                    (links, "locate", lambda db, wpc, url: (7, "posts")),
                                    (links, "visible_to_visitors", lambda s, t: (True, None, None)),
                                    (links, "get", MagicMock(return_value=MagicMock(text=""))),
                                    (links.time, "sleep", lambda s: None)):
            p = patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)
        self.db.execute("INSERT INTO link_corpus VALUES(?,?,?,?,?,?)",
                        (SRC, S, 7, "posts", "2026-12-01T00:00:00", zlib.compress(BODY.encode())))
        self.lk = {"id": "x", "site": S, "source": SRC, "target": TGT, "anchor": "anchor words", "status": "approved"}

    def stored(self):
        return zlib.decompress(self.db.execute("SELECT raw FROM link_corpus WHERE url=?", (SRC,)).fetchone()[0]).decode()

    def test_link_keeps_date_and_updates_the_stored_copy(self):
        w = FakeWP(BODY)
        ok, msg = links._apply_one(self.db, self.lk, w)
        self.assertTrue(ok, msg)
        self.assertEqual(len(w.saves), 1)
        self.assertTrue(w.saves[0][1])                                 # keep_modified asked for
        self.assertEqual(w.urls, [self.lk["source"]])                 # the page's shared write lock is taken
        self.assertIn(f'<a href="{TGT}">anchor words</a>', self.stored())

    def test_concurrent_edit_is_not_overwritten(self):
        theirs = BODY + "<p>Added by the AEO engine.</p>"
        w = FakeWP(BODY, edit_before_save=theirs)
        ok, msg = links._apply_one(self.db, self.lk, w)
        self.assertFalse(ok)
        self.assertIn("changed while the link was being added", msg)
        self.assertEqual(w.saves, [])
        self.assertEqual(w.post, theirs)                               # their change survives
        self.assertEqual(self.stored(), BODY)

    def test_undo_keeps_date(self):
        linked = BODY.replace("anchor words", f'<a href="{TGT}">anchor words</a>')
        self.db.execute("INSERT INTO link_ops(id, site, source, target, anchor, post_id, post_type, status, applied_at, "
                        "backup, result) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        ("x", S, SRC, TGT, "anchor words", 7, "posts", "applied", "2026-12-01", "bk.json", "ok"))
        w = FakeWP(linked)
        out = []
        with patch.object(links, "_log_change", lambda *a: None):
            links._undo(self.db, dict(self.lk, status="undo"), w, lambda *a: out.append(a))
        self.assertEqual(out[0][1], "undone")
        self.assertEqual(w.post, BODY)
        self.assertTrue(w.saves[0][1])


class CleanupApplyTest(unittest.TestCase):
    def test_concurrent_edit_is_not_overwritten(self):
        db = new_db()
        raw = ("<p>Intro.</p><h2>Visual Examples From the WordPress Media Library</h2><p>x</p>"
               "<h2>Real section</h2><p>Body.</p>")
        theirs = raw + "<p>Their edit.</p>"
        w = FakeWP(raw, edit_before_save=theirs)
        item = {"id": "c" * 16, "site": S, "url": SRC, "status": "approved",
                "sections": '[{"heading": "Visual Examples From the WordPress Media Library", "kind": "leftover"}]'}
        with tempfile.TemporaryDirectory() as tmp, patch.object(config, "OUT", Path(tmp)), \
                patch.object(cleanup, "locate", lambda db, wpc, url: (7, "posts")), \
                patch.object(cleanup, "live_counts", lambda url, gone: {}):
            ok, msg = cleanup._apply_one(db, item, w)
        self.assertFalse(ok)
        self.assertIn("changed while the cleanup was being prepared", msg)
        self.assertEqual((w.saves, w.post), ([], theirs))

    def test_a_failed_store_is_not_restored_over_someone_elses_later_save(self):
        """Recovery P0: the restore after a save WordPress did not keep is optimistic too."""
        db = new_db()
        raw = ("<p>Intro.</p><h2>Visual Examples From the WordPress Media Library</h2><p>x</p>"
               "<h2>Real section</h2><p>Body.</p>")
        theirs = raw + "<p>Their edit.</p>"

        item = {"id": "d" * 16, "site": S, "url": SRC, "status": "approved",
                "sections": '[{"heading": "Visual Examples From the WordPress Media Library", "kind": "leftover"}]'}
        w2 = FakeWP(raw)

        def late_edit(pid, typ, new, expect=None, keep_modified=False, url=None):
            if expect is not None and w2.post != expect:
                raise wp.WriteConflict("changed")
            w2.saves.append((new, keep_modified))
            w2.post = raw if len(w2.saves) == 1 else new     # store ignored
        w2.update = late_edit
        orig_raw = w2.raw

        def raw_then_edit(pid, typ):
            out = orig_raw(pid, typ)
            if w2.saves:                                    # someone saves right after our post-save read
                w2.post = theirs
            return out
        w2.raw = raw_then_edit
        with tempfile.TemporaryDirectory() as tmp, patch.object(config, "OUT", Path(tmp)), \
                patch.object(cleanup, "locate", lambda db, wpc, url: (7, "posts")), \
                patch.object(cleanup, "live_counts", lambda url, gone: {}):
            ok, msg = cleanup._apply_one(db, item, w2)
        self.assertFalse(ok)
        self.assertIn("changed again before it could be restored", msg)
        self.assertEqual(w2.post, theirs)                   # their text survives


if __name__ == "__main__":
    unittest.main()
