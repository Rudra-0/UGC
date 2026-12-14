"""Pure decision rules: the song-only transcript skip and the per-format scoring."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from statistics import median

SONG_MIN_COVERAGE = 0.9
SONG_MAX_DURATION_S = 60
# Cheap transcription stops at 120 s; longer reels cost 25-50x more, so they are sorted without one.
TRANSCRIPT_MAX_S = 120
# A talking head is carried by what the creator says, so it needs at least this many words.
TALKING_MIN_WORDS = 20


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


@dataclass
class FormatScore:
    format: str
    n_reels: int
    median_comments: float
    threshold: float
    hits: int
    hit_rate: float


def score_creator(reels: list[dict], *, multiple: float = 20, min_hit_comments: int = 20,
                  min_reels: int = 3) -> list[FormatScore]:
    """Hit rate per format for one creator. Formats with fewer than min_reels are skipped.

    A hit is a reel with comments >= max(multiple x the format's median, min_hit_comments).
    """
    by_fmt = defaultdict(list)
    for r in reels:
        if r.get("format"):
            by_fmt[r["format"]].append(int(r.get("comments") or 0))
    scores = []
    for fmt, cs in by_fmt.items():
        if len(cs) < min_reels:
            continue
        med = float(median(cs))
        thr = max(multiple * med, float(min_hit_comments))
        hits = sum(c >= thr for c in cs)
        scores.append(FormatScore(fmt, len(cs), med, thr, hits, hits / len(cs)))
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
