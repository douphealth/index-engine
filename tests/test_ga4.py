"""v3 R2: the read-only Google Analytics 4 adapter (engine/ga4.py), with a fake Google behind the real client code.

No network: GA4Client's session is replaced by a stand-in that answers like the Admin and Data APIs."""
import datetime as dt
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from engine import doctor, ga4, publish, store

G, M, P = "gearuptofit.com", "micegoneguide.com", "plantastichaven.com"
TODAY = dt.date(2026, 12, 3)
KEY_ID = "0123456789abcdef0123456789abcdef01234567"


class Response:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


def disabled(api="analyticsdata.googleapis.com"):
    return Response(403, {"error": {"code": 403, "status": "PERMISSION_DENIED",
                                    "message": f"Google Analytics Data API has not been used in project 123 ({KEY_ID})",
                                    "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo",
                                                 "reason": "SERVICE_DISABLED", "metadata": {"service": api}}]}})


def row(page, channel, sessions, key_events=0, transactions=0, purchase=0.0, total=0.0, host="www.gearuptofit.com"):
    return {"dimensionValues": [{"value": host}, {"value": page}, {"value": channel}],
            "metricValues": [{"value": str(v)} for v in (sessions, key_events, transactions, purchase, total)]}


class FakeGoogle:
    """Answers GA4Client's requests from tables; records every call. A value that is an Exception is raised."""

    def __init__(self, props, streams, details=None, reports=None, totals=None):
        self.props, self.streams, self.details = props, streams, details or {}
        self.reports, self.totals = reports or {}, totals or {}
        self.calls = []
        self.override = {}

    def request(self, method, url, **kw):
        self.calls.append((method, url.split("/v1beta/")[-1], kw.get("json")))
        path = url.split("/v1beta/")[-1]
        if path in self.override:
            got = self.override[path]
            if isinstance(got, list):
                got = got.pop(0)
            if isinstance(got, Exception):
                raise got
            return got
        if path == "accountSummaries":
            return Response(200, {"accountSummaries": [{"displayName": "Acc", "propertySummaries": [
                {"property": p, "displayName": n} for p, n in self.props.items()]}]})
        if path.endswith("/dataStreams"):
            prop = path[: -len("/dataStreams")]
            return Response(200, {"dataStreams": [{"type": "WEB_DATA_STREAM", "webStreamData": {"defaultUri": u}}
                                                  for u in self.streams.get(prop, [])]})
        if path.endswith(":runReport"):
            prop = path[: -len(":runReport")]
            body = kw["json"]
            if not body.get("dimensions"):
                return Response(200, {"rows": [{"metricValues": [{"value": str(v)} for v in self.totals.get(prop, (0, 0))]}],
                                      "rowCount": 1})
            got = self.reports.get(prop, [])
            if isinstance(got, Exception):
                raise got
            rows = got[body.get("offset", 0): body.get("offset", 0) + 2]          # two rows per page: paging is used
            return Response(200, {"rows": rows, "rowCount": len(got), "metadata": {"currencyCode": "USD"}})
        if path in self.details:
            d = self.details[path]
            return d if isinstance(d, Response) else Response(200, d)
        return Response(403, {"error": {"code": 403, "status": "PERMISSION_DENIED", "message": "no"}})


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ie-ga4-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.db = store.connect(self.tmp / "t.db")
        self.addCleanup(self.db.close)
        for site in (G, M, P):
            for path in ("/", "/x/", "/y/"):
                self.db.execute("INSERT INTO urls(url, site, kind) VALUES(?,?,'post')", (f"https://{site}{path}", site))
        self.db.commit()
        self.logs = []
        for target in ("engine.ga4.log", "engine.util.log"):
            p = patch(target, self.logs.append)
            p.start()
            self.addCleanup(p.stop)
        self.folder = self.tmp / "Index-Engine-Revenue"         # no override file unless a test writes one

    def client(self, google):
        c = ga4.GA4Client({"type": "service_account", "private_key_id": KEY_ID})
        c._session = google
        return c

    def standard(self, **kw):
        return FakeGoogle({"properties/1": "gearuptofit.com", "properties/2": "Mice", "properties/9": "Other"},
                          {"properties/1": ["https://www.gearuptofit.com"], "properties/2": ["https://micegoneguide.com/"],
                           "properties/9": ["https://ratetobuy.com"]},
                          {"properties/1": {"displayName": "gearuptofit.com", "currencyCode": "USD", "timeZone": "UTC"},
                           "properties/2": {"displayName": "Mice", "currencyCode": "EUR", "timeZone": "UTC"}}, **kw)

    def meta(self, site):
        return store.get_meta(self.db, site).get("ga4") or {}

    def pages(self, site):
        return {(r["url"], r["channel"]): dict(r) for r in self.db.execute("SELECT * FROM ga4_pages WHERE site=?", (site,))}


