"""Search topics (engine/keywords.py): a site's searches grouped across pages and engines, and the three kinds of advice
only a topic shows: split_topic, fan_out and topic_gap. Nothing here changes a page."""
import random
import re
import sqlite3
import unittest
import zlib
from collections import Counter
from unittest.mock import patch

from engine import actioncards, keywords as kw, opportunities as op, store

SITE = "mice.example"
U = f"https://{SITE}"
CURVE = [0.30, 0.15, 0.10, 0.10, 0.05, 0.05] + [0.02] * 4 + [0.01] * 10
CURVES = {"bing": CURVE, "google": CURVE}


def row(query, impr, pos, url=f"{U}/mouse-droppings/", clicks=0, src="google", title="", h1=""):
    return {"src": src, "url": url, "query": query, "clicks": clicks, "impr": impr, "pos": pos, "title": title, "h1": h1,
            "description": ""}


def topic_of(found, query):
    return next(c for c in found if query in {x["query"] for x in c["queries"]})


def memory_db():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(store.SCHEMA)
    for migration in store.MIGRATIONS:
        try:
            db.execute(migration)
        except sqlite3.OperationalError:
            pass
    return db


class Words(unittest.TestCase):
    def test_irregular_plurals_and_joined_words(self):
        self.assertEqual(kw.words("can mice climb walls"), ["mouse", "climb", "wall"])
        self.assertIn("houseplant", kw.name_words("Best House Plants for Low Light"))
        self.assertIn("chatgpt", kw.name_words("chat gpt"))

    def test_covers(self):
        self.assertTrue(kw.covers(kw.words("mice gestation period"), kw.name_words("Mouse Gestation Period")))
        # "chat gpt down" against a page whose address says chatgpt: the two words join.
        status = kw._page_name("https://signal.example/status/chatgpt", "Is ChatGPT Down Right Now?", None)
        self.assertTrue(kw.covers(kw.words("chat gpt down"), status))
        self.assertFalse(kw.covers(kw.words("chat gpt down"), kw._page_name("https://signal.example/status/chatgpt", "", None)))
        self.assertTrue(kw.covers(kw.words("evaporative cooling"), kw.name_words("The Best Evaporative Coolers")))
        self.assertFalse(kw.covers(kw.words("diy terrarium"), kw.name_words("Terrarium Building for Beginners")))
        self.assertFalse(kw.covers([], kw.name_words("anything")))

    def test_plain_maps_whole_irregular_words_exactly_as_a_lookup_of_every_word(self):
        def lookup(text):                     # the rule: every run of letters a-z looked up, irregular plurals mapped
            return re.sub(r"[a-z]+", lambda m: kw.IRREGULAR.get(m.group(0), m.group(0)), (text or "").lower())
        cases = [None, "", "Mice", "MICE-proof", "mice's", "micemice", "womenswear", "menu", "the men and women",
                 "half-lives", "lives2", "2lives", "élives", "miceİ", "Geese, KNIVES & shelves", "calvesmen"]
        cases += [w for k in kw.IRREGULAR for w in (k, k.upper(), f" {k}.", f"x{k}", f"{k}x", f"{k}{k}")]
        rnd = random.Random(7)
        pieces = list(kw.IRREGULAR) + ["a", "s", "x", "1", " ", "-", "'", "é", "İ", "Men", "&amp;"]
        cases += ["".join(rnd.choice(pieces) for _ in range(rnd.randint(1, 8))) for _ in range(3000)]
        for text in cases:
            self.assertEqual(kw._plain(text), lookup(text), repr(text))


CLIMB = [row("can mice climb walls", 60, 6.0, url=f"{U}/can-mice-climb-walls/"),
         row("can a mouse climb a wall", 30, 7.0, url=f"{U}/can-mice-climb-walls/"),
         row("can mice climb", 25, 8.0, url=f"{U}/can-mice-climb-walls/"),
         row("do mice eat peanuts", 40, 6.0, url=f"{U}/mice-peanuts/"),
         row("do mice eat peanut butter", 20, 7.0, url=f"{U}/mice-peanuts/"),
         row("what peanuts do mice eat", 12, 8.0, url=f"{U}/mice-peanuts/")]


