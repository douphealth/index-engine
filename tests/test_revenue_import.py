"""v3 R1: the owner's revenue files, imported with strict validation and provenance (engine/revenue.py).

Never an estimate: what the files say is stored as they say it, per currency, or the file is rejected with the row
that is wrong. Temp folders and temp databases only."""
import datetime as dt
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from engine import revenue, store

G, M = "gearuptofit.com", "micegoneguide.com"
TODAY = dt.date(2026, 12, 3)
HEADER = "date,url,amount,currency,source,kind,orders\n"


def pages(site, n):
    return [f"https://{site}/post-{i}/" for i in range(n)]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ie-rev-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.db = store.connect(self.tmp / "t.db")
        self.addCleanup(self.db.close)
        for site in (G, M):
            for u in pages(site, 120):
                self.db.execute("INSERT INTO urls(url, site, kind) VALUES(?,?,'post')", (u, site))
        self.db.commit()

    def imp(self, text, name="earnings.csv", today=TODAY):
        return revenue.import_text(self.db, name, text, "folder", today=today)

    def rows(self):
        return [dict(r) for r in self.db.execute("SELECT * FROM revenue ORDER BY site, source, url, day_start")]

    def assert_rejected(self, res, *needles):
        self.assertEqual(res["status"], "rejected", res)
        for n in needles:
            self.assertIn(n, res["error"])
        self.assertEqual(self.rows(), [])


