"""engine.neardup (numpy) gives exactly what the original pure-Python triage.near_duplicates gave, ties included."""
import random
import time
import unittest
from collections import Counter, defaultdict
from unittest import mock

from engine import neardup, triage


def _reference(pages, threshold=0.5):
    """The original triage.near_duplicates body, unchanged."""
    pages = {u: sk for u, sk in pages.items() if len(sk) >= 30}
    if len(pages) < 2:
        return {}
    df = Counter(h for sk in pages.values() for h in sk)
    cap = max(3, int(0.02 * len(pages)))
    inv = defaultdict(list)
    for u, sk in pages.items():
        for h in sk:
            if df[h] <= cap:
                inv[h].append(u)
    pair = Counter()
    for us in inv.values():
        for i in range(len(us)):
            for j in range(i + 1, len(us)):
                pair[(us[i], us[j]) if us[i] < us[j] else (us[j], us[i])] += 1
    best = {}
    for (a, b), n in pair.items():
        if n < 5:
            continue
        sa, sb = set(pages[a]), set(pages[b])
        k = min(len(sa), len(sb))
        union_bottom = sorted(sa | sb)[:k]
        j = sum(1 for h in union_bottom if h in sa and h in sb) / k
        if j >= threshold:
            for x, y in ((a, b), (b, a)):
                if j > best.get(x, ("", 0))[1]:
                    best[x] = (y, round(j, 2))
    return best


def _corpus(seed, n):
    """n pages in planted clusters of near-copies: exact copies (ties), light and heavy edits, a shared template too
    common to count, repeated values inside a sketch, lengths 30..96 plus one shorter sketch; URLs not in page order."""
    rng = random.Random(seed)
    template = [rng.getrandbits(63) for _ in range(12)]
    sketches = []
    while len(sketches) < n - 1:
        length = rng.randint(30, 96)
        t = rng.randint(0, 10)
        base = rng.sample(template, t) + [rng.getrandbits(63) for _ in range(length - t)]
        for _ in range(rng.choice((1, 1, 2, 2, 3, 4, 6))):
            sk = list(base)
            for _ in range(rng.choice((0, 0, 2, 8, 20, 35, 60))):
                sk[rng.randrange(len(sk))] = rng.getrandbits(63)
            if rng.random() < 0.15:
                r = rng.randint(1, 7)
                sk[-r:] = sk[:r]                         # repeated values
            if rng.random() < 0.5:
                sk.sort()
            else:
                rng.shuffle(sk)
            sketches.append(sk)
    sketches = sketches[:n - 1]
    sketches.insert(rng.randrange(n), [rng.getrandbits(63) for _ in range(rng.randint(5, 29))])     # too short
    return {f"https://ex.test/{rng.getrandbits(40):010x}-{i}": sk for i, sk in enumerate(sketches)}