class Topics(unittest.TestCase):
    def test_climbing_mice_is_one_topic_and_peanuts_another(self):
        found = kw.clusters(CLIMB, set(), site=SITE, curves=CURVES)
        self.assertEqual(len(found), 2)
        climb = topic_of(found, "can mice climb walls")
        self.assertEqual({x["query"] for x in climb["queries"]}, {"can mice climb walls", "can a mouse climb a wall", "can mice climb"})
        self.assertEqual((climb["head"], climb["impr"], climb["lead"]), ("can mice climb walls", 115, f"{U}/can-mice-climb-walls/"))
        self.assertEqual(climb["core"], ["climb", "mouse", "wall"])
        eat = topic_of(found, "do mice eat peanuts")
        self.assertNotIn("can mice climb", {x["query"] for x in eat["queries"]})

    def test_row_order_does_not_change_topics_or_ids(self):
        rows = CLIMB + [row("can mice climb walls", 15, 9.0, url=f"{U}/mice-in-walls/", src="bing"),
                        row("mice in walls", 9, 12.0, url=f"{U}/mice-in-walls/", src="bing")]
        first = kw.clusters(rows, set(), site=SITE, curves=CURVES)
        rng = random.Random(7)
        for _ in range(6):
            mixed = rows[:]
            rng.shuffle(mixed)
            self.assertEqual(kw.clusters(mixed, set(), site=SITE, curves=CURVES), first)
        self.assertEqual(len({c["id"] for c in first}), len(first))
        self.assertTrue(all(len(c["id"]) == 10 for c in first))

    def test_numbers_keep_topics_apart(self):
        rows = [row("angel number 2222 meaning", 50, 8.0), row("2222 angel number", 20, 9.0), row("angel number 2222", 15, 9.0),
                row("angel number 999 meaning", 45, 8.0), row("999 angel number", 20, 9.0), row("angel number 999", 15, 9.0)]
        found = kw.clusters(rows, set(), site=SITE)
        self.assertEqual(sorted(c["head"] for c in found), ["angel number 2222 meaning", "angel number 999 meaning"])

    def test_a_chain_does_not_merge_its_ends(self):
        """b is like a and like c, but a and c are not alike: c is compared with a's topic head only."""
        rows = [row("copper pipe", 100, 8.0), row("copper pipe leak", 60, 8.0), row("copper pipe fitting", 50, 8.0),
                row("pipe leak repair", 40, 8.0), row("pipe leak repair kit", 35, 9.0), row("repair pipe leak fast", 30, 9.0)]
        found = kw.clusters(rows, set(), site=SITE)
        a = topic_of(found, "copper pipe")
        self.assertIn("copper pipe leak", {x["query"] for x in a["queries"]})
        self.assertNotIn("pipe leak repair", {x["query"] for x in a["queries"]})
        self.assertEqual(topic_of(found, "pipe leak repair")["head"], "pipe leak repair")

    def test_the_sites_own_vocabulary_is_left_out_on_large_sites(self):
        mouse = [row("mouse", 100, 8.0), row("mice", 40, 8.0), row("a mouse", 35, 8.0),
                 row("mouse trap", 50, 8.0), row("mouse trap cheap", 40, 8.0), row("best mouse trap", 30, 8.0)]
        small = kw.clusters(mouse, set(), site=SITE)
        self.assertIn("mouse trap", {x["query"] for x in topic_of(small, "mouse")["queries"]}, "under 100 searches: no rule")
        fillers = [row(f"mouse filler{i}", 1, 9.0) for i in range(30)] + [row(f"zeta{i} item{i}", 1, 9.0) for i in range(100)]
        big = kw.clusters(mouse + fillers, set(), site=SITE)
        head = topic_of(big, "mouse")
        self.assertEqual({x["query"] for x in head["queries"]}, {"mouse", "mice", "a mouse"}, "a search of only that word is kept")
        self.assertEqual({x["query"] for x in topic_of(big, "mouse trap")["queries"]}, {"mouse trap", "mouse trap cheap", "best mouse trap"})

    def test_small_topics_brand_and_sentences_are_left_out(self):
        rows = [row("micegone climb guide", 50, 6.0), row("micegone mice climb", 40, 7.0), row("micegone climbing", 30, 8.0),
                row("17-8", 50, 6.0), row("2+2", 40, 6.0), row("9 9 9", 30, 6.0),
                row("can mice climb walls", 10, 6.0), row("can a mouse climb a wall", 10, 7.0), row("can mice climb", 9, 8.0),
                row("how do i know if the mice in my walls can climb all the way up", 90, 9.0)]
        self.assertEqual(kw.clusters(rows, {"micegone"}, site=SITE), [], "29 impressions and no topic of brand or numbers")

    def test_gain_is_close_to_tops_formula_on_the_leading_page(self):
        c = kw.clusters(CLIMB, set(), site=SITE, curves=CURVES)
        climb = topic_of(c, "can mice climb walls")
        want = 60 * (0.10 - 0.05) + 30 * (0.10 - 0.02) + 25 * (0.10 - 0.02)
        self.assertAlmostEqual(climb["gain"], round(want, 1), places=1)