class Imports(Base):
    def test_canonical_csv_imports_with_provenance(self):
        text = ("Date,Site,URL,Amount,Currency,Source,Kind,Orders\n"
                f"2026-11-01,{G},https://{G}/post-1/,12.50,usd,Amazon,commission,3\n"
                f"2026-11-02,{G},https://{G}/post-2,7.25,USD,amazon,commission,1\n"
                f"2026-11-03,{G},,30,USD,amazon,sale,\n")
        res = self.imp(text)
        self.assertEqual((res["status"], res["rows"], res["rejected"], res["replaced"]), ("imported", 3, 0, 0))
        self.assertEqual((res["day_start"], res["day_end"], res["sites"]), ("2026-11-01", "2026-11-03", [G]))
        rows = self.rows()
        self.assertEqual({r["import_id"] for r in rows}, {res["id"]})
        self.assertEqual({r["source"] for r in rows}, {"amazon"})
        self.assertEqual({r["currency"] for r in rows}, {"USD"})
        by_url = {r["url"]: r for r in rows}
        self.assertEqual(by_url[f"https://{G}/post-2/"]["amount"], 7.25, "the trailing-slash variant maps to the listed page")
        self.assertEqual(by_url[f"https://{G}/post-1/"]["orders"], 3)
        self.assertEqual(by_url[""]["kind"], "sale")
        self.assertIsNone(by_url[""]["orders"])
        rec = dict(self.db.execute("SELECT * FROM revenue_imports").fetchone())
        self.assertEqual((rec["id"], rec["origin"], rec["name"], rec["status"], rec["rows"], rec["source"]),
                         (res["id"], "folder", "earnings.csv", "imported", 3, "amazon"))
        self.assertEqual(json.loads(rec["sites"]), [G])
        self.assertEqual(len(res["id"]), 64)

    def test_json_import_with_top_level_source_and_currency(self):
        text = json.dumps({"source": "stripe", "currency": "EUR", "rows": [
            {"start": "2026-10-01", "end": "2026-10-31", "site": M, "amount": 250, "kind": "sale", "orders": 10},
            {"date": "2026-11-05", "url": f"https://www.{M}/post-3/", "amount": "19.99"}]})
        res = self.imp(text, name="stripe.json")
        self.assertEqual((res["status"], res["rows"]), ("imported", 2))
        rows = self.rows()
        self.assertEqual({(r["source"], r["currency"], r["import_id"]) for r in rows}, {("stripe", "EUR", res["id"])})
        self.assertEqual(sorted((r["day_start"], r["day_end"], r["kind"], r["url"]) for r in rows),
                         [("2026-10-01", "2026-10-31", "sale", ""),
                          ("2026-11-05", "2026-11-05", "commission", f"https://{M}/post-3/")])

    def test_the_same_figures_twice_are_a_duplicate_and_change_nothing(self):
        text = HEADER + f"2026-11-01,https://{G}/post-1/,12.5,USD,amazon,commission,3\n"
        first = self.imp(text)
        before = self.rows()
        again = self.imp(text)
        self.assertEqual((again["status"], again["id"]), ("duplicate", first["id"]))
        # A re-saved copy (other header case, CRLF, an extra blank line) is the same import.
        resaved = self.imp(HEADER.upper().replace("\n", "\r\n") + f"2026-11-01,https://{G}/post-1/,12.50,usd,Amazon,"
                           "commission,3\r\n\r\n")
        self.assertEqual(resaved["status"], "duplicate")
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM revenue_imports").fetchone()[0], 1)

    def test_an_overlap_replaces_only_the_same_source_site_and_kind_inside_the_new_span(self):
        self.imp("start,end,site,amount,currency,source\n"
                 f"2026-11-01,2026-11-30,{G},100,USD,amazon\n2026-10-01,2026-10-31,{G},90,USD,amazon\n")
        self.imp(f"start,end,site,amount,currency,source\n2026-11-01,2026-11-30,{G},50,USD,stripe\n", name="s.csv")
        self.imp(f"start,end,site,amount,currency,source\n2026-11-01,2026-11-30,{M},40,USD,amazon\n", name="m.csv")
        self.imp(f"date,site,amount,currency,source,kind\n2026-11-10,{G},-5,USD,amazon,refund\n", name="r.csv")
        res = self.imp(f"date,site,amount,currency,source\n2026-11-01,{G},20,USD,amazon\n2026-11-30,{G},60,USD,amazon\n",
                       name="new.csv")
        self.assertEqual((res["status"], res["replaced"]), ("imported", 1))
        got = sorted((r["site"], r["source"], r["kind"], r["day_start"], r["amount"]) for r in self.rows())
        self.assertEqual(got, [(G, "amazon", "commission", "2026-10-01", 90.0), (G, "amazon", "commission", "2026-11-01", 20.0),
                               (G, "amazon", "commission", "2026-11-30", 60.0), (G, "amazon", "refund", "2026-11-10", -5.0),
                               (G, "stripe", "commission", "2026-11-01", 50.0), (M, "amazon", "commission", "2026-11-01", 40.0)])

    def test_a_refunds_file_never_wipes_the_commissions(self):
        first = self.imp(f"start,end,site,amount,currency,source,kind\n2026-11-01,2026-11-30,{G},500,USD,amazon,commission\n",
                         name="amazon-nov-commissions.csv")
        res = self.imp(f"date,site,amount,currency,source,kind\n2026-11-10,{G},-20,USD,amazon,refund\n",
                       name="amazon-nov-refunds.csv")
        self.assertEqual((res["status"], res["replaced"]), ("imported", 0))
        self.assertEqual(sorted((r["kind"], r["amount"]) for r in self.rows()), [("commission", 500.0), ("refund", -20.0)])
        self.assertEqual(self.imp(f"start,end,site,amount,currency,source,kind\n2026-11-01,2026-11-30,{G},500,USD,amazon,"
                                  "commission\n")["status"], "duplicate")
        self.assertEqual({r["import_id"] for r in self.rows() if r["kind"] == "commission"}, {first["id"]})

    def test_a_stored_period_the_new_file_covers_only_in_part_rejects_the_file(self):
        self.imp(f"start,end,site,amount,currency,source\n2026-11-01,2026-11-30,{G},100,USD,amazon\n")
        before = self.rows()
        res = self.imp(f"date,site,amount,currency,source\n2026-11-02,{G},5,USD,amazon\n2026-11-15,{G},6,USD,amazon\n",
                       name="daily.csv")
        self.assertEqual(res["status"], "rejected")
        self.assertIn("Row 2", res["error"])
        self.assertIn("2026-11-01 to 2026-11-30", res["error"])
        self.assertIn("only in part", res["error"])
        self.assertEqual(self.rows(), before, "nothing lost and nothing counted twice")

    def test_a_file_whose_rows_are_no_longer_stored_is_imported_again(self):
        text = f"start,end,site,amount,currency,source\n2026-11-01,2026-11-30,{G},500,USD,amazon\n"
        first = self.imp(text)
        self.db.execute("DELETE FROM revenue")                 # e.g. an earlier engine deleted them
        self.db.commit()
        again = self.imp(text)
        self.assertEqual((again["status"], again["id"], again["rows"]), ("imported", first["id"], 1))
        self.assertEqual([r["amount"] for r in self.rows()], [500.0])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM revenue_imports").fetchone()[0], 1)
        self.assertEqual(self.imp(text)["status"], "duplicate")

    def test_a_file_a_newer_one_replaced_whole_stays_replaced(self):
        old = f"start,end,site,amount,currency,source\n2026-11-01,2026-11-30,{G},500,USD,amazon\n"
        new = f"start,end,site,amount,currency,source\n2026-11-01,2026-11-30,{G},480,USD,amazon\n"
        first = self.imp(old, name="nov.csv")
        self.assertEqual(self.imp(new, name="nov-restated.csv")["replaced"], 1)
        status = self.db.execute("SELECT status FROM revenue_imports WHERE id=?", (first["id"],)).fetchone()[0]
        self.assertEqual(status, "replaced")
        for _ in range(2):                                       # no back and forth between the two files
            self.assertEqual(self.imp(old, name="nov.csv")["status"], "duplicate")
            self.assertEqual(self.imp(new, name="nov-restated.csv")["status"], "duplicate")
        self.assertEqual([r["amount"] for r in self.rows()], [480.0])
        self.assertEqual(revenue.summary(self.db)[-1]["status"], "replaced")

    def test_an_http_address_maps_to_the_sites_https_page(self):
        res = self.imp(HEADER + f"2026-11-01,http://{G}/post-1/,5,USD,amazon,commission,1\n"
                                f"2026-11-02,http://www.{G}/post-2,6,USD,amazon,commission,1\n")
        self.assertEqual((res["status"], res["rows"], res["rejected"]), ("imported", 2, 0), res)
        self.assertEqual(sorted(r["url"] for r in self.rows()), [f"https://{G}/post-1/", f"https://{G}/post-2/"])

    def test_unknown_page_addresses_over_ten_percent_reject_the_file_under_it_are_dropped(self):
        def file(unknown):
            lines = [f"2026-11-01,https://{G}/post-{i}/,1,USD,amazon,commission,1" for i in range(100 - unknown)]
            lines += [f"2026-11-01,https://{G}/missing-{i}/,1,USD,amazon,commission,1" for i in range(unknown)]
            return HEADER + "\n".join(lines) + "\n"
        res = self.imp(file(11))
        self.assert_rejected(res, "11 of 100", "not pages the engine knows")
        res = self.imp(file(5), name="ok.csv")
        self.assertEqual((res["status"], res["rows"], res["rejected"]), ("imported", 95, 5))
        self.assertEqual(len(self.rows()), 95)

    def test_each_bad_row_is_rejected_with_its_row_number(self):
        ok = f"2026-11-01,https://{G}/post-1/,5,USD,amazon,commission,1\n"
        cases = [("2026-11-31", "5", "USD", "commission", "Row 3", "not a real date"),
                 ("01/11/2026", "5", "USD", "commission", "Row 3", "not a date like"),
                 ("2026-12-09", "5", "USD", "commission", "Row 3", "in the future"),
                 ("2026-11-02", "5", "US$", "commission", "Row 3", "three-letter code"),
                 ("2026-11-02", "-5", "USD", "commission", "Row 3", "negative"),
                 ("2026-11-02", "-5", "USD", "sale", "Row 3", "negative"),
                 ("2026-11-02", "lots", "USD", "commission", "Row 3", "not a number"),
                 ("2026-11-02", "2000000", "USD", "commission", "Row 3", "above one million"),
                 ("2026-11-02", "nan", "USD", "commission", "Row 3", "finite")]
        for date, amount, cur, kind, row, why in cases:
            with self.subTest(date=date, amount=amount, cur=cur, kind=kind):
                res = self.imp(HEADER + ok + f"{date},https://{G}/post-2/,{amount},{cur},amazon,{kind},1\n")
                self.assert_rejected(res, row, why)
        res = self.imp(f"start,end,site,amount,currency\n2026-08-01,2026-11-01,{G},5,USD\n")
        self.assert_rejected(res, "Row 2", "longer than 92 days")
        res = self.imp(f"start,end,site,amount,currency\n2026-11-02,2026-11-01,{G},5,USD\n")
        self.assert_rejected(res, "Row 2", "after the end")
        res = self.imp("date,site,amount,currency\n2026-11-02,example.org,5,USD\n")
        self.assert_rejected(res, "Row 2", "not a site of the engine")
        res = self.imp(f"date,site,url,amount,currency\n2026-11-02,{G},https://{M}/post-1/,5,USD\n")
        self.assert_rejected(res, "Row 2", f"not on {G}")
        res = self.imp("date,amount,currency\n2026-11-02,5,USD\n")
        self.assert_rejected(res, "needs the columns")

    def test_a_decimal_comma_is_rejected_and_thousands_groups_are_read(self):
        for amount in ('"12,50"', '"1.234,56"', '"1 234.56"', '"12,5"', '"9,87"', '"9,8765.4"'):
            with self.subTest(amount=amount):
                res = self.imp(HEADER + f"2026-11-01,https://{G}/post-1/,{amount},USD,amazon,commission,1\n")
                self.assert_rejected(res, "Row 2", "dot for decimals")
                self.assertNotIn(amount.strip('"'), res["error"], "the error never repeats an amount")
        res = self.imp(json.dumps({"currency": "EUR", "rows": [{"date": "2026-11-01", "site": M, "amount": "7,5"}]}),
                       name="x.json")
        self.assert_rejected(res, "Row 1", "dot for decimals")
        res = self.imp(f"date,site,amount,currency,orders\n2026-11-01,{G},\"1,234.56\",USD,\"1,200\"\n"
                       f"2026-11-02,{G},12.50,USD,3\n2026-11-03,{G},-0.5,USD,\n", name="ok.csv")
        self.assertEqual(res["status"], "rejected", "a negative commission without returns is still refused")
        res = self.imp(f"date,site,amount,currency,orders\n2026-11-01,{G},\"1,234.56\",USD,\"1,200\"\n"
                       f"2026-11-02,{G},12.50,USD,3\n2026-11-03,{G},\"12,345,678\",USD,\n", name="ok.csv")
        self.assertIn("above one million", res["error"])
        res = self.imp(f"date,site,amount,currency,orders\n2026-11-01,{G},\"1,234.56\",USD,\"1,200\"\n"
                       f"2026-11-02,{G},12.50,USD,3\n2026-11-03,{G},+4,USD,\n", name="ok.csv")
        self.assertEqual(res["status"], "imported", res)
        self.assertEqual(sorted((r["amount"], r["orders"]) for r in self.rows()), [(4.0, None), (12.5, 3), (1234.56, 1200)])
        res = self.imp(f"date,site,amount,currency,orders\n2026-11-04,{G},5,USD,\"1,5\"\n", name="o.csv")
        self.assertEqual(res["status"], "rejected")
        self.assertIn("orders", res["error"])

    def test_a_refund_and_a_commission_with_returns_may_be_negative(self):
        res = self.imp("date,site,amount,currency,kind,returns\n"
                       f"2026-11-02,{G},-5,USD,refund,\n2026-11-03,{G},-2,USD,commission,1\n")
        self.assertEqual((res["status"], res["rows"]), ("imported", 2))
        res = self.imp(f"date,site,amount,currency,kind\n2026-11-04,{G},5,USD,refund\n", name="r.csv")
        self.assertEqual(res["status"], "rejected")
        self.assertIn("refund must be a negative", res["error"])

    def test_a_second_currency_for_a_site_is_rejected(self):
        self.assertEqual(self.imp(f"date,site,amount,currency\n2026-11-02,{G},5,USD\n")["status"], "imported")
        before = self.rows()
        res = self.imp(f"date,site,amount,currency,source\n2026-11-03,{G},5,EUR,stripe\n", name="eur.csv")
        self.assertEqual(res["status"], "rejected")
        self.assertIn("already has revenue in USD", res["error"])
        self.assertEqual(self.rows(), before)
        res = self.imp(f"date,site,amount,currency\n2026-11-02,{M},5,USD\n2026-11-03,{M},5,GBP\n", name="mixed.csv")
        self.assertEqual(res["status"], "rejected")
        self.assertIn("Row 3", res["error"])
        # The same source and period in another currency replaces the old rows, so it is not a second currency.
        res = self.imp(f"date,site,amount,currency\n2026-11-02,{G},4,EUR\n", name="restated.csv")
        self.assertEqual((res["status"], res["replaced"]), ("imported", 1))

    def test_a_file_over_five_megabytes_is_rejected(self):
        line = f"2026-11-01,https://{G}/post-1/,1,USD,amazon,commission,1\n"
        res = self.imp(HEADER + line * (5 * 1024 * 1024 // len(line) + 10))
        self.assert_rejected(res, "larger than 5 MB")

    def test_only_the_revenue_tables_are_written(self):
        def state():
            tables = [r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            schema = sorted(tuple(r) for r in self.db.execute("SELECT type, name, sql FROM sqlite_master"))
            return schema, {t: self.db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}
        schema0, counts0 = state()
        self.imp(HEADER + f"2026-11-01,https://{G}/post-1/,5,USD,amazon,commission,1\n")
        self.imp(HEADER + f"2026-11-01,https://{G}/post-1/,5,XX,amazon,commission,1\n", name="bad.csv")
        schema1, counts1 = state()
        self.assertEqual(schema0, schema1)
        changed = {t for t in counts0 if counts0[t] != counts1[t]}
        self.assertEqual(changed, {"revenue", "revenue_imports"})


class Folder(Base):
    def setUp(self):
        super().setUp()
        self.folder = self.tmp / "Index-Engine-Revenue"
        self.folder.mkdir()
        self.logs = []
        p = patch("engine.revenue.log", self.logs.append)
        p.start()
        self.addCleanup(p.stop)

    def test_a_valid_file_imports_once_and_a_rerun_imports_nothing(self):
        (self.folder / "amazon-nov.csv").write_text(
            HEADER + f"2026-11-01,https://{G}/post-1/,1234.56,USD,amazon,commission,7\n"
                     f"2026-11-02,https://{G}/post-2/,987.65,USD,amazon,commission,2\n", encoding="utf-8")
        (self.folder / "ga4_properties.json").write_text(json.dumps({G: "properties/1"}), encoding="utf-8")
        with patch.object(revenue, "REVENUE_DIR", self.folder):
            first = revenue.import_folder(self.db)
            rows = self.rows()
            second = revenue.import_folder(self.db)
        self.assertEqual([r["status"] for r in first], ["imported"], "ga4_properties.json is not a revenue file")
        self.assertEqual([r["status"] for r in second], ["duplicate"])
        self.assertEqual(self.rows(), rows)
        self.assertEqual({(r["import_id"], r["source"]) for r in rows}, {(first[0]["id"], "amazon")})
        summary = revenue.summary(self.db)
        self.assertEqual([(s["name"], s["status"], s["rows"], s["origin"], s["sites"]) for s in summary],
                         [("amazon-nov.csv", "imported", 2, "folder", [G])])
        self.assertNotIn("amount", summary[0])

    def test_an_invalid_file_leaves_revenue_unchanged_with_a_readable_error(self):
        (self.folder / "a.csv").write_text(HEADER + f"2026-11-01,https://{G}/post-1/,10,USD,amazon,commission,1\n",
                                           encoding="utf-8")
        (self.folder / "b.csv").write_text(HEADER + f"2026-11-05,https://{G}/post-1/,-3,USD,amazon,sale,1\n",
                                           encoding="utf-8")
        with patch.object(revenue, "REVENUE_DIR", self.folder):
            res = revenue.import_folder(self.db)
            rows = self.rows()
            again = revenue.import_folder(self.db)
        self.assertEqual([r["status"] for r in res], ["imported", "rejected"])
        self.assertEqual(len(rows), 1)
        self.assertIn("Row 2: the amount is negative", res[1]["error"])
        self.assertEqual([r["status"] for r in again], ["duplicate", "rejected"])
        self.assertEqual(self.rows(), rows)
        statuses = sorted(s["status"] for s in revenue.summary(self.db))
        self.assertEqual(statuses, ["imported", "rejected"], "a rejected file is recorded once")
        self.assertEqual(sum("rejected -" in line for line in self.logs), 1, "and logged once")

    def test_a_malformed_file_is_rejected_and_the_next_files_still_import(self):
        # An unclosed quote makes one cell longer than the csv module allows (131,072 characters).
        (self.folder / "a-bad.csv").write_text(HEADER + '2026-11-01,"https://x/' + "y" * 140_000 + "\n", encoding="utf-8")
        (self.folder / "b-good.csv").write_text(HEADER + f"2026-11-01,https://{G}/post-1/,10,USD,amazon,commission,1\n",
                                                encoding="utf-8")
        with patch.object(revenue, "REVENUE_DIR", self.folder):
            res = revenue.import_folder(self.db)
            again = revenue.import_folder(self.db)
        self.assertEqual([(r["name"], r["status"]) for r in res], [("a-bad.csv", "rejected"), ("b-good.csv", "imported")])
        self.assertIn("not a well-formed CSV", res[0]["error"])
        self.assertEqual([r["status"] for r in again], ["rejected", "duplicate"])
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(sorted(s["status"] for s in revenue.summary(self.db)), ["imported", "rejected"])

    def test_an_unexpected_error_in_one_file_is_recorded_and_the_others_import(self):
        (self.folder / "a.csv").write_text(HEADER + f"2026-11-01,https://{G}/post-1/,10,USD,amazon,commission,1\n",
                                           encoding="utf-8")
        (self.folder / "b.csv").write_text(HEADER + f"2026-11-02,https://{G}/post-2/,11,USD,stripe,commission,1\n",
                                           encoding="utf-8")
        real = revenue.import_text

        def flaky(db, name, text, origin="folder", today=None):
            if name == "a.csv":
                raise TypeError("boom")
            return real(db, name, text, origin, today=today)
        with patch.object(revenue, "REVENUE_DIR", self.folder), patch.object(revenue, "import_text", flaky):
            res = revenue.import_folder(self.db)
        self.assertEqual([(r["name"], r["status"]) for r in res], [("a.csv", "rejected"), ("b.csv", "imported")])
        self.assertIn("could not read this file", res[0]["error"])
        self.assertNotIn("boom", res[0]["error"])
        self.assertEqual([r["source"] for r in self.rows()], ["stripe"])
        self.assertTrue(any("a.csv" in line and "rejected" in line for line in self.logs))

    def test_logs_never_hold_an_amount(self):
        (self.folder / "x.csv").write_text(HEADER + f"2026-11-01,https://{G}/post-1/,4321.98,USD,amazon,commission,7\n"
                                                    f"2026-11-01,https://{G}/post-2/,1765000,USD,amazon,commission,7\n",
                                           encoding="utf-8")
        (self.folder / "y.csv").write_text(HEADER + f"2026-11-01,https://{G}/post-3/,8765.43,USD,amazon,commission,7\n",
                                           encoding="utf-8")
        (self.folder / "z.json").write_text("{not json", encoding="utf-8")
        with patch.object(revenue, "REVENUE_DIR", self.folder):
            revenue.import_folder(self.db)
        text = "\n".join(self.logs)
        self.assertTrue(self.logs)
        for amount in ("4321", "1765000", "1,765,000", "8765", "4,321"):
            self.assertNotIn(amount, text)

    def test_no_folder_is_no_import(self):
        with patch.object(revenue, "REVENUE_DIR", self.tmp / "absent"):
            self.assertEqual(revenue.import_folder(self.db), [])
        self.assertEqual(self.logs, [])
        self.assertFalse((self.tmp / "absent").exists(), "the engine never creates the folder")


if __name__ == "__main__":
    unittest.main()
