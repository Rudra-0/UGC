"""Pure decision rules: the song-only transcript skip and the per-format scoring."""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from statistics import median

SONG_MIN_COVERAGE = 0.9
SONG_MAX_DURATION_S = 60
# Cheap transcription stops at 120 s; longer reels cost 25-50x more, so they are sorted without one.
TRANSCRIPT_MAX_S = 120
# A talking head is carried by what the creator says, so it needs at least this many words.
TALKING_MIN_WORDS = 20
# A reel's comment mix is judged only when at least this many of its comments were read and sorted.
MIN_COMMENTS_TO_JUDGE = 5


def spoken_words(r: dict) -> int | None:
    """Words in the transcript; None when the reel was never transcribed (e.g. too long)."""
    status = r.get("transcript_status")
    if status == "ok":
        return len((r.get("transcript") or "").split())
    return 0 if status in ("none", "skipped_song") else None


def too_little_speech(r: dict) -> bool:
    """True when a reel can't be a talking head, whatever the classifier says."""
    words = spoken_words(r)
    return words is not None and words < TALKING_MIN_WORDS


def is_song_only(r: dict) -> bool:
    """True when a reel's audio is a licensed song playing over (nearly) all of a short video.

    Sound effects, partial songs, long videos and anything with missing data are
    treated as possibly spoken, so they get a transcript.
    """
    if r.get("audio_type") != "licensed_music":
        return False
    if (r.get("audio_subtype") or "").upper() == "SOUND_EFFECT":
        return False
    dur, overlap = r.get("duration"), r.get("audio_overlap_ms")
    if not dur or overlap is None:
        return False
    return dur <= SONG_MAX_DURATION_S and overlap >= SONG_MIN_COVERAGE * dur * 1000


def latest_reels(reels: list[dict], n: int | None) -> list[dict]:
    """The n most recently posted reels (all of them when n is falsy), oldest first."""
    rs = sorted(reels, key=lambda r: r.get("taken_at") or 0)
    return rs[-n:] if n else rs


def good_share(r: dict) -> float | None:
    """Share of a reel's sorted comments that ask for the link/app or a guide, or are real conversation.

    None when too few of its comments were read and sorted to judge."""
    n = int(r.get("comments_read") or 0)
    if r.get("comments_status") != "ok" or n < MIN_COMMENTS_TO_JUDGE:
        return None
    good = sum(int(r.get(k) or 0) for k in ("c_link", "c_guide", "c_talk"))
    return good / n


def is_hit(r: dict, threshold: float, min_good_share: float) -> bool:
    """Enough comments, and (when the rule is on) mostly the comments we want.

    A reel whose comments could not be read or judged is counted on its comment count alone."""
    if int(r.get("comments") or 0) < threshold:
        return False
    if min_good_share <= 0:
        return True
    share = good_share(r)
    return share is None or share >= min_good_share


def woman_verdict(covers: list[dict]) -> tuple[bool, str]:
    """Is a woman the main person in her reels? From Claude's look at a few of her reel covers.

    Passes when a woman is the main person in at least 2 covers; with 3 or fewer covers, 1 is enough.
    Vloggers post kids, food and places too, so most covers needn't show her. Whether she talks is not
    judged from covers (thumbnails are picked for looks): speech_verdict checks her transcripts instead.
    The note still records how many covers showed her talking, for reference."""
    n = len(covers)
    woman = sum(1 for c in covers if c.get("woman"))
    talking = sum(1 for c in covers if c.get("woman") and c.get("talking"))
    note = f"woman in {woman}/{n} covers, talking in {talking}/{n}"
    return (n > 0 and woman >= (1 if n <= 3 else 2)), note


_WOMAN_NOTE = re.compile(r"woman in (\d+)/(\d+) covers")


def woman_from_note(note: str | None) -> bool | None:
    """The woman_verdict for a stored cover-check note, so a cached look is reused under today's rule.

    None when the note can't be read (the covers then need a fresh look)."""
    m = _WOMAN_NOTE.match(note or "")
    if not m:
        return None
    woman, n = int(m.group(1)), int(m.group(2))
    return n > 0 and woman >= (1 if n <= 3 else 2)


def speech_verdict(sample: list[dict], min_speaking: int) -> tuple[bool, str]:
    """Does she speak in her newest reels? From their transcripts, before the rest of her reels are bought.

    A reel speaks when its transcript has at least TALKING_MIN_WORDS words; a song-only reel or one with no
    speech counts as silent. Reels with no answer (too long to transcribe, or the call failed) are left out.
    Passes when at least min_speaking of the judged reels speak (all of them, if fewer were judged); with
    none judged she passes, and the talking-head share check on all her reels decides later."""
    words = [spoken_words(r) for r in sample]
    judged = [w for w in words if w is not None]
    speaking = sum(1 for w in judged if w >= TALKING_MIN_WORDS)
    note = f"speech in {speaking}/{len(judged)} newest reels"
    if not judged:
        return True, note + " (couldn't judge)"
    return speaking >= min(min_speaking, len(judged)), note


@dataclass
class FormatScore:
    format: str
    n_reels: int
    median_comments: float
    threshold: float
    hits: int
    hit_rate: float
    unjudged_hits: int = 0      # hits whose comments couldn't be read, counted on their comment count alone
    dropped: int = 0            # reels over the comment bar that failed the good-comments rule


def score_creator(reels: list[dict], *, multiple: float = 0, min_hit_comments: int = 150,
                  min_reels: int = 3, key: str = "format", min_good_share: float = 0.5) -> list[FormatScore]:
    """Hit rate per format for one creator. Formats with fewer than min_reels are skipped.

    A hit is a reel with comments >= max(multiple x the format's median, min_hit_comments) whose
    comments are at least min_good_share link/app asks, guide asks or real conversation.
    By default the multiple is off, so a hit is a reel with 150+ comments, at least half of them good.
    min_good_share = 0 turns the comment check off.
    key picks the label to group by: "format" (what the reel is) or "delivery" (how it is shot).
    """
    by_fmt = defaultdict(list)
    for r in reels:
        if r.get(key):
            by_fmt[r[key]].append(r)
    scores = []
    for fmt, rs in by_fmt.items():
        if len(rs) < min_reels:
            continue
        cs = [int(r.get("comments") or 0) for r in rs]
        med = float(median(cs))
        thr = max(multiple * med, float(min_hit_comments))
        over = [r for r, c in zip(rs, cs) if c >= thr]
        hit = [r for r in over if is_hit(r, thr, min_good_share)]
        unjudged = sum(1 for r in hit if min_good_share > 0 and good_share(r) is None)
        scores.append(FormatScore(fmt, len(rs), med, thr, len(hit), len(hit) / len(rs),
                                  unjudged, len(over) - len(hit)))
    return sorted(scores, key=lambda s: (-s.hit_rate, -s.n_reels, -s.median_comments, s.format))


def best_format(scores: list[FormatScore]) -> FormatScore | None:
    """Highest hit rate, then more reels, then higher median. None if no format has a hit."""
    return scores[0] if scores and scores[0].hits > 0 else None


def winners(best_by_creator: dict[str, str | None]) -> tuple[list[str], Counter]:
    """Formats that are best for the most creators (ties all returned), and the full count."""
    counts = Counter(f for f in best_by_creator.values() if f)
    if not counts:
        return [], counts
    top = max(counts.values())
    return sorted(f for f, c in counts.items() if c == top), counts