A, B = f"{U}/mouse-droppings/", f"{U}/clean-mouse-droppings/"


def shared(b_url=B, b_pos=8.0, a_pos=6.0):
    return [row("mouse droppings", 100, a_pos, url=A), row("mouse droppings identification", 40, a_pos + 1, url=A),
            row("mouse droppings", 60, b_pos, url=b_url), row("cleaning mouse droppings", 30, b_pos + 1, url=b_url),
            row("mouse droppings pictures", 10, a_pos, url=A)]


class SplitTopic(unittest.TestCase):
    def split(self, rows, kinds=None):
        c = topic_of(kw.clusters(rows, set(), site=SITE), "mouse droppings")
        return kw.split_topic(c, kinds or {})

    def test_two_articles_sharing_a_topic(self):
        x = self.split(shared())
        self.assertEqual(x["kind"], "split_topic")
        self.assertIsNone(x["gain"])
        self.assertEqual([p["url"] for p in x["pages"]], [A, B])
        self.assertEqual([p["n_queries"] for p in x["pages"]], [3, 2])
        self.assertAlmostEqual(sum(p["share"] for p in x["pages"]), 1.0, places=2)
        self.assertEqual(x["led"][A], ["mouse droppings", "mouse droppings identification", "mouse droppings pictures"])
        self.assertIn("prune approvals", x["advice"])
        self.assertIn("nothing is changed automatically", x["advice"])

    def test_not_with_the_home_page_or_a_category(self):
        self.assertIsNone(self.split(shared(b_url=f"{U}/")))
        self.assertIsNone(self.split(shared(), kinds={B: "taxonomy"}))

    def test_not_when_a_page_is_beyond_position_20(self):
        self.assertIsNone(self.split(shared(b_pos=25.0)))

    def test_not_when_one_is_already_in_the_top_3(self):
        self.assertIsNone(self.split(shared(a_pos=2.0)))


DROP = [row("mouse droppings", 200, 6.0), row("mouse droppings in attic", 40, 6.0), row("mouse droppings attic insulation", 30, 7.0),
        row("mouse droppings vs rat droppings", 30, 7.0), row("rat droppings vs mouse", 20, 8.0),
        row("can mouse droppings make you sick", 30, 8.0), row("are mouse droppings sick", 10, 8.0),
        row("mouse droppings hantavrus", 3, 9.0), row("mouse droppings hantavrus risk", 2, 9.0),
        row("how to clean mouse droppings in attic", 8, 9.0)]
