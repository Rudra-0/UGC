#!/usr/bin/env python3
"""Run one niche end to end.

Example:
  python3 run.py --keywords "skincare routine india" "skincare hindi" --hashtags skincareindia desiskincare
"""
from __future__ import annotations

import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from igr import report  # noqa: E402
from igr.pipeline import Run, Settings  # noqa: E402


def main(argv=None):
    d = Settings()
    p = argparse.ArgumentParser(description="Find the reel format that wins for the most small creators in a niche.")
    p.add_argument("--keywords", nargs="*", default=[], help="search phrases (prompts)")
    p.add_argument("--hashtags", nargs="*", default=[], help="hashtags, with or without #")
    p.add_argument("--creators-per-search", type=int, default=d.creators_per_query,
                   help="qualified creators each keyword and hashtag needs (a creator counts for every search "
                        "she showed up in); 0 = use one shared --creators total instead")
    p.add_argument("--creators", type=int, default=d.target_creators,
                   help="shared total of creators to qualify; only used with --creators-per-search 0")
    p.add_argument("--max-followers", type=int, default=d.max_followers)
    p.add_argument("--initial-reels", type=int, default=d.initial_reels, help="reels to pool before checking creators")
    p.add_argument("--max-reels", type=int, default=d.max_reels, help="cap on the search pool (0 = no cap)")
    p.add_argument("--window", type=int, nargs=2, default=[d.window_start_days, d.window_end_days],
                   metavar=("FROM_DAYS", "TO_DAYS"), help="reels posted between these many days ago")
    p.add_argument("--reels-per-creator", type=int, default=d.reels_per_creator,
                   help="use only each creator's latest N reels in the window")
    p.add_argument("--min-reels", type=int, default=d.min_reels)
    p.add_argument("--min-hit-comments", type=int, default=d.min_hit_comments, help="a hit needs this many comments")
    p.add_argument("--hit-multiple", type=float, default=d.hit_multiple,
                   help="...and this many times the format's median (0 = off)")
    p.add_argument("--min-good-share", type=float, default=d.min_good_share,
                   help="...and at least this share of its comments asking for the link/app or a guide, or real "
                        "talk (0 = off, no comments read)")
    p.add_argument("--comments-per-reel", type=int, default=d.comments_per_reel,
                   help="comments read from each reel over the comment bar")
    p.add_argument("--any-creator", action="store_true",
                   help="skip the check that a creator is a woman who talks on camera")
    p.add_argument("--min-talking-head", type=float, default=d.min_talking_head_share,
                   help="share of a creator's reels that must be talking head (0 = off)")
    p.add_argument("--speech-sample", type=int, default=d.speech_sample,
                   help="newest reels transcribed first to check she speaks (0 = off)")
    p.add_argument("--min-speech", type=int, default=d.min_speech_in_sample,
                   help="...she must speak (20+ words) in at least this many of them")
    p.add_argument("--no-song-skip", action="store_true", help="transcribe song-only reels too")
    p.add_argument("--workers", type=int, default=d.workers)
    p.add_argument("--max-cost", type=float, default=d.max_cost_usd, help="stop when treg spend reaches this (USD)")
    p.add_argument("--resume", type=int, default=0, metavar="RUN_ID",
                   help="continue that run's search pool and creator checks instead of searching again")
    p.add_argument("--classifier", choices=["auto", "api", "cli"], default=d.classifier)
    p.add_argument("--db", default=os.path.join(HERE, "data", "igr.sqlite"))
    a = p.parse_args(argv)
    if not a.keywords and not a.hashtags:
        p.error("give at least one --keywords or --hashtags")

    os.makedirs(os.path.dirname(a.db), exist_ok=True)
    s = Settings(keywords=a.keywords, hashtags=[h.lstrip("#") for h in a.hashtags], target_creators=a.creators,
                 creators_per_query=a.creators_per_search,
                 max_followers=a.max_followers, initial_reels=a.initial_reels, max_reels=a.max_reels,
                 window_start_days=a.window[0], window_end_days=a.window[1],
                 reels_per_creator=a.reels_per_creator, min_reels=a.min_reels,
                 hit_multiple=a.hit_multiple, min_hit_comments=a.min_hit_comments,
                 min_good_share=a.min_good_share, comments_per_reel=a.comments_per_reel,
                 woman_on_camera=not a.any_creator, min_talking_head_share=a.min_talking_head, song_skip=not a.no_song_skip,
                 speech_sample=a.speech_sample, min_speech_in_sample=a.min_speech,
                 workers=a.workers, max_cost_usd=a.max_cost, classifier=a.classifier, db_path=a.db,
                 resume_from=a.resume)
    run = Run(s)
    summary = run.execute()
    out = report.write(run.db, summary, os.path.join(HERE, "runs"))
    report.print_summary(summary, out)


if __name__ == "__main__":
    main()
