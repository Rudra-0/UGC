import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from igr.rules import best_format, is_song_only, score_creator, too_little_speech, winners  # noqa: E402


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


class Scoring(unittest.TestCase):
    def test_hit_needs_20x_median(self):
        s = score_creator(reels("skit", [5, 5, 5, 100]))[0]     # median 5 -> threshold 100
        self.assertEqual((s.median_comments, s.threshold, s.hits), (5.0, 100.0, 1))
        self.assertAlmostEqual(s.hit_rate, 0.25)

    def test_floor_of_20_when_median_is_zero(self):
        s = score_creator(reels("pov", [0, 0, 0, 19, 20]))[0]   # 20 x 0 = 0, floor makes it 20
        self.assertEqual((s.threshold, s.hits), (20.0, 1))

    def test_formats_under_three_reels_are_skipped(self):
        self.assertEqual(score_creator(reels("skit", [1, 500])), [])

    def test_best_is_highest_hit_rate_then_more_reels(self):
        rs = reels("a", [1, 1, 1, 40]) + reels("b", [1, 1, 1, 1, 1, 1, 1, 40]) + reels("c", [2, 2, 2, 2, 50, 60, 70])
        best = best_format(score_creator(rs))
        self.assertEqual(best.format, "c")                     # 3/7 beats 1/4 and 1/8

    def test_tie_goes_to_more_reels(self):
        rs = reels("a", [1, 1, 1, 40]) + reels("b", [1, 1, 1, 1, 1, 1, 50, 60])
        self.assertEqual(best_format(score_creator(rs)).format, "b")   # both 25%, b has 8 reels

    def test_no_hit_means_no_best(self):
        self.assertIsNone(best_format(score_creator(reels("a", [3, 4, 5, 6]))))

    def test_winners_ties_and_no_hits(self):
        top, counts = winners({"x": "skit", "y": "pov", "z": None, "w": "skit"})
        self.assertEqual(top, ["skit"])
        self.assertEqual(counts["skit"], 2)
        self.assertEqual(winners({"x": None})[0], [])


if __name__ == "__main__":
    unittest.main()