TITLE = "Mouse Droppings: What They Look Like"


class FanOut(unittest.TestCase):
    def setUp(self):
        self.c = topic_of(kw.clusters(DROP, set(), site=SITE, titles={A: TITLE}), "mouse droppings")
        self.name = kw._page_name(A, TITLE, None)

    def test_missing_unheaded_headed_and_the_floor(self):
        text = kw.name_words("Mouse droppings are small and dark. Rat droppings are larger. Can they make you sick? Wear gloves.")
        heads = kw.name_words("Can they make you sick?")
        x = kw.fan_out(self.c, self.name, text, heads)
        self.assertEqual((x["kind"], x["url"], x["text_read"], x["gain"]), ("fan_out", A, True, None))
        self.assertEqual([m["word"] for m in x["missing"]], ["attic"])
        self.assertEqual(x["missing"][0]["example_query"], "mouse droppings in attic")
        self.assertEqual([m["word"] for m in x["unheaded"]], ["rat"])
        words = {m["word"] for m in x["missing"] + x["unheaded"]}
        self.assertNotIn("sick", words, "under an h2: not listed")
        self.assertNotIn("hantavrus", words, "a typo below the impression floor")
        self.assertIn("“attic”", x["advice"])

    def test_question_searches_about_a_modifier_no_heading_answers(self):
        text = kw.name_words("Mouse droppings in the attic and rat droppings look alike, and they can make you sick.")
        heads = kw.name_words("Mouse droppings in the attic | Rat or mouse? | Can they make you sick?")
        x = kw.fan_out(self.c, self.name, text, heads)
        self.assertIsNone(x, "every word is said under a heading: nothing to add")
        x = kw.fan_out(self.c, self.name, text, kw.name_words("Rat or mouse? | Can they make you sick?"))
        self.assertEqual([q["query"] for q in x["questions"]], ["how to clean mouse droppings in attic"])
        self.assertEqual([m["word"] for m in x["unheaded"]], ["attic"])

    def test_without_stored_text_only_title_and_heading_are_compared(self):
        x = kw.fan_out(self.c, self.name, None, set())
        self.assertFalse(x["text_read"])
        self.assertEqual([m["word"] for m in x["missing"]], ["attic", "rat", "sick"])
        self.assertEqual(x["unheaded"], [])
        self.assertIn("text was not read", x["advice"])

    def test_not_when_no_page_leads_the_topic(self):
        rows = [row("mouse droppings", 100, 6.0, url=f"{U}/p0/"), row("mouse droppings", 100, 6.0, url=f"{U}/p1/")] +             [dict(r, url=f"{U}/p2/") for r in DROP[1:]]
        c = topic_of(kw.clusters(rows, set(), site=SITE), "mouse droppings")
        self.assertLess(c["lead_share"], 0.5)
        self.assertIsNone(kw.fan_out(c, self.name, None, set()))


GAP_ROWS = [row("making diy terrariums", 60, 41.0, url=f"{U}/terrarium-building/"),
            row("diy terrariums for beginners", 30, 38.0, url=f"{U}/terrarium-building/"),
            row("diy terrarium ideas", 26, 44.0, url=f"{U}/terrarium-building/")]