class Resolve(Base):
    def test_a_site_maps_to_the_property_streaming_its_host_without_www(self):
        google = self.standard()
        out = ga4.resolve(self.db, self.client(google), [G, M, P], folder=self.folder)
        self.assertEqual(out, {G: "ok", M: "ok", P: "no_property"})
        g = self.meta(G)
        self.assertEqual((g["property"], g["name"], g["currency"], g["state"]), ("properties/1", "gearuptofit.com", "USD", "ok"))
        self.assertTrue(g["at"])
        self.assertEqual(self.meta(M)["currency"], "EUR")
        self.assertIn("No Google Analytics property", self.meta(P)["why"])
        self.assertTrue(google.calls)
        self.assertTrue(all(method == "GET" for method, _, _ in google.calls), "the mapping only reads")

    def test_it_looks_again_only_after_a_week(self):
        google = self.standard()
        ga4.resolve(self.db, self.client(google), [G], folder=self.folder)
        n = len(google.calls)
        self.assertEqual(ga4.resolve(self.db, self.client(google), [G], folder=self.folder), {})
        self.assertEqual(len(google.calls), n, "no call within the week")

    def test_two_properties_on_one_host_are_ambiguous_and_nothing_is_stored(self):
        google = self.standard()
        google.props["properties/5"] = "Mice copy"
        google.streams["properties/5"] = ["https://www.micegoneguide.com"]
        google.reports = {"properties/2": [row("/x/", "Organic Search", 10)], "properties/5": [row("/x/", "Direct", 5)]}
        ga4.resolve(self.db, self.client(google), [M], folder=self.folder)
        m = self.meta(M)
        self.assertEqual((m["state"], m["property"]), ("ambiguous", None))
        self.assertIn("'Mice'", m["why"])
        self.assertIn("ga4_properties.json", m["why"])
        self.assertEqual(ga4.pull(self.db, self.client(google), [M], today=TODAY), {})
        self.assertEqual(self.pages(M), {})
        self.assertFalse([c for c in google.calls if c[1].endswith(":runReport")])
        gap = [g for g in publish.setup_gaps(M, store.get_meta(self.db, M)) if g["kind"] == "ga4"]
        self.assertEqual(len(gap), 1)
        self.assertIn("ga4_properties.json", gap[0]["fix"])

    def test_the_owner_file_wins(self):
        self.folder.mkdir()
        (self.folder / "ga4_properties.json").write_text(json.dumps({M: "properties/9", "www.gearuptofit.com": "properties/7",
                                                                     "example.org": "properties/1", P: "nope"}))
        google = self.standard()
        google.details["properties/9"] = {"displayName": "Other", "currencyCode": "GBP"}
        out = ga4.resolve(self.db, self.client(google), [G, M, P], folder=self.folder)
        self.assertEqual(self.meta(M)["property"], "properties/9", "the owner's choice over the stream match")
        self.assertEqual(self.meta(M)["currency"], "GBP")
        self.assertEqual(out[G], "no_access", "a property the service account cannot read")
        self.assertEqual(self.meta(G)["property"], "properties/7")
        self.assertEqual(out[P], "no_property", "an invalid entry is skipped")
        self.assertTrue(any("skipped an entry" in line for line in self.logs))

    def test_a_disabled_admin_api_is_api_disabled_for_every_site(self):
        google = self.standard()
        google.override["accountSummaries"] = disabled("analyticsadmin.googleapis.com")
        out = ga4.resolve(self.db, self.client(google), [G, M], folder=self.folder)
        self.assertEqual(out, {G: "api_disabled", M: "api_disabled"})
        self.assertIn("Admin API is switched off", self.meta(G)["why"])

    def test_a_passing_failure_keeps_the_mapping(self):
        google = self.standard()
        ga4.resolve(self.db, self.client(google), [G], folder=self.folder)
        google.override["accountSummaries"] = Response(500, {"error": {"code": 500, "status": "INTERNAL"}})
        with patch("engine.util.time.sleep"):
            out = ga4.resolve(self.db, self.client(google), [G, P], force=True, folder=self.folder)
        self.assertEqual(self.meta(G)["property"], "properties/1")
        self.assertEqual(self.meta(G)["state"], "ok")
        self.assertEqual(out, {P: "error"})
        self.assertIsNone(self.meta(P)["at"], "looked at again next run")


