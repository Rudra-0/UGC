"""Stopping a run early: no more treg calls, and what was found is still sorted and scored. Nothing real is called."""
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from igr import pipeline, report  # noqa: E402
from igr.pipeline import Run, Settings  # noqa: E402
from igr.treg import BudgetExceeded, Treg  # noqa: E402

NOW = int(time.time())


class FakeClassifier:
    backend, cost_usd = "fake", 0.0

    def __init__(self, on_batch=None):
        self.seen, self.on_batch, self.stop = [], on_batch, None

    def classify(self, reels, formats, on_new_format=None):
        out = {}
        for r in reels:                     # one reel per batch
            if self.stop.is_set():
                break
            self.seen.append(r["shortcode"])
            out[r["shortcode"]] = {"format": "skit", "reason": "", "delivery": "acted", "pattern": "p"}
            if self.on_batch:
                self.on_batch()
        return out


class Stop(unittest.TestCase):
    def setUp(self):
        self._orig = pipeline.sources.hashtag_reels
        self.pages = 0

        def pages(treg, tag, cursor):
            if treg.stop.is_set():
                raise BudgetExceeded("stopped")
            self.pages += 1
            p = int(cursor or 0)
            return [{"shortcode": f"s{p}_{i}", "username": f"u{p}_{i}", "user_id": f"u{p}_{i}", "comments": 0,
                     "views": 0} for i in range(4)], str(p + 1)
        pipeline.sources.hashtag_reels = pages

    def tearDown(self):
        pipeline.sources.hashtag_reels = self._orig

    def make(self, stop_after=None, on_batch=None):
        s = Settings(hashtags=["a"], woman_on_camera=False, min_talking_head_share=0, initial_reels=4, workers=2,
                     min_hit_comments=5, db_path=os.path.join(tempfile.mkdtemp(), "t.sqlite"))
        run = Run(s, log=lambda m: None)
        run.classifier = FakeClassifier(on_batch and (lambda: on_batch(run)))
        run.classifier.stop = run._skip_sort
        self.checked = 0

        def check(c):
            u = c["username"]
            run.db.upsert_creator({"user_id": u, "username": u, "followers": 10})
            run.db.upsert_reels([dict(shortcode=f"{u}r{i}", user_id=u, taken_at=NOW - 10 * 86400 - i, views=1, likes=1,
                                      comments=10, duration=10, caption="c", audio_type=None, audio_title=None,
                                      audio_subtype=None, audio_overlap_ms=None, song_only=0) for i in range(3)])
            self.checked += 1
            if stop_after and self.checked == stop_after:
                run.request_stop()
            return {"username": u, "rank": c["rank"], "user_id": u, "status": "qualified", "followers": 10,
                    "reels_in_window": 3, "note": None}
        run._check = check
        run._transcribe_one = lambda r: (r["shortcode"], None, "none")
        return run

    def test_stop_while_checking_still_scores(self):
        run = self.make(stop_after=2)
        s = run.execute()
        self.assertEqual(s["status"], "stopped")
        self.assertEqual(s["creators_qualified"], 2)
        self.assertEqual(s["reels_scored"], 6)
        self.assertEqual(s["winning_formats"], ["skit"])
        self.assertEqual(self.pages, 1)
        row = run.db.q("SELECT status, error FROM ig_research_runs WHERE run_id=?", (run.run_id,))[0]
        self.assertEqual(row["status"], "stopped")

    def test_stop_before_anything_is_found(self):
        run = self.make()
        run.request_stop()
        s = run.execute()
        self.assertEqual((s["status"], s["creators_qualified"], self.pages), ("stopped", 0, 0))
        report.markdown(s)

    def test_stop_while_sorting_ends_after_the_batch(self):
        run = self.make(on_batch=lambda r: r.request_stop())
        s = run.execute()
        self.assertEqual(s["status"], "stopped")
        self.assertEqual(len(run.classifier.seen), 1)

    def test_treg_makes_no_call_once_stopped(self):
        t = Treg()
        t.stop.set()
        with self.assertRaises(BudgetExceeded):
            t.call("anything")
        self.assertEqual(t.calls, 0)

    def test_caption_only_label_is_redone_when_the_transcript_arrives(self):
        run = self.make()
        base = {"shortcode": "x", "format": "skit", "transcript_status": "ok", "formatted_at": 100}
        run.sort_formats([dict(base, transcript_at=50)])
        self.assertEqual(run.classifier.seen, [])
        run.sort_formats([dict(base, transcript_at=150)])
        self.assertEqual(run.classifier.seen, ["x"])


if __name__ == "__main__":
    unittest.main()
