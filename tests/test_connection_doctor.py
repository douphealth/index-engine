"""Read-only diagnostics should be useful even with absent credentials, give a fix for everything that is not ok,
and finish within the time the daily run can spare."""
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from engine import config, doctor

WP_SITE = "frenchyfab.com"


class StubWP:
    """WPClient stand-in: the login result per site, optionally slow."""
    results = {}
    delay = 0
    gate = None

    def __init__(self, site):
        if StubWP.gate is not None and site == WP_SITE:
            StubWP.gate.wait(10)
        time.sleep(StubWP.delay)
        self.site = site
        self.ok, self.unreachable = StubWP.results.get(site, (True, False))


class FakeHTTP:
    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def get(self, url, headers=None, params=None, timeout=None):
        self.calls.append((url, (params or {}).get("page")))
        status, body = self.pages(url, params or {})

        class R:
            status_code = status

            def json(self):
                return body
        return R()


def offline_patches(stack, metas=None, folder=None):
    """No credentials, no token files, no database: nothing here may reach a real service or file."""
    stack.enter_context(patch("engine.doctor.load_credentials", return_value=(None, [])))
    stack.enter_context(patch("engine.doctor.read_meta", return_value=metas or {}))
    stack.enter_context(patch("engine.doctor.cf_tokens", return_value=[]))
    stack.enter_context(patch("engine.doctor.wp.WPClient", StubWP))
    stack.enter_context(patch("engine.doctor.credentials_dir", return_value=folder))
    stack.enter_context(patch("engine.doctor._indexnow", return_value=True))
    # wp.site_dir scans (_scan_dir) config.PORTFOLIO (the repo's parent folder) for a site without a known folder: about 1 s per
    # such site on the PC, which made the timing test below fail there once that folder grew (10 Dec 2026).
    stack.enter_context(patch("engine.doctor.wp._scan_dir", return_value=None))


