import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from igr.rules import (best_format, good_share, is_song_only, latest_reels, score_creator,  # noqa: E402
                       speech_verdict, too_little_speech, winners, woman_from_note, woman_verdict)


def song(**kw):
    r = {"audio_type": "licensed_music", "audio_subtype": "DEFAULT", "duration": 28, "audio_overlap_ms": 28000}
    r.update(kw)
    return r


class SongOnly(unittest.TestCase):
    def test_full_song_short_video_is_skipped(self):
        self.assertTrue(is_song_only(song()))

    def test_sound_effect_is_transcribed(self):          # "Typing (fast) 3" over a 138s voiceover
        self.assertFalse(is_song_only(song(audio_subtype="SOUND_EFFECT", duration=138, audio_overlap_ms=0)))

    def test_partial_song_is_transcribed(self):
        self.assertFalse(is_song_only(song(duration=40, audio_overlap_ms=20000)))

    def test_long_video_is_transcribed(self):
        self.assertFalse(is_song_only(song(duration=90, audio_overlap_ms=90000)))

    def test_original_audio_is_transcribed(self):
        self.assertFalse(is_song_only(song(audio_type="original_sounds")))

    def test_missing_data_is_transcribed(self):
        self.assertFalse(is_song_only(song(audio_overlap_ms=None)))


class TalkingHeadNeedsSpeech(unittest.TestCase):
    def t(self, text, status="ok"):
        return too_little_speech({"transcript": text, "transcript_status": status})

    def test_two_sounds_is_not_enough(self):             # reel DgpHeAAxrVC
        self.assertTrue(self.t("Ah Ah"))

    def test_bengali_tongue_twister_is_not_enough(self):  # reel DgF8ep1vt36
        self.assertTrue(self.t("টিপু টুপির টুপুর টাকে টুপুর টাকা টিপুর ট্যাকের ট্যাগের টাকা টুপির তলে টুপির তালে টুপুর চলে টিপু টুপির"))

    def test_real_speech_is_enough(self):
        self.assertFalse(self.t("word " * 60))

    def test_long_untranscribed_reel_stays_possible(self):
        self.assertFalse(self.t(None, "too_long"))


def reels(fmt, comments):
    return [{"format": fmt, "comments": c} for c in comments]


def score(rs, **kw):          # the original 20x-median rule, which the tie-break tests were written for
    return score_creator(rs, **{"multiple": 20, "min_hit_comments": 20, **kw})


class Scoring(unittest.TestCase):
    def test_default_hit_is_150_comments(self):
        s = score_creator(reels("tips_list", [10, 40, 149, 150, 1200]))[0]
        self.assertEqual((s.threshold, s.hits), (150.0, 2))

    def test_default_ignores_the_median(self):        # a high median doesn't raise the bar
        s = score_creator(reels("hot_take", [400, 500, 600]))[0]
        self.assertEqual((s.threshold, s.hits), (150.0, 3))

    def test_score_by_delivery(self):
        rs = [{"format": "x", "delivery": "talking_head", "comments": c} for c in (1, 2, 500)]
        self.assertEqual(score_creator(rs, key="delivery")[0].format, "talking_head")

    def test_hit_needs_20x_median(self):
        s = score(reels("skit", [5, 5, 5, 100]))[0]     # median 5 -> threshold 100
        self.assertEqual((s.median_comments, s.threshold, s.hits), (5.0, 100.0, 1))
        self.assertAlmostEqual(s.hit_rate, 0.25)

    def test_floor_of_20_when_median_is_zero(self):
        s = score(reels("pov", [0, 0, 0, 19, 20]))[0]   # 20 x 0 = 0, floor makes it 20
        self.assertEqual((s.threshold, s.hits), (20.0, 1))

    def test_formats_under_three_reels_are_skipped(self):
        self.assertEqual(score(reels("skit", [1, 500])), [])

    def test_best_is_highest_hit_rate_then_more_reels(self):
        rs = reels("a", [1, 1, 1, 40]) + reels("b", [1, 1, 1, 1, 1, 1, 1, 40]) + reels("c", [2, 2, 2, 2, 50, 60, 70])
        best = best_format(score(rs))
        self.assertEqual(best.format, "c")                     # 3/7 beats 1/4 and 1/8

    def test_tie_goes_to_more_reels(self):
        rs = reels("a", [1, 1, 1, 40]) + reels("b", [1, 1, 1, 1, 1, 1, 50, 60])
        self.assertEqual(best_format(score(rs)).format, "b")   # both 25%, b has 8 reels

    def test_no_hit_means_no_best(self):
        self.assertIsNone(best_format(score(reels("a", [3, 4, 5, 6]))))

    def test_winners_ties_and_no_hits(self):
        top, counts = winners({"x": "skit", "y": "pov", "z": None, "w": "skit"})
        self.assertEqual(top, ["skit"])
        self.assertEqual(counts["skit"], 2)
        self.assertEqual(winners({"x": None})[0], [])


