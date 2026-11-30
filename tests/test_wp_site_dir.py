"""A WordPress site added from the dashboard gets its credentials folder without a code change (engine/wp.py site_dir).

Before: the folder of each site's credentials.txt was a constant (wp.SITE_DIRS, 8 sites), so a new WordPress site could
never get links, cleanups or prunes. Now: SITE_DIRS, then the PC-local wp_sites.json, then a PORTFOLIO folder whose name
ends with the site's name (09-newsite for newsite.com)."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from engine import config, wp


class SiteDir(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="portfolio-"))
        for name, value in (("PORTFOLIO", self.root), ("WP_SITES_FILE", self.root / "app" / "wp_sites.json")):
            p = patch.object(config, name, value)
            p.start()
            self.addCleanup(p.stop)

    def folder(self, name, creds=True, site=None):
        d = self.root / name
        d.mkdir(parents=True, exist_ok=True)
        if creds:
            (d / "credentials.txt").write_text((f"site: https://{site}/\n" if site else "") + "user: tester\n",
                                               encoding="utf-8")
        return d

    def test_a_numbered_folder_named_after_the_site_is_found(self):
        self.folder("09-newsite", site="newsite.com")
        self.assertEqual(wp.site_dir("newsite.com"), "09-newsite")
        self.assertEqual(wp.site_dir("www.newsite.com"), "09-newsite")
        self.assertEqual(wp.wp_sites(["newsite.com", "other.com"]), ["newsite.com"])

    def test_a_folder_named_after_the_whole_domain_is_found(self):
        self.folder("10-imagealchemy.app")
        self.assertEqual(wp.site_dir("imagealchemy.app"), "10-imagealchemy.app")

    def test_a_folder_without_credentials_or_with_another_name_is_not(self):
        self.folder("09-newsite", creds=False)
        self.folder("09-mynewsitex")
        self.assertIsNone(wp.site_dir("newsite.com"))
        self.assertEqual(wp.wp_sites(["newsite.com"]), [])

    def test_two_matching_folders_are_never_guessed_between(self):
        self.folder("09-newsite", site="newsite.com")
        self.folder("12-newsite.com")
        self.assertIsNone(wp.site_dir("newsite.com"))

    def test_a_folder_named_after_the_first_label_only_is_never_guessed(self):
        """SEC-1: 'newsite' could be newsite.com, newsite.co or newsite.attacker-example.net: without the domain named in
        its credentials.txt it is used for none of them, so no login goes to a host the owner did not bind."""
        self.folder("newsite")
        for site in ("newsite.com", "newsite.co", "newsite.attacker-example.net"):
            self.assertIsNone(wp.site_dir(site), site)
            self.assertEqual(wp._candidates(site), [], site)

    def test_a_bound_folder_is_never_lent_to_a_lookalike(self):
        self.folder("newsite", site="newsite.com")
        self.folder("11-shop.example")
        self.assertEqual(wp.site_dir("newsite.com"), "newsite")
        for site in ("newsite.co", "newsite.attacker-example.net", "newsite.com.attacker-example.net"):
            self.assertIsNone(wp.site_dir(site), site)
        self.assertIsNone(wp.site_dir("shop.example.net"))

    def test_a_folder_that_fits_two_configured_sites_is_used_for_neither(self):
        """net-6: one credentials.txt naming newsite.com and newsite.shop never serves both."""
        d = self.folder("09-newsite")
        (d / "credentials.txt").write_text("site: newsite.com\nold: https://newsite.shop/\nuser: tester\n", encoding="utf-8")
        with patch.object(config, "SITES", ["newsite.com", "newsite.shop"]):
            self.assertIsNone(wp.site_dir("newsite.com"))
            self.assertIsNone(wp.site_dir("newsite.shop"))
        with patch.object(config, "SITES", ["newsite.com"]):
            self.assertEqual(wp.site_dir("newsite.com"), "09-newsite")

    def test_a_longer_folder_name_is_not_the_site(self):
        """net-6: '12-my-newsite' belongs to my-newsite.com, never to newsite.com."""
        self.folder("12-my-newsite", site="my-newsite.com")
        self.assertIsNone(wp.site_dir("newsite.com"))
        self.assertEqual(wp.site_dir("my-newsite.com"), "12-my-newsite")

    def test_the_doctor_suggests_the_whole_domain_folder(self):
        from engine import doctor
        path = doctor.credentials_path("newsite.com")
        self.assertEqual(path, self.root / "newsite.com" / "credentials.txt")
        self.folder("newsite.com")
        self.assertEqual(wp.site_dir("newsite.com"), "newsite.com")

    def test_the_known_sites_keep_their_folders(self):
        self.assertEqual(wp.site_dir("gearuptofit.com"), "01-gearuptofit")
        self.assertEqual(wp.wp_sites(["tenderatlas.shop", "gearuptofit.com"]), ["gearuptofit.com"])

    def test_a_folder_of_a_known_site_is_never_lent_to_another(self):
        self.folder("01-gearuptofit")
        self.assertIsNone(wp.site_dir("gearuptofit.shop"))

    def test_the_local_file_names_any_folder(self):
        config.WP_SITES_FILE.parent.mkdir(parents=True)
        config.WP_SITES_FILE.write_text(json.dumps({"NewSite.com": "client-folder"}), encoding="utf-8")
        self.assertEqual(wp.site_dir("newsite.com"), "client-folder")
        config.WP_SITES_FILE.write_text("{broken", encoding="utf-8")
        self.assertIsNone(wp.site_dir("newsite.com"))

    def test_the_login_is_read_from_the_found_folder(self):
        d = self.folder("09-newsite")
        (d / "credentials.txt").write_text("URL: https://newsite.com/wp-admin\nuser: tester\napplication password: abcd efgh ijkl mnop qrst uvwx\n",
                                           encoding="utf-8")
        combos = wp._candidates("newsite.com")
        self.assertIn(("tester", "abcd efgh ijkl mnop qrst uvwx"), combos)
        self.assertEqual(wp._candidates("missing.com"), [])


if __name__ == "__main__":
    unittest.main()
