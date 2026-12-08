"""The link experiment enrols only the targets a run actually reaches (8 Dec 2026).

Enrolling every page a link could be proposed for put hundreds of pages in the treat arm while the daily cap linked a
few of them, so the share of offered pages that got a link stayed under holdout.MIN_COMPLIANCE and the randomized
result could never be read."""
import sqlite3
import unittest
from unittest.mock import patch

from engine import holdout, links, store
from test_growth_links import FakeWP

SITE = "plants.test"
B = "https://plants.test"
NAMES = ["Zebra Orchid Repotting", "Velvet Calathea Misting", "Copper Fern Pruning", "Silver Pothos Propagation",
         "Amber Cactus Grafting", "Coral Begonia Fertilizing"]


def url(name):
    return f"{B}/{name.lower().replace(' ', '-')}/"


class LinkEnrolmentTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript(store.SCHEMA)
        pages, self.texts, self.gain = {}, {}, {}
        for i, n in enumerate(NAMES):                       # six unindexed targets, best first, two sources each
            t = url(n)
            pages[t] = (n, "DISCOVERED_NOT_INDEXED")
            self.texts[t] = "<p>Body text of the target page with nothing linked here at all.</p>"
            self.gain[t] = 10 - i
            for j in range(2):
                s = f"{B}/source-{i}-{j}/"
                pages[s] = (f"Unrelated Source Topic{i}x{j} Delta{i}{j}", "INDEXED")
                self.texts[s] = f"<p>Many growers ask about {n.lower()} in spring, and the steps below depend on light.</p>"
        for k in range(30):
            s = f"{B}/filler-{k}/"
            pages[s] = (f"Filler Subject Gamma{k} Omega{k}", "INDEXED")
            self.texts[s] = f"<p>Filler page {k} about gamma{k} only.</p>"
        for u, (title, _b) in pages.items():
            self.db.execute("INSERT INTO audits(url, title, h1) VALUES(?,?,'')", (u, title))
        self.results = {SITE: {"buckets": {u: (b, set()) for u, (_t, b) in pages.items()},
                               "rows": [{"url": u, "kind": "post", "gsc_clicks": 1, "bing_clicks": 0} for u in pages],
                               "opportunities": {"items": []}}}
        patcher = patch.object(links, "log")
        patcher.start()
        self.addCleanup(patcher.stop)

    def propose(self, per_site):
        return links.propose(self.db, self.results, self.gain, {SITE: FakeWP(self.texts)}, per_site=per_site)

    def test_only_reached_targets_are_enrolled_and_a_held_one_is_skipped(self):
        calls = []

        def assign(db, kind, site, urls, states=None, **kw):
            calls.append(list(urls))
            return {urls[0]} if urls[0] == url(NAMES[0]) else set()
        with patch.object(holdout, "assign", assign):
            out = self.propose(per_site=2)
        # The best target is held; the next one fills the run's two proposals; nothing after it is enrolled.
        self.assertEqual(calls, [[url(NAMES[0])], [url(NAMES[1])]])
        self.assertEqual({p["target"] for p in out}, {url(NAMES[1])})

    def test_enrolment_follows_the_proposals_with_the_real_hash(self):
        out = self.propose(per_site=4)
        enrolled = {r[0]: r[1] for r in self.db.execute("SELECT url, arm FROM experiment WHERE kind='link'")}
        treated = {p["target"] for p in out}
        self.assertEqual({u for u, a in enrolled.items() if a == "treat"}, treated)
        self.assertLess(len(enrolled), len(NAMES))       # before: all six were enrolled on the first run


if __name__ == "__main__":
    unittest.main()
