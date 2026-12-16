"""P0 pacing (16 Dec 2026): the link autopilot is off unless switched on, every site is strict until opted out by name,
and links, cleanups and prunes share one weekly touch budget per site, 48 hours apart."""
import datetime as dt
import sqlite3
import unittest
from unittest.mock import patch

from engine import links, pacing, store


def link(site, status="proposed", n=1):
    return {"id": f"{n:016x}", "site": site, "source": f"https://{site}/s/", "target": f"https://{site}/t{n}/",
            "anchor": "anchor words", "status": status}


class AutopilotDefaultTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript(store.SCHEMA)
        self.applied = []
        for target, fake in (("_apply_one", lambda db, lk, wpc, auto=False: (self.applied.append(lk["id"]) or True, "ok")),
                             ("_log_change", lambda *a: None),
                             ("_site_guard_check", lambda: "CLEAN")):      # never start the real guard from a test
            p = patch.object(links, target, side_effect=fake)
            p.start()
            self.addCleanup(p.stop)

    def apply(self, settings, items):
        clients = {lk["site"]: object() for lk in items}
        return links.apply(self.db, items, settings, clients, lambda *a: None)

    def touch(self, table, site, hours_ago):
        at = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours_ago)).replace(microsecond=0).isoformat()
        self.db.execute(f"INSERT INTO {table}(id, site, status, applied_at) VALUES(?,?,?,?)",
                        (f"{table}{hours_ago}", site, "applied", at))

    def test_off_when_never_set(self):
        self.apply({"strict_opt_out": ["plantastichaven.com"]}, [link("plantastichaven.com")])
        self.assertEqual(self.applied, [])

    def test_every_site_is_strict_until_opted_out_by_name(self):
        self.apply({"link_autopilot": True}, [link("plantastichaven.com")])
        self.assertEqual(self.applied, [])
        self.apply({"link_autopilot": True, "strict_opt_out": ["plantastichaven.com"]}, [link("plantastichaven.com")])
        self.assertEqual(self.applied, [f"{1:016x}"])

    def test_approved_links_apply_on_strict_sites(self):
        self.apply({}, [link("gearuptofit.com", n=1), link("gearuptofit.com", "approved", n=2)])
        self.assertEqual(self.applied, [f"{2:016x}"])

    def test_one_touch_per_run_because_of_spacing(self):
        self.apply({}, [link("frenchyfab.com", "approved", n=i) for i in range(1, 5)])
        self.assertEqual(len(self.applied), 1)

    def test_budget_is_shared_with_cleanups_and_prunes(self):
        self.touch("cleanup_ops", "frenchyfab.com", 100)
        self.touch("prune_ops", "frenchyfab.com", 60)
        self.apply({}, [link("frenchyfab.com", "approved")])
        self.assertEqual(len(self.applied), 1)                      # third touch of the week, 60 h after the last
        self.db.execute("DELETE FROM prune_ops")
        self.touch("prune_ops", "frenchyfab.com", 50)
        self.touch("link_ops", "frenchyfab.com", 140)
        self.applied.clear()
        self.apply({}, [link("frenchyfab.com", "approved", n=9)])
        self.assertEqual(self.applied, [])                          # 3 of 3 used

    def test_spacing_holds_a_second_touch(self):
        self.touch("cleanup_ops", "mysticaldigits.com", 20)
        ok, why = pacing.gate(self.db, "mysticaldigits.com", {})
        self.assertFalse(ok)
        self.assertIn("48 h spacing", why)
        self.assertTrue(pacing.gate(self.db, "mysticaldigits.com", {"touch_spacing_hours": 1})[0] is False)  # never below 48

    def test_budget_bounds(self):
        self.assertEqual(pacing.per_week({}), 3)
        self.assertEqual(pacing.per_week({"touches_per_site_per_week": 40}), pacing.MAX_PER_WEEK)
        self.assertEqual(pacing.per_week({"touches_per_site_per_week": 0}), 0)
        self.apply({"touches_per_site_per_week": 0}, [link("frenchyfab.com", "approved")])
        self.assertEqual(self.applied, [])


if __name__ == "__main__":
    unittest.main()