class NearDuplicatesFastTests(unittest.TestCase):
    def assertSame(self, pages, threshold=0.5):
        want = _reference(pages, threshold)
        got = neardup.near_duplicates(pages, threshold)
        self.assertEqual(got, want)
        self.assertEqual(list(got.items()), list(want.items()))         # the same insertion order too
        return want

    def test_seeded_corpora_equal_the_original(self):
        for seed, n in ((1, 50), (2, 300), (3, 2000)):
            with self.subTest(n=n):
                pages = _corpus(seed, n)
                self.assertTrue(any(len(sk) < 30 for sk in pages.values()))
                self.assertTrue(any(len(set(sk)) < len(sk) for sk in pages.values()))
                want = self.assertSame(pages)
                self.assertGreater(len(want), n // 10)                   # the corpus does produce near-copies
                self.assertGreater(Counter(v[1] for v in want.values())[1.0], 1)   # exact copies: ties at 1.0

    def test_other_thresholds_equal_the_original(self):
        pages = _corpus(4, 300)
        for threshold in (0.0, 0.3, 0.75, 1.0):
            with self.subTest(threshold=threshold):
                self.assertSame(pages, threshold)

    def test_small_batches_and_chunks_merge_to_the_same_answer(self):
        pages = _corpus(5, 300)
        for batch, chunk in ((1, 1), (7, 3), (97, 50), (1000, 20000)):
            with self.subTest(batch=batch, chunk=chunk), \
                    mock.patch.object(neardup, "BATCH_PAIRS", batch), mock.patch.object(neardup, "JACCARD_CHUNK", chunk):
                self.assertSame(pages)

    def test_triage_calls_the_fast_version(self):
        pages = _corpus(6, 120)
        self.assertEqual(triage.near_duplicates(pages), _reference(pages))

    def test_tie_goes_to_the_pair_counted_first_not_to_url_order(self):
        rng = random.Random(7)
        same = [rng.getrandbits(63) for _ in range(40)]
        pages = {"https://ex.test/c": list(same), "https://ex.test/a": list(same), "https://ex.test/b": list(same)}
        want = self.assertSame(pages)
        self.assertEqual(want, {"https://ex.test/a": ("https://ex.test/c", 1.0),
                                "https://ex.test/c": ("https://ex.test/a", 1.0),
                                "https://ex.test/b": ("https://ex.test/c", 1.0)})

    def test_a_later_higher_estimate_must_beat_the_rounded_one_kept(self):
        # j(x, y1) = 40/79 = 0.5063 is kept as 0.51; j(x, y2) = 39/77 = 0.5065 is higher but not above 0.51.
        a2 = list(range(100, 139))                       # 39 hashes x shares with y2
        a1 = list(range(139, 177)) + [500, 501]          # 40 hashes x shares with y1; the 2 largest come after a2
        own_x = list(range(1000, 1017))
        x_first_a1 = a1 + a2 + own_x
        y1, y2 = a1 + list(range(2000, 2039)), a2 + list(range(3000, 3038))
        for sk, winner in ((x_first_a1, "y1"), (a2 + a1 + own_x, "y2")):
            pages = {"https://ex.test/x": sk, "https://ex.test/y1": y1, "https://ex.test/y2": y2}
            want = self.assertSame(pages)
            self.assertEqual(want["https://ex.test/x"], (f"https://ex.test/{winner}", 0.51))

    def test_a_page_with_repeated_rare_hashes_pairs_with_itself_as_before(self):
        rng = random.Random(8)
        own = [rng.getrandbits(63) for _ in range(34)]
        pages = {"https://ex.test/a": own + own[:6], "https://ex.test/b": [rng.getrandbits(63) for _ in range(40)]}
        self.assertEqual(self.assertSame(pages), {"https://ex.test/a": ("https://ex.test/a", 1.0)})

    def test_hashes_on_more_than_cap_pages_are_not_counted(self):
        rng = random.Random(9)
        fresh = lambda k: [rng.getrandbits(63) for _ in range(k)]
        on3, on4 = [rng.getrandbits(20) for _ in range(6)], [rng.getrandbits(20) for _ in range(6)]   # 10 pages: cap 3
        pages = {f"https://ex.test/three{i}": on3 + fresh(30) for i in range(3)}
        pages.update({f"https://ex.test/four{i}": on4 + fresh(30) for i in range(4)})
        pages.update({f"https://ex.test/other{i}": fresh(36) for i in range(3)})
        want = self.assertSame(pages, threshold=0.0)
        self.assertEqual(sorted(want), [f"https://ex.test/three{i}" for i in range(3)])

    def test_hashes_numpy_cannot_hold_are_compared_by_rank(self):
        top = 2 ** 63 - 1                                # the padding value itself
        for shift, with_top in ((0, True), (2 ** 63, False), (-(2 ** 62), False)):     # the last stays in int64
            pages = _corpus(10, 120)
            pages = {u: [h + shift for h in sk] for u, sk in pages.items()}
            if with_top:
                first = next(u for u, sk in pages.items() if len(sk) >= 30)
                pages[first] = sorted(pages[first])[:-1] + [top]
            with self.subTest(shift=shift, with_top=with_top):
                self.assertSame(pages)
        floats = {u: [h / 4 for h in sk] for u, sk in _corpus(11, 60).items()}
        self.assertSame(floats)

    def test_edge_cases(self):
        rng = random.Random(12)
        fresh = lambda k: [rng.getrandbits(63) for _ in range(k)]
        self.assertEqual(neardup.near_duplicates({}), {})
        self.assertEqual(neardup.near_duplicates({"https://ex.test/a": fresh(60)}), {})
        self.assertEqual(neardup.near_duplicates({f"https://ex.test/{i}": fresh(29) for i in range(20)}), {})
        shared = fresh(4)                                # 4 shared hashes: one short of a pair
        few = {f"https://ex.test/{i}": shared + fresh(40) for i in range(3)}
        self.assertEqual(self.assertSame(few, threshold=0.0), {})
        self.assertEqual(self.assertSame({f"https://ex.test/{i}": fresh(40) for i in range(30)}), {})

    def test_a_big_templated_site_is_fast(self):
        self.assertEqual(neardup.BATCH_PAIRS, 4_000_000)
        rng = random.Random(13)
        fresh = lambda k: [rng.getrandbits(63) for _ in range(k)]
        template = fresh(40)                             # on every page: too common to count
        sections = [fresh(3) for _ in range(54)]         # 3 hashes on ~150 pages each: rare, but too few to pair
        families = [fresh(40) for _ in range(320)]       # 25 pages each carry 35 of their family's 40
        pages = {}
        for i in range(8000):
            sk = template + sections[i % 54] + rng.sample(families[i % 320], 35) + fresh(18)
            pages[f"https://shop.test/product/{rng.getrandbits(40):010x}-{i}"] = sorted(sk)
        lists = Counter(h for sk in pages.values() for h in sk)
        pairs = sum(n * (n - 1) // 2 for n in lists.values() if n <= 160)
        self.assertGreater(pairs, neardup.BATCH_PAIRS)  # more than one batch
        t0 = time.perf_counter()
        got = neardup.near_duplicates(pages)
        elapsed = time.perf_counter() - t0
        # About 1.5 s on an idle PC. The bound leaves room for a busy one, because the engine's self-update runs this suite
        # before it takes a new version.
        self.assertLess(elapsed, 15.0)
        self.assertGreater(len(got), 4000)


if __name__ == "__main__":
    unittest.main()