class TopicGap(unittest.TestCase):
    def setUp(self):
        self.c = topic_of(kw.clusters(GAP_ROWS, set(), site=SITE), "making diy terrariums")
        self.names = {f"{U}/terrarium-building/": kw._page_name(f"{U}/terrarium-building/", "Terrarium Building for Beginners", None),
                      f"{U}/succulents/": kw._page_name(f"{U}/succulents/", "Succulent Care", None)}

    def test_no_page(self):
        x = kw.topic_gap(self.c, self.names, {})
        self.assertEqual((x["kind"], x["state"], x["section"], x["gain"]), ("topic_gap", "no_page", None, None))
        self.assertEqual(x["closest"]["url"], f"{U}/terrarium-building/")
        self.assertIn("Nothing is created automatically; a new page is your decision.", x["advice"])
        self.assertLessEqual(len(x["queries"]), 8)

    def test_section_only(self):
        heads = {f"{U}/succulents/": [("Watering", kw.name_words("Watering")),
                                      ("A DIY terrarium for succulents", kw.name_words("A DIY terrarium for succulents"))]}
        x = kw.topic_gap(self.c, self.names, heads)
        self.assertEqual(x["state"], "section_only")
        self.assertEqual(x["section"], {"url": f"{U}/succulents/", "heading": "A DIY terrarium for succulents"})
        self.assertIn("Nothing is created automatically; a new page is your decision.", x["advice"])

    def test_none_when_a_page_is_named_for_it_or_it_ranks_or_demand_is_small(self):
        named = dict(self.names, **{f"{U}/diy-terrarium/": kw._page_name(f"{U}/diy-terrarium/", "How to Make a Terrarium", None)})
        self.assertIsNone(kw.topic_gap(self.c, named, {}))
        near = topic_of(kw.clusters([dict(r, pos=8.0) for r in GAP_ROWS], set(), site=SITE), "making diy terrariums")
        self.assertIsNone(kw.topic_gap(near, self.names, {}))
        small = topic_of(kw.clusters([dict(r, impr=15) for r in GAP_ROWS], set(), site=SITE), "making diy terrariums")
        self.assertIsNone(kw.topic_gap(small, self.names, {}))