class Pull(Base):
    def setUp(self):
        super().setUp()
        self.google = self.standard(reports={"properties/1": [
            row("/x", "Organic Search", 10, 1, 1, 20.0, 25.0), row("/x/", "Organic Search", 5, 0, 1, 10.0, 10.0),
            row("/x/", "Direct", 7, 2, 0, 0.0, 0.0), row("(not set)", "Organic Search", 3), row("/gone/", "Referral", 4),
            row("/y/?utm=1", "Organic Search", 2), row("https://www.gearuptofit.com/y", "Paid Search", 1)]},
            totals={"properties/1": (35.0, 30.0)})
        ga4.resolve(self.db, self.client(self.google), [G, M, P], folder=self.folder)

    def test_landing_pages_alias_and_the_organic_and_all_split(self):
        out = ga4.pull(self.db, self.client(self.google), [G], today=TODAY)
        self.assertEqual(out, {G: "ok"})
        pages = self.pages(G)
        x_org, x_all = pages[(f"https://{G}/x/", "organic")], pages[(f"https://{G}/x/", "all")]
        self.assertEqual((x_org["sessions"], x_org["transactions"], x_org["total_revenue"]), (15, 2, 35.0))
        self.assertEqual((x_all["sessions"], x_all["key_events"]), (22, 3.0))
        self.assertEqual(pages[("", "organic")]["sessions"], 3, "(not set) goes to url ''")
        self.assertEqual(pages[("", "all")]["sessions"], 7, "(not set) and a page the engine does not list")
        self.assertEqual(pages[(f"https://{G}/y/", "all")]["sessions"], 3, "query string dropped, www. variant mapped")
        self.assertEqual(pages[(f"https://{G}/y/", "organic")]["sessions"], 2)
        self.assertEqual((x_org["start"], x_org["end"]), ("2026-09-03", "2026-12-01"), "90 days ending two days ago")
        body = next(c[2] for c in self.google.calls if c[1] == "properties/1:runReport" and c[2].get("dimensions"))
        self.assertEqual([d["name"] for d in body["dimensions"]], ["hostName", "landingPage", "sessionDefaultChannelGroup"])
        self.assertEqual([m["name"] for m in body["metrics"]],
                         ["sessions", "keyEvents", "transactions", "purchaseRevenue", "totalRevenue"])
        self.assertEqual(body["limit"], 100000)
        g = self.meta(G)
        self.assertTrue(g["revenue_tracked"])
        self.assertEqual(g["unmatched_share"], round(7 / 32, 3))
        self.assertEqual(sum(r["sessions"] for (u, ch), r in pages.items() if ch == "all"), 32, "site totals stay exact")

    def test_an_exception_mid_read_keeps_the_old_rows(self):
        ga4.pull(self.db, self.client(self.google), [G], today=TODAY)
        before = self.pages(G)
        self.google.override["properties/1:runReport"] = [
            Response(200, {"rows": [row("/x/", "Organic Search", 99)], "rowCount": 5})] + [ConnectionResetError("reset")] * 3
        with patch("engine.util.time.sleep"):
            out = ga4.pull(self.db, self.client(self.google), [G], today=TODAY)
        self.assertEqual(out, {G: "error"})
        self.assertEqual(self.pages(G), before)
        self.assertEqual(self.meta(G)["property"], "properties/1", "the mapping stays")

    def test_a_property_collecting_several_sites_is_read_once_and_split_by_host(self):
        google = FakeGoogle({"properties/1": "Both"}, {"properties/1": ["https://www.gearuptofit.com", "https://micegoneguide.com"]},
                            {"properties/1": {"displayName": "Both", "currencyCode": "USD", "timeZone": "UTC"}},
                            reports={"properties/1": [
                                row("/x/", "Organic Search", 10, 1, 1, 100.0, 100.0, host="micegoneguide.com"),
                                row("/x/", "Organic Search", 4, host="www.gearuptofit.com"),
                                row("/y/", "Direct", 3, host="gearuptofit.com"),
                                row("/x/", "Organic Search", 2, 0, 1, 50.0, 50.0, host="(not set)"),
                                row("/x/", "Organic Search", 1, host="micegoneguide-com.translate.goog")]},
                            totals={"properties/1": (150.0, 150.0)})
        self.assertEqual(ga4.resolve(self.db, self.client(google), [G, M], force=True, folder=self.folder),
                         {G: "ok", M: "ok"})
        self.assertEqual(ga4.pull(self.db, self.client(google), [G, M], today=TODAY), {G: "ok", M: "ok"})
        reports = [c for c in google.calls if c[1] == "properties/1:runReport" and c[2].get("dimensions")
                   and not c[2].get("offset")]
        self.assertEqual(len(reports), 1, "one report for the property, not one per site")
        m, g = self.pages(M), self.pages(G)
        self.assertEqual((m[(f"https://{M}/x/", "organic")]["sessions"], m[(f"https://{M}/x/", "organic")]["total_revenue"]),
                         (10, 100.0))
        self.assertEqual(sum(r["total_revenue"] for r in g.values()), 0.0, "the other site's revenue is never credited here")
        self.assertEqual(g[(f"https://{G}/x/", "organic")]["sessions"], 4)
        self.assertEqual(g[(f"https://{G}/y/", "all")]["sessions"], 3)
        for pages in (m, g):
            self.assertEqual(sum(r["sessions"] for (u, ch), r in pages.items() if ch == "all" and u == ""), 0,
                             "a host a shared property cannot place counts for no site")

    def test_a_single_site_property_keeps_its_unplaced_hosts_but_not_another_sites(self):
        self.google.reports["properties/1"] += [row("/x/", "Organic Search", 6, host="(not set)"),
                                                row("/x/", "Organic Search", 9, 0, 1, 70.0, 70.0, host="micegoneguide.com")]
        ga4.pull(self.db, self.client(self.google), [G], today=TODAY)
        pages = self.pages(G)
        self.assertEqual(pages[(f"https://{G}/x/", "organic")]["sessions"], 15 + 6)
        self.assertEqual(pages[(f"https://{G}/x/", "organic")]["total_revenue"], 35.0)
        self.assertEqual(sum(r["sessions"] for (u, ch), r in pages.items() if ch == "all"), 32 + 6)

    def test_no_revenue_in_365_days_is_not_tracked(self):
        self.google.totals = {"properties/1": (0, 0)}
        ga4.pull(self.db, self.client(self.google), [G], today=TODAY)
        self.assertIs(self.meta(G)["revenue_tracked"], False)
        self.assertEqual(self.meta(G)["state"], "ok", "not tracked is not an error")

    def test_service_disabled_is_api_disabled_with_a_setup_gap(self):
        self.google.override["properties/1:runReport"] = disabled()
        out = ga4.pull(self.db, self.client(self.google), [G, M], today=TODAY)
        self.assertEqual(out, {G: "api_disabled", M: "api_disabled"})
        reports = [c for c in self.google.calls if c[1].endswith(":runReport")]
        self.assertEqual(len(reports), 1, "a project-wide switch is asked once per run")
        g = self.meta(G)
        self.assertEqual((g["state"], g["property"]), ("api_disabled", "properties/1"))
        self.assertIn("Data API is switched off", g["why"])
        self.assertIn("SERVICE_DISABLED", g["why"])
        gaps = [x for x in publish.setup_gaps(G, store.get_meta(self.db, G)) if x["kind"] == "ga4"]
        self.assertEqual(len(gaps), 1)
        self.assertEqual(gaps[0]["status"], "failed")
        self.assertIn("Enable the Google Analytics Data API", gaps[0]["fix"])
        # Switched on again: the next run reads it and the state is ok.
        del self.google.override["properties/1:runReport"]
        self.assertEqual(ga4.pull(self.db, self.client(self.google), [G], today=TODAY), {G: "ok"})
        self.assertFalse([x for x in publish.setup_gaps(G, store.get_meta(self.db, G)) if x["kind"] == "ga4"])

    def test_nothing_secret_reaches_the_logs(self):
        self.google.override["properties/1:runReport"] = disabled()
        ga4.pull(self.db, self.client(self.google), [G], today=TODAY)
        cred = self.tmp / "creds.txt"
        cred.write_text(json.dumps({"type": "service_account", "private_key_id": KEY_ID,
                                    "private_key": "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----\n",
                                    "client_email": "e@x.iam.gserviceaccount.com"}))
        c = ga4.client(cred)
        self.assertIsInstance(c, ga4.GA4Client)
        c._session = FakeGoogle({}, {})
        c._session.override["accountSummaries"] = RuntimeError(f"token refresh failed for key {KEY_ID}")
        ga4.resolve(self.db, c, [P], force=True, folder=self.folder)
        text = "\n".join(map(str, self.logs)) + json.dumps(self.meta(P)) + json.dumps(self.meta(G))
        self.assertTrue(self.logs)
        self.assertNotIn(KEY_ID, text)
        self.assertNotIn("has not been used in project", text, "no response body")

    def test_no_credential_file_is_no_client(self):
        self.assertIsNone(ga4.client(self.tmp / "missing.txt"))


