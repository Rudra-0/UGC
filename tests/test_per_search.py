"""Each keyword and hashtag gets its own creator target. No treg calls: search and checks are faked."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from igr import pipeline  # noqa: E402
from igr.pipeline import Run, Settings  # noqa: E402


def fake_pages(tag, cursor):
    """Each hashtag has 3 pages of 4 reels. Tag 'big' finds only over-cap creators; 'b' shares one with 'a'."""
    page = int(cursor or 0)
    if page >= 3:
        return [], None
    rows = []
    for i in range(4):
        n = page * 4 + i
        user = "shared" if (tag in ("a", "b") and n == 0) else f"{tag}_u{n}"
        rows.append({"shortcode": f"{tag}{n}", "username": user, "user_id": user, "comments": 0, "views": 0})
    return rows, (str(page + 1) if page < 2 else None)


class PerSearchTarget(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._orig = pipeline.sources.hashtag_reels
        pipeline.sources.hashtag_reels = lambda treg, tag, cursor: fake_pages(tag, cursor)

    def tearDown(self):
        pipeline.sources.hashtag_reels = self._orig

    def make(self, **kw):
        s = Settings(hashtags=["a", "b", "big"], woman_on_camera=False, min_talking_head_share=0,
                     initial_reels=6, workers=2, db_path=os.path.join(self.tmp, "t.sqlite"), **kw)
        run = Run(s, log=lambda m: None)
        checked = []

        def check(c):
            checked.append(c["username"])
            ok = not c["username"].startswith("big")
            return {"username": c["username"], "rank": c["rank"], "user_id": c["username"],
                    "status": "qualified" if ok else "over_cap", "followers": 100, "reels_in_window": 5,
                    "note": None}
        run._check = check
        return run, checked

    def per(self, run):
        return {k[1]: sum(1 for c in run.qualified if c["username"].lower() in v) for k, v in run._q_users.items()}

    def test_every_search_reaches_its_own_target(self):
        run, _ = self.make(creators_per_query=3)
        run.discover_until(run.s.initial_reels)
        run.qualify_creators()
        got = self.per(run)
        self.assertGreaterEqual(got["a"], 3)
        self.assertGreaterEqual(got["b"], 3)
        self.assertEqual(got["big"], 0)               # nobody under the cap: it runs out instead

    def test_a_search_that_runs_dry_gets_all_its_pages(self):
        run, checked = self.make(creators_per_query=3)
        run.discover_until(run.s.initial_reels)
        run.qualify_creators()
        big = [q for q in run.queries if q.text == "big"][0]
        self.assertTrue(big.done)
        self.assertEqual(big.page, 3)
        self.assertEqual(sum(u.startswith("big") for u in checked), 12)

    def test_full_searches_fetch_no_more_pages(self):
        run, _ = self.make(creators_per_query=2)
        run.discover_until(run.s.initial_reels)
        run.qualify_creators()
        a = [q for q in run.queries if q.text == "a"][0]
        self.assertEqual(a.page, 1)                   # 4 reels on page 1 were enough for 2 creators

    def test_shared_creator_counts_for_both_searches(self):
        run, _ = self.make(creators_per_query=1)
        run.discover_until(run.s.initial_reels)
        run.qualify_creators()
        names = {c["username"] for c in run.qualified}
        self.assertIn("shared", names)
        self.assertEqual(len([n for n in names if not n.startswith("big")]), 1)

    def test_zero_keeps_the_old_shared_target(self):
        run, _ = self.make(creators_per_query=0, target_creators=5)
        run.discover_until(run.s.initial_reels)
        run.qualify_creators()
        self.assertEqual(len(run.qualified), 5)


if __name__ == "__main__":
    unittest.main()
