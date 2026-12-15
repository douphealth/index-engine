"""Privacy, publisher membership and quota evidence regressions."""
import datetime as dt
import json
import os
import unittest
from unittest import mock
from engine import portfolio_coord as pc
from test_coord_publish import doc, coord_publish


class ClaimIntegrity(unittest.TestCase):
    def test_registered_missing_publisher_is_unknown_on_first_run(self):
        domain = "gearuptofit.com"
        got = {(r, domain): (404, "") for r in pc.SIBLINGS}
        self.assertIn("douphealth/aeo-optimization", pc._view(domain, got, "2026-12-14")["unknown"])

    def test_operator_registry_and_bad_registry(self):
        with mock.patch.dict(os.environ, {"INDEX_ENGINE_COORD_EXPECTED":
                                          json.dumps({"site.example": [pc.SIBLINGS[1]]})}):
            self.assertTrue(pc._expected(pc.SIBLINGS[1], "site.example", "2026-12-14"))
        with mock.patch.dict(os.environ, {"INDEX_ENGINE_COORD_EXPECTED": "invalid"}):
            self.assertTrue(pc._expected(pc.SIBLINGS[2], "site.example", "2026-12-14"))

    def test_reject_sensitive_or_malformed_claims_and_bad_usage(self):
        today = dt.date(2026, 12, 13)
        for url in ("https://gearuptofit.com/a/?token=private", "https://u:p@gearuptofit.com/a/",
                    "ftp://gearuptofit.com/a/", "https://gearuptofit.com/a/#private"):
            d = doc(claims=[{"kind": "inspect", "url": url, "day": "2026-12-13"}])
            why = coord_publish.valid(d, "gearuptofit.com", today)
            self.assertIsNotNone(why)
            self.assertNotIn("private", why)
        for usage in ({"inspect": {"2026-12-13": True}}, {"inspect": {"2099-01-01": 1}}):
            self.assertIsNotNone(coord_publish.valid(doc(usage=usage), "gearuptofit.com", today))
        self.assertIsNotNone(coord_publish.valid(doc(covers=["inspect"]), "gearuptofit.com", today))