class Budget(Base):
    """Google Analytics gets a total time per run (resolve and pull together): a slow API never holds the daily run, and
    what it could not read keeps its last state and data."""

    def slow(self, google, step):
        clock = [1000.0]
        real = google.request

        def request(method, url, **kw):
            clock[0] += step                      # every answer takes `step` seconds
            return real(method, url, **kw)
        google.request = request
        p = patch("engine.ga4.time.monotonic", lambda: clock[0])
        p.start()
        self.addCleanup(p.stop)

    def test_calls_have_short_timeouts_and_one_retry(self):
        google = self.standard()
        seen = []
        real = google.request
        google.request = lambda method, url, **kw: (seen.append(kw.get("timeout")), real(method, url, **kw))[1]
        ga4.resolve(self.db, self.client(google), [G], folder=self.folder)
        google.reports = {"properties/1": [row("/x/", "Organic Search", 3)]}
        google.override["properties/1:runReport"] = [ConnectionResetError("reset")] * 3
        with patch("engine.util.time.sleep"):
            self.assertEqual(ga4.pull(self.db, self.client(google), [G], today=TODAY), {G: "error"})
        self.assertTrue(seen)
        self.assertTrue(all(t == (15, 60) for t in seen), set(seen))
        self.assertEqual(len(google.override["properties/1:runReport"]), 1, "one retry, not two")

    def test_pull_stops_at_the_budget_and_leaves_the_state_as_it_was(self):
        google = self.standard(reports={"properties/1": [row("/x/", "Organic Search", 3)],
                                        "properties/2": [row("/x/", "Organic Search", 4, host="micegoneguide.com")]},
                               totals={"properties/1": (1.0, 1.0), "properties/2": (0, 0)})
        ga4.resolve(self.db, self.client(google), [G, M], folder=self.folder)
        ga4.pull(self.db, self.client(google), [G, M], today=TODAY)
        before = {s: (self.meta(s), self.pages(s)) for s in (G, M)}
        self.slow(google, ga4.BUDGET_S + 1)                     # the first answer uses up the whole budget
        google.reports["properties/1"] = [row("/x/", "Organic Search", 99), row("/y/", "Direct", 1), row("/", "Direct", 1)]
        out = ga4.pull(self.db, self.client(google), [G, M], today=TODAY)
        self.assertEqual(out, {})
        self.assertEqual({s: (self.meta(s), self.pages(s)) for s in (G, M)}, before)
        lines = [line for line in self.logs if "ran out" in line]
        self.assertEqual(len(lines), 1, self.logs)
        self.assertIn("2 sites keep their last", lines[0])

    def test_resolve_stops_at_the_budget_and_leaves_the_mapping_as_it_was(self):
        google = self.standard()
        self.slow(google, ga4.BUDGET_S + 1)
        out = ga4.resolve(self.db, self.client(google), [G, M, P], folder=self.folder)
        self.assertEqual(out, {})
        self.assertEqual({s: self.meta(s) for s in (G, M, P)}, {G: {}, M: {}, P: {}}, "nothing saved: looked up next run")
        self.assertEqual(len([line for line in self.logs if "ran out" in line]), 1, self.logs)