class LatestReels(unittest.TestCase):
    def test_keeps_the_newest_n(self):
        rs = [{"shortcode": str(i), "taken_at": t} for i, t in enumerate([50, 10, 40, 30, 20])]
        self.assertEqual([r["taken_at"] for r in latest_reels(rs, 3)], [30, 40, 50])

    def test_no_limit_keeps_all(self):
        rs = [{"taken_at": t} for t in (2, 1)]
        self.assertEqual(len(latest_reels(rs, None)), 2)


if __name__ == "__main__":
    unittest.main()


def judged(comments, link=0, guide=0, talk=0, low=0, fmt="hot_take"):
    return {"format": fmt, "comments": comments, "comments_status": "ok",
            "comments_read": link + guide + talk + low, "c_link": link, "c_guide": guide, "c_talk": talk, "c_low": low}


class GoodComments(unittest.TestCase):
    def test_share_counts_link_guide_and_talk(self):
        self.assertAlmostEqual(good_share(judged(300, link=5, guide=5, talk=10, low=20)), 0.5)

    def test_too_few_read_is_not_judged(self):
        self.assertIsNone(good_share(judged(300, talk=2, low=1)))

    def test_emoji_reel_over_the_bar_is_not_a_hit(self):
        s = score_creator([judged(500, low=40, talk=5), judged(250, link=30, talk=10), judged(10)])[0]
        self.assertEqual((s.hits, s.dropped), (1, 1))

    def test_exactly_half_good_is_a_hit(self):
        s = score_creator([judged(300, talk=20, low=20), judged(10), judged(10)])[0]
        self.assertEqual(s.hits, 1)

    def test_unread_reel_counts_on_its_comment_count(self):
        rs = [{"format": "hot_take", "comments": 400}, judged(10), judged(10)]
        s = score_creator(rs)[0]
        self.assertEqual((s.hits, s.unjudged_hits), (1, 1))

    def test_rule_off_ignores_comment_mix(self):
        s = score_creator([judged(500, low=40), judged(10), judged(10)], min_good_share=0)[0]
        self.assertEqual((s.hits, s.dropped), (1, 0))


class Woman(unittest.TestCase):
    def v(self, *covers):
        return woman_verdict([{"woman": w, "talking": t} for w, t in covers])[0]

    def test_woman_in_one_of_three_passes(self):
        self.assertTrue(self.v((True, False), (False, False), (False, False)))

    def test_vlogger_in_two_of_five_passes(self):         # other covers: kids, food, places
        self.assertTrue(self.v((True, False), (False, False), (True, False), (False, False), (False, False)))

    def test_woman_never_talking_on_covers_still_passes(self):   # thumbnails picked for looks; transcripts decide
        self.assertTrue(self.v((True, False), (True, False), (True, False), (True, False), (True, False)))

    def test_woman_in_one_of_five_fails(self):
        self.assertFalse(self.v((True, True), (False, False), (False, False), (False, False), (False, False)))

    def test_no_covers_fails(self):
        self.assertFalse(self.v())

    def test_old_cached_note_is_read_under_the_new_rule(self):
        self.assertTrue(woman_from_note("woman in 5/5 covers, talking in 0/5: woman posing on a beach"))
        self.assertFalse(woman_from_note("woman in 1/5 covers, talking in 1/5: text only"))
        self.assertIsNone(woman_from_note("cover images couldn't be downloaded"))


def said(words=None, status="ok"):
    return {"transcript_status": status, "transcript": " ".join(["word"] * words) if words else None}


class Speech(unittest.TestCase):
    def test_speaks_in_two_of_five_passes(self):
        sample = [said(60), said(5), said(45), said(status="none"), said(status="skipped_song")]
        self.assertTrue(speech_verdict(sample, 2)[0])

    def test_speaks_in_one_of_five_fails(self):
        sample = [said(60), said(5), said(status="none"), said(status="skipped_song"), said(10)]
        self.assertFalse(speech_verdict(sample, 2)[0])

    def test_unjudged_reels_are_left_out(self):           # too long or failed: no answer
        sample = [said(60), said(status="too_long"), said(status="failed"), said(status="too_long")]
        self.assertTrue(speech_verdict(sample, 2)[0])

    def test_nothing_judged_passes_for_the_later_check(self):
        self.assertTrue(speech_verdict([said(status="too_long")], 2)[0])
