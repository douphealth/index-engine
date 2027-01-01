# -*- coding: utf-8 -*-
"""tools/coord_publish.py: the coord-publish workflow's copy step. Reproduces the 2026-12-12 failure (unconfigured
secrets ended in `git add data/coord` on a folder that did not exist) and checks validation, freshness, failure
signalling and that what it writes is what this engine's own sibling reader (portfolio_coord.parse) accepts."""
import datetime as dt
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import coord_publish  # noqa: E402

from engine import portfolio_coord  # noqa: E402

TODAY = dt.date(2026, 12, 13)


def doc(domain="gearuptofit.com", updated="2026-12-13", claims=None, **kw):
    d = {"schema": "portfolio-coord/1", "repo": "douphealth/index-engine", "domain": domain, "updated": updated,
         "keep_days": 30, "acts": ["bing", "edit", "indexnow", "inspect"], "covers": ["bing", "edit", "indexnow", "inspect"],
         "usage": {"inspect": {"2026-12-13": 3}},
         "claims": claims if claims is not None else [{"kind": "inspect", "url": f"https://{domain}/a/", "day": "2026-12-13"}]}
    d.update(kw)
    return d


class Resp:
    def __init__(self, status, body):
        self.status_code, self.text = status, body if isinstance(body, str) else json.dumps(body)

    def json(self):
        return json.loads(self.text)

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            e = requests.HTTPError(f"HTTP {self.status_code}")
            e.response = self
            raise e


class Session:
    def __init__(self, listing, docs):
        self.listing, self.docs, self.headers = listing, docs, {}

    def get(self, url, params=None, timeout=None):
        if params is None:
            return self.listing if isinstance(self.listing, Resp) else Resp(200, {"domains": self.listing})
        got = self.docs.get(params["domain"])
        return got if isinstance(got, Resp) else Resp(200, got) if got is not None else Resp(404, "{}")


ENV = {"DASHBOARD_URL": "https://dash.example", "ENGINE_TOKEN": "t"}


class CoordPublishTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name) / "data" / "coord"          # does not exist yet, as on a fresh checkout
        self.gh = Path(self.tmp.name) / "gh-output"
        self.addCleanup(self.tmp.cleanup)

    def outputs(self):
        return dict(line.split("=", 1) for line in self.gh.read_text().split()) if self.gh.exists() else {}

    def run_main(self, env, session=None):
        with mock.patch.dict(os.environ, {**env, "GITHUB_OUTPUT": str(self.gh)}, clear=False):
            for k in ("DASHBOARD_URL", "ENGINE_TOKEN"):
                if k not in env:
                    os.environ.pop(k, None)
            return coord_publish.main(str(self.out), today=TODAY, session=session)

    def test_unconfigured_is_a_green_no_op_that_tells_the_workflow_not_to_commit(self):
        self.assertEqual(self.run_main({}), 0)
        self.assertEqual(self.outputs(), {"status": "unconfigured", "changed": "0"})
        self.assertFalse(self.out.exists())          # the commit step is skipped: no `git add` on a missing folder

    def test_one_secret_without_the_other_is_a_failure(self):
        for env in ({"DASHBOARD_URL": "https://dash.example"}, {"ENGINE_TOKEN": "t"}):
            self.gh.unlink(missing_ok=True)
            self.assertEqual(self.run_main(env), 1)
            self.assertEqual(self.outputs(), {"status": "failed", "changed": "0"})

    def test_valid_documents_are_written_and_read_back_by_the_sibling_parser(self):
        s = Session(["gearuptofit.com"], {"gearuptofit.com": doc()})
        self.assertEqual(self.run_main(ENV, s), 0)
        self.assertEqual(self.outputs(), {"status": "ok", "changed": "1"})
        text = (self.out / "gearuptofit.com.json").read_text()
        with mock.patch.object(portfolio_coord.dt, "datetime", wraps=dt.datetime) as d:
            d.now.return_value = dt.datetime(2026, 12, 13, tzinfo=dt.timezone.utc)
            parsed = portfolio_coord.parse(text, "douphealth/index-engine", "gearuptofit.com")
        self.assertEqual(parsed["inspect"], {"https://gearuptofit.com/a/": "2026-12-13"})
        # unchanged on the next run: nothing to commit
        self.gh.unlink()
        self.assertEqual(self.run_main(ENV, s), 0)
        self.assertEqual(self.outputs()["changed"], "0")

    def test_stale_future_and_malformed_documents_keep_the_previous_file(self):
        self.out.mkdir(parents=True)
        (self.out / "gearuptofit.com.json").write_text("previous")
        bad = {
            "gearuptofit.com": doc(updated="2026-12-01"),                                     # stale
            "plantastichaven.com": doc("plantastichaven.com", updated="2027-01-01"),          # future
            "mysticaldigits.com": doc("mysticaldigits.com", updated=None),                    # missing
            "frenchyfab.com": doc("frenchyfab.com", claims=[{"kind": "inspect", "url": "https://frenchyfab.com/a/",
                                                            "day": "2030-01-01"}]),          # claim in the future
            "micegoneguide.com": doc("micegoneguide.com", usage={"inspect": {"2026-12-13": "3"}}),
            "openclaw-skillshub.com": doc("openclaw-skillshub.com", claims=[{"kind": "inspect", "url": "https://evil.com/",
                                                                             "day": "2026-12-13"}]),
        }
        s = Session(list(bad) + ["gearuptogrow.com"], {**bad, "gearuptogrow.com": doc("gearuptogrow.com")})
        self.assertEqual(self.run_main(ENV, s), 0)
        self.assertEqual(self.outputs(), {"status": "partial", "changed": "1"})
        self.assertEqual((self.out / "gearuptofit.com.json").read_text(), "previous")
        self.assertEqual(sorted(p.name for p in self.out.glob("*.json")), ["gearuptofit.com.json", "gearuptogrow.com.json"])

    def test_a_dashboard_that_refuses_or_publishes_nothing_valid_fails_the_run(self):
        self.assertEqual(self.run_main(ENV, Session(Resp(401, "{}"), {})), 1)
        self.assertEqual(self.outputs()["status"], "failed")
        self.gh.unlink()
        self.assertEqual(self.run_main(ENV, Session(["gearuptofit.com"], {"gearuptofit.com": Resp(500, "x")})), 1)
        self.assertEqual(self.outputs()["status"], "failed")

    def test_an_empty_listing_is_explicitly_incomplete_and_writes_nothing(self):
        self.assertEqual(self.run_main(ENV, Session([], {})), 0)
        self.assertEqual(self.outputs(), {"status": "empty", "changed": "0"})

    def test_plain_http_dashboard_is_refused(self):
        self.assertEqual(self.run_main({"DASHBOARD_URL": "http://dash.example", "ENGINE_TOKEN": "t"}), 1)

    def test_the_workflow_skips_the_commit_unless_files_changed(self):
        wf = (ROOT / ".github" / "workflows" / "coord-publish.yml").read_text()
        self.assertIn("id: copy", wf)
        self.assertIn("if: steps.copy.outputs.status != 'ok' && steps.copy.outputs.status != 'unconfigured'\n", wf)
        self.assertIn("if: steps.copy.outputs.changed != '' && steps.copy.outputs.changed != '0'", wf)


if __name__ == "__main__":
    unittest.main()