class InTheSiteAnalysis(unittest.TestCase):
    """keywords.analyze on a stored site, through opportunities.analyze, and its decisions."""

    def setUp(self):
        self.db = memory_db()
        self.addCleanup(self.db.close)
        pages = {A: ("Mouse Droppings: What They Look Like", "post"), B: ("How to Clean Mouse Droppings", "post"),
                 f"{U}/terrarium-building/": ("Terrarium Building for Beginners", "post"), f"{U}/": ("Mice Guide", "page")}
        for url, (title, kind) in pages.items():
            self.db.execute("INSERT INTO urls(url, site, kind) VALUES(?,?,?)", (url, SITE, kind))
            self.db.execute("INSERT INTO audits(url, status, title, h1) VALUES(?, 200, ?, ?)", (url, title, title))
        self.buckets = {u: ("INDEXED", set()) for u in pages}
        for r in shared() + GAP_ROWS + [row("rodent control service", 1000, 1.0, url=f"{U}/", clicks=300),
                                            row("pest removal company", 1000, 2.0, url=f"{U}/", clicks=150)]:
            self.db.execute("INSERT INTO page_queries(src, url, site, query, clicks, impr, pos, win_end) VALUES (?,?,?,?,?,?,?,?)",
                            (r["src"], r["url"], SITE, r["query"], r["clicks"], r["impr"], r["pos"], "2026-11-30"))
        body = ("<h2>What they look like</h2><p>Mouse droppings are small and dark, like rice.</p>"
                "<h2>Cleaning</h2><p>Wear gloves.</p>")
        self.db.execute("INSERT INTO link_corpus VALUES(?,?,?,?,?,?)", (A, SITE, 1, "posts", "2026-11-01", zlib.compress(body.encode())))

    def test_new_kinds_totals_and_published_topics(self):
        res = op.analyze(self.db, SITE, self.buckets)
        kinds = [x["kind"] for x in res["items"]]
        self.assertIn("split_topic", kinds)
        self.assertIn("topic_gap", kinds)
        t = res["totals"]
        self.assertEqual((t["split_topic"], t["topic_gap"], t["text_read"]), (1, 1, True))
        self.assertEqual(t["topics"], len([c for c in res["clusters"]]))
        self.assertEqual(t["window_end"], {"google": "2026-11-30"})
        # The new kinds carry no click estimate: they stay out of the gain total and after the estimated items.
        self.assertAlmostEqual(t["gain"], sum(x["gain"] for x in res["items"] if x["gain"] is not None), places=1)
        self.assertTrue(all(x["gain"] is None for x in res["items"] if x["kind"] in ("split_topic", "fan_out", "topic_gap")))
        c = res["clusters"][0]
        self.assertEqual(set(c), {"id", "head", "impr", "clicks", "n_queries", "n_pages", "core", "lead", "lead_title", "lead_pos",
                                  "gain", "pages", "queries"})
        self.assertTrue(all("title" not in p for p in c["pages"]))
        self.assertTrue(all(q.get("url", "x") != c["lead"] for q in c["queries"]), "the leading page is not repeated per search")
        self.assertEqual(op.site_summary(res)["topics"], t["topics"])

    def test_decisions_pass_the_contract(self):
        res = op.analyze(self.db, SITE, self.buckets)
        ds = kw.decisions(SITE, res)
        self.assertEqual(sorted(d["id"].split(":")[2] for d in ds), ["gap", "split"])
        clean = actioncards.clean(ds, [SITE])
        self.assertEqual(len(clean), len(ds))
        split = next(d for d in clean if ":split:" in d["id"])
        gap = next(d for d in clean if ":gap:" in d["id"])
        self.assertEqual((split["kind"], split["tier"], split["execution"]), ("keyword", 2, "manual"))
        self.assertEqual((gap["tier"], gap["url"]), (3, None))
        self.assertEqual(split["impact"]["unit"], "impressions_28d")
        self.assertEqual(split["impact"]["confidence"], "low")
        self.assertEqual(split["evidence"][0]["source"], "gsc_search")
        self.assertEqual(split["evidence"][0]["at"], "2026-11-30")
        self.assertTrue(gap["why"].endswith("Nothing is created automatically; a new page is your decision."))
        self.assertTrue(actioncards.clean(ds, ["gearuptofit.com"]) == [])

    def test_each_text_and_heading_is_worked_out_once_per_analysis(self):
        # A second topic led by the same article: its stored text and its headings are still read into words once.
        for q, impr in (("rodent poop size", 20), ("rodent poop color", 15), ("rodent poop identification", 12)):
            self.db.execute("INSERT INTO page_queries(src, url, site, query, clicks, impr, pos, win_end) "
                            "VALUES ('google',?,?,?,0,?,7.0,'2026-11-30')", (A, SITE, q, impr))
        with patch.object(kw, "fan_out", wraps=kw.fan_out) as fan, patch.object(kw, "name_words", wraps=kw.name_words) as nw:
            res = op.analyze(self.db, SITE, self.buckets)
        self.assertEqual(Counter(c.args[0]["lead"] for c in fan.call_args_list)[A], 2, "two topics led by the stored article")
        self.assertIn("topic_gap", [x["kind"] for x in res["items"]], "the topic_gap search read the headings too")
        texts = Counter(c.args[0] for c in nw.call_args_list)
        self.assertIn("What they look like", texts)
        self.assertEqual({t: n for t, n in texts.items() if n > 1}, {})

    def test_page_names_are_worked_out_only_for_pages_a_topic_needs(self):
        self.db.execute("DELETE FROM page_queries WHERE url=?", (f"{U}/terrarium-building/",))   # no topic_gap candidate
        with patch.object(kw, "_page_name", wraps=kw._page_name) as pn:
            res = op.analyze(self.db, SITE, self.buckets)
        self.assertEqual(res["totals"]["topics"], 1)
        self.assertEqual([c.args[0] for c in pn.call_args_list], [A], "only the page leading a topic")

    def test_a_failure_in_topics_never_costs_the_other_opportunities(self):
        with patch.object(kw, "analyze", side_effect=RuntimeError("boom")), patch.object(op, "log") as log:
            res = op.analyze(self.db, SITE, self.buckets)
        self.assertEqual(res["clusters"], [])
        self.assertNotIn("topics", res["totals"])
        self.assertIn("[keywords]", log.call_args[0][0])


if __name__ == "__main__":
    unittest.main()
