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

    def folder(self, name, creds=True):
        d = self.root / name
        d.mkdir(parents=True, exist_ok=True)
        if creds:
            (d / "credentials.txt").write_text("user: tester\n", encoding="utf-8")
        return d

    def test_a_numbered_folder_named_after_the_site_is_found(self):
        self.folder("09-newsite")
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
        self.folder("09-newsite")
        self.folder("12-newsite")
        self.assertIsNone(wp.site_dir("newsite.com"))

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
        (d / "credentials.txt").write_text("user: tester\napplication password: abcd efgh ijkl mnop qrst uvwx\n",
                                           encoding="utf-8")
        combos = wp._candidates("newsite.com")
        self.assertIn(("tester", "abcd efgh ijkl mnop qrst uvwx"), combos)
        self.assertEqual(wp._candidates("missing.com"), [])


if __name__ == "__main__":
    unittest.main()