class Doctor(Base):
    def test_the_connection_check_has_a_ga4_column_with_a_fix(self):
        self.assertIn("ga4", doctor.SITE_COLUMNS)
        metas = {G: {"ga4": {"state": "ok", "property": "properties/1"}},
                 M: {"ga4": {"state": "api_disabled", "why": "The Google Analytics Data API is switched off"}},
                 P: {}}
        rows = {s: doctor._site_row(s, metas[s], {}, [], [], {"analytics": None, "dns": None},
                                    {"google": {"status": "ok"}, "bing": {"status": "ok"},
                                     "cloudflare_analytics": {"status": "missing", "fix": "x"},
                                     "cloudflare_dns": {"status": "missing", "fix": "x"}}) for s in metas}
        self.assertEqual(rows[G]["ga4"], "ok")
        self.assertNotIn("ga4", rows[G]["fix"])
        self.assertEqual(rows[M]["ga4"], "api_disabled")
        self.assertIn("Enable the Google Analytics Data API", rows[M]["fix"]["ga4"])
        self.assertIn("switched off", rows[M]["detail"]["ga4"])
        self.assertEqual(rows[P]["ga4"], "unverified")
        self.assertTrue(rows[P]["fix"]["ga4"])

    def test_the_printed_report_has_a_heading_for_every_column(self):
        import contextlib
        import io
        row = {"site": G, **{c: f"v-{c}" for c in doctor.SITE_COLUMNS}, "fix": {}}
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            doctor.print_report({"sources": {}, "sites": [row], "took_s": None})
        lines = buf.getvalue().splitlines()
        head = next(i for i, line in enumerate(lines) if line.startswith("site |"))
        self.assertEqual(len(lines[head].split(" | ")), len(lines[head + 1].split(" | ")), lines)
        self.assertEqual(lines[head].split(" | ")[-1], "Google Analytics")
        self.assertEqual(lines[head + 1].split(" | ")[-1], "v-ga4")


if __name__ == "__main__":
    unittest.main()