class DoctorTests(unittest.TestCase):
    def setUp(self):
        StubWP.results, StubWP.delay, StubWP.gate = {}, 0, None
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name) / "04-frenchyfab"
        self.folder.mkdir()
        (self.folder / "credentials.txt").write_text("placeholder", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def collect(self, metas=None, folder="default", **kw):
        from contextlib import ExitStack
        kw.setdefault("check_pc", False)
        with ExitStack() as stack:
            offline_patches(stack, metas, self.folder if folder == "default" else folder)
            return doctor.collect(**kw)

    def test_offline_mode_never_calls_external_auth(self):
        with patch("engine.doctor.load_credentials", return_value=(None, [])), \
             patch("engine.doctor.read_meta", return_value={}), \
             patch("engine.doctor.config.CRED_FILE") as credential_path, \
             patch("engine.doctor.config.CF_TOKEN_FILE") as cf_token_path, \
             patch("engine.doctor.google.GSCClient") as gsc_client, \
             patch("engine.doctor.bing.BingClient") as bing_client, \
             patch("engine.doctor.wp.WPClient") as wp_client, \
             patch("engine.doctor.cf_zones") as zones:
            credential_path.is_file.return_value = False
            cf_token_path.is_file.return_value = False
            result = doctor.collect(online=False, check_indexnow=False, check_pc=False)
            self.assertEqual(result["sources"]["google"]["status"], "missing")
            self.assertEqual(result["sources"]["bing"]["status"], "missing")
            self.assertEqual(result["sources"]["credential_file"]["status"], "missing")
            self.assertEqual(len(result["sites"]), len(config.SITES))
            gsc_client.assert_not_called()
            bing_client.assert_not_called()
            wp_client.assert_not_called()
            zones.assert_not_called()
            self.assertFalse(any("private_key" in str(item) for item in result["sites"]))

    def test_no_dashboard_reports_a_configured_token_as_not_checked(self):
        """30 Nov 2026: 'doctor --no-dashboard' said the Worker URL and engine token were missing while every tick
        uploaded fine: the check had simply not been given the dashboard."""
        from contextlib import ExitStack
        import io
        engine_meta = {"__engine__": {"last_upload_ok_at": "2026-11-30T21:16:30+00:00"}}
        for configured, status in ((object(), "configured"), (None, "missing")):
            with self.subTest(configured=bool(configured)), ExitStack() as stack:
                offline_patches(stack, engine_meta, self.folder)
                stack.enter_context(patch("engine.doctor.Dashboard.from_config", return_value=configured))
                stack.enter_context(patch("engine.doctor.pc_info", return_value=doctor.item("ok", "fine")))
                stack.enter_context(patch("sys.stdout", io.StringIO()))
                report = doctor.run(online=True, publish=False)
                token = report["sources"]["dashboard_engine_token"]
                self.assertEqual(token["status"], status)
                self.assertFalse(report["uploaded"])
                if configured:
                    self.assertIn("not checked", token["detail"])
                    self.assertIn("last complete upload reached it 2026-11-30 21:16 UTC", token["detail"])
                    self.assertNotIn("fix", token)

    def test_property_matching_requires_verified_permission(self):
        self.assertIsNone(doctor.matched_property("example.com", [
            {"siteUrl": "sc-domain:example.com", "permissionLevel": "siteUnverifiedUser"}]))
        self.assertEqual(doctor.matched_property("example.com", [
            {"siteUrl": "sc-domain:example.com", "permissionLevel": "siteFullUser"}]),
            "sc-domain:example.com")

    def test_bing_matching_never_falls_back_to_substring_domains(self):
        self.assertIsNone(doctor.matched_bing("example.com", [{"Url": "https://notexample.com/"}]))
        self.assertEqual(doctor.matched_bing("example.com", [
            {"Url": "https://www.example.com/", "IsVerified": True}]), "https://www.example.com/")

    # ---- WordPress: the real read-only login

    def test_a_refused_wordpress_login_is_login_failed_with_its_fix(self):
        StubWP.results = {WP_SITE: (False, False)}
        row = self.site_row(self.collect(), WP_SITE)
        self.assertEqual(row["wordpress"], "login_failed")
        self.assertIn("refused", row["detail"]["wordpress"])
        self.assertIn("Application Passwords", row["fix"]["wordpress"])
        self.assertIn(str(self.folder / "credentials.txt"), row["fix"]["wordpress"])

    def test_a_working_login_is_login_ok_without_a_fix(self):
        row = self.site_row(self.collect(), WP_SITE)
        self.assertEqual(row["wordpress"], "login_ok")
        self.assertNotIn("wordpress", row["fix"])

    def test_an_unreachable_site_is_not_blamed_on_the_password(self):
        StubWP.results = {WP_SITE: (False, True)}
        row = self.site_row(self.collect(), WP_SITE)
        self.assertEqual((row["wordpress"], row["detail"]["wordpress"]), ("login_failed", "WordPress did not answer"))
        self.assertNotIn("Application Passwords", row["fix"]["wordpress"])

    def test_no_credentials_folder_names_the_exact_path(self):
        row = self.site_row(self.collect(folder=None), "outdoormisting.com")
        self.assertEqual(row["wordpress"], "no_credentials_folder")
        expected = str(config.PORTFOLIO / "outdoormisting.com" / "credentials.txt")     # bound to that domain only (SEC-1)
        self.assertIn(expected, row["detail"]["wordpress"])
        self.assertIn(expected, row["fix"]["wordpress"])

    def test_a_site_that_is_not_wordpress_is_not_applicable(self):
        row = self.site_row(self.collect(), "tenderatlas.shop")
        self.assertEqual(row["wordpress"], "not_applicable")

    # ---- Cloudflare tokens: zone lists only

    def test_cloudflare_tokens_and_zone_coverage_per_site(self):
        zones = {"tok-good-123": ["frenchyfab.com", "tenderatlas.shop"], "tok-dead-456": None}
        metas = {"tenderatlas.shop": {"gsc_property": "sc-domain:tenderatlas.shop", "bing_site": "https://tenderatlas.shop/"},
                 "stopthat.shop": {"gsc_property": "sc-domain:stopthat.shop", "bing_site": "https://stopthat.shop/"}}
        tokens = {"analytics": ["tok-good-123", "tok-dead-456"], "dns": ["tok-good-123"]}
        with patch("engine.doctor.cf_tokens", side_effect=lambda kind: tokens[kind]), \
             patch("engine.doctor.cf_zones", side_effect=lambda tok, http=None: zones[tok]), \
             patch("engine.doctor.cf_verify", return_value=False), \
             patch("engine.doctor.load_credentials", return_value=(None, [])), \
             patch("engine.doctor.read_meta", return_value=metas), \
             patch("engine.doctor.wp.WPClient", StubWP), \
             patch("engine.doctor.credentials_dir", return_value=self.folder):
            report = doctor.collect(check_indexnow=False, check_pc=False)
        analytics, dns = report["sources"]["cloudflare_analytics"], report["sources"]["cloudflare_dns"]
        self.assertEqual(analytics["status"], "attention")
        self.assertIn("1 of 2 token(s) work", analytics["detail"])
        self.assertIn("1 expired or revoked", analytics["detail"])
        self.assertTrue(analytics["fix"])
        self.assertEqual(dns["status"], "ok")
        self.assertNotIn("fix", dns)
        self.assertEqual(self.site_row(report, WP_SITE)["cf_analytics"], "ok")
        self.assertEqual(self.site_row(report, "stopthat.shop")["cf_analytics"], "missing")
        self.assertIn("analytics token", self.site_row(report, "stopthat.shop")["fix"]["cf_analytics"])
        self.assertEqual(self.site_row(report, "stopthat.shop")["cf_dns"], "not_needed")     # has Google and Bing
        self.assertEqual(self.site_row(report, "signalroom.store")["cf_dns"], "missing")
        self.assertNotIn("tok-", json.dumps(report))                                        # no token value

    def test_cf_zones_reads_every_page_and_reports_a_refusal(self):
        def pages(url, params):
            return 200, {"result": [{"name": f"z{params['page']}.com"}], "result_info": {"total_pages": 2}}
        http = FakeHTTP(pages)
        self.assertEqual(doctor.cf_zones("tok", http), ["z1.com", "z2.com"])
        self.assertIsNone(doctor.cf_zones("tok", FakeHTTP(lambda url, params: (403, {"success": False}))))
        self.assertTrue(all("/zones" in url for url, _ in http.calls))

    def test_zone_matching_uses_the_longest_zone(self):
        self.assertEqual(doctor.zone_of("blog.example.com", {"example.com", "blog.example.com"}), "blog.example.com")
        self.assertIsNone(doctor.zone_of("notexample.com", {"example.com"}))

    # ---- onboarding, fixes for everything, cache purge evidence

    def test_onboarding_state_is_reported_per_site(self):
        metas = {"stopthat.shop": {"onboarding": {"google": {"state": "missing", "note": "no Cloudflare token can write DNS",
                                                             "at": "2026-11-30T10:00:00Z"}}}}
        row = self.site_row(self.collect(metas=metas), "stopthat.shop")
        self.assertEqual(row["onboarding"]["google"]["state"], "missing")
        self.assertIn("no Cloudflare token can write DNS", row["detail"]["google"])

    def test_every_status_that_is_not_ok_carries_a_fix(self):
        StubWP.results = {WP_SITE: (False, False)}
        report = self.collect(folder=None, metas={"frenchyfab.com": {"cf_purge_denied": {"why": "not permitted (add Cache Purge)"}}})
        for name, info in report["sources"].items():
            if info["status"] not in doctor.FINE:
                self.assertTrue(info.get("fix"), name)
        for row in report["sites"]:
            for col in doctor.SITE_COLUMNS:
                if row[col] not in doctor.FINE:
                    self.assertTrue(row["fix"].get(col), (row["site"], col, row[col]))

    def test_cache_purge_refusals_are_counted_from_the_engine_record(self):
        metas = {s: {"cf_purge_denied": {"why": "not permitted (add Cache Purge to the app token)"}} for s in ("a.com", "b.com")}
        with patch("engine.doctor.config.CF_TOKEN_FILE") as token_file:
            token_file.is_file.return_value = True
            report = self.collect(metas=metas)
        purge = report["sources"]["cloudflare_cache_purge"]
        self.assertEqual((purge["status"], purge["sites"]), ("missing", ["a.com", "b.com"]))
        self.assertIn("Cache Purge", purge["fix"])

    # ---- time budget

    def test_the_checks_run_side_by_side(self):
        from contextlib import ExitStack
        StubWP.delay = 0.3
        started = time.monotonic()
        with ExitStack() as stack:
            offline_patches(stack, None, self.folder)
            stack.enter_context(patch("engine.doctor._indexnow", side_effect=lambda s: time.sleep(0.1) or True))
            report = doctor.collect(check_pc=False)
        took = time.monotonic() - started
        one_by_one = 0.3 * 9 + 0.1 * len(config.SITES)
        self.assertLess(took, one_by_one / 2)
        self.assertEqual(self.site_row(report, "tenderatlas.shop")["indexnow"], "ok")
        self.assertIsNotNone(report["took_s"])

    def test_a_check_that_hangs_is_cut_off_at_the_deadline(self):
        StubWP.gate = threading.Event()
        try:
            with patch.object(doctor, "DEADLINE", 0.5):
                started = time.monotonic()
                report = self.collect()
                took = time.monotonic() - started
        finally:
            StubWP.gate.set()
        self.assertLess(took, 3)
        row = self.site_row(report, WP_SITE)
        self.assertEqual(row["wordpress"], "unverified")
        self.assertEqual(row["detail"]["wordpress"], doctor.TIMED_OUT)
        self.assertTrue(row["fix"]["wordpress"])
        self.assertEqual(self.site_row(report, "mysticaldigits.com")["wordpress"], "login_ok")

    @staticmethod
    def site_row(report, site):
        return next(r for r in report["sites"] if r["site"] == site)


class PCTests(unittest.TestCase):
    SAMPLE = {"boot_at": "2026-11-30T06:58:45.0000000Z", "unexpected_shutdowns_7d": 2, "task_found": True,
              "task_execute": "C:\\Python312\\python.exe", "task_logon": "Interactive"}

    def runner_for(self, payload, calls=None):
        def run(cmd, **kw):
            if calls is not None:
                calls.append((cmd, kw))

            class R:
                returncode = 0
                stdout = json.dumps(payload) if not isinstance(payload, str) else payload
                stderr = ""
            return R()
        return run

    def test_power_losses_and_an_interactive_task_need_attention(self):
        calls = []
        row = doctor.pc_info(runner=self.runner_for(self.SAMPLE, calls), platform="win32")
        self.assertEqual(row["status"], "attention")
        self.assertEqual((row["unexpected_shutdowns_7d"], row["task_action"], row["task_logon"]), (2, "python.exe", "Interactive"))
        self.assertEqual(row["boot_at"], self.SAMPLE["boot_at"])
        self.assertIn("2 unexpected shutdowns in 7 days", row["detail"])
        for words in ("Restore on AC", "Power On", "UPS", "run_hidden", "S4U"):
            self.assertIn(words, row["fix"])
        cmd = calls[0][0]
        self.assertEqual(cmd[:2], ["powershell", "-NoProfile"])
        self.assertIn("Get-WinEvent", cmd[-1])
        self.assertIn("Id=6008", cmd[-1])
        self.assertNotIn("Set-", cmd[-1])                                    # the script itself only reads

    def test_a_hidden_s4u_task_on_a_steady_pc_is_ok(self):
        sample = dict(self.SAMPLE, unexpected_shutdowns_7d=0, task_execute="C:\\Python312\\pythonw.exe", task_logon="S4U")
        row = doctor.pc_info(runner=self.runner_for(sample), platform="win32")
        self.assertEqual(row["status"], "ok")
        self.assertNotIn("fix", row)

    def test_a_missing_task_is_missing(self):
        row = doctor.pc_info(runner=self.runner_for(dict(self.SAMPLE, task_found=False, task_execute=None)), platform="win32")
        self.assertEqual((row["status"], row["task_action"]), ("missing", "unknown"))
        self.assertIn("README", row["fix"])

    def test_off_windows_it_fails_soft_without_running_anything(self):
        calls = []
        row = doctor.pc_info(runner=self.runner_for(self.SAMPLE, calls), platform="linux")
        self.assertEqual(row["status"], "unverified")
        self.assertEqual(calls, [])

    def test_the_fix_says_why_the_task_still_starts_python(self):
        """Since 30 Nov 2026 run_hidden is on unless turned off, so 'turn it on' is only the fix when it was turned off."""
        cases = (({}, "on unless it is turned off"),
                 ({"__dashboard__": {"settings": {"run_hidden": False}}}, "is turned off in the dashboard Settings"),
                 ({"__engine__": {"task_reverted_at": "2026-11-30T21:00:00+00:00"}}, "switched the task back to python.exe on 2026-11-30 21:00 UTC"),
                 ({"__engine__": {"task_action_missing": "C:\\Python312"}}, "no pythonw.exe next to the engine's python.exe (C:\\Python312)"),
                 ({"__engine__": {"task_action_failed_at": "2026-11-30T21:00:00+00:00"}}, "failed its start test at 2026-11-30 21:00"))
        for metas, words in cases:
            with self.subTest(metas=metas):
                row = doctor.pc_info(runner=self.runner_for(self.SAMPLE), platform="win32", metas=metas)
                self.assertIn(words, row["fix"])
                self.assertIn("run_hidden", row["fix"])
        sample = dict(self.SAMPLE, task_execute="C:\\Python312\\pythonw.exe")
        row = doctor.pc_info(runner=self.runner_for(sample), platform="win32", metas={})
        self.assertNotIn("run_hidden", row["fix"], "a hidden task needs no such advice")

    def test_a_broken_answer_is_unverified(self):
        def boom(cmd, **kw):
            raise OSError("powershell not found")
        self.assertEqual(doctor.pc_info(runner=boom, platform="win32")["status"], "unverified")
        self.assertEqual(doctor.pc_info(runner=self.runner_for("not json"), platform="win32")["status"], "unverified")


if __name__ == "__main__":
    unittest.main()
