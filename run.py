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
    p.add_argument("--creators", type=int, default=d.target_creators, help="creators to qualify")
    p.add_argument("--max-followers", type=int, default=d.max_followers)
    p.add_argument("--initial-reels", type=int, default=d.initial_reels, help="reels to pool before checking creators")
    p.add_argument("--max-reels", type=int, default=d.max_reels, help="safety cap on the search pool")
    p.add_argument("--window", type=int, nargs=2, default=[d.window_start_days, d.window_end_days],
                   metavar=("FROM_DAYS", "TO_DAYS"), help="reels posted between these many days ago")
    p.add_argument("--min-reels", type=int, default=d.min_reels)
    p.add_argument("--hit-multiple", type=float, default=d.hit_multiple)
    p.add_argument("--min-hit-comments", type=int, default=d.min_hit_comments)
    p.add_argument("--no-song-skip", action="store_true", help="transcribe song-only reels too")
    p.add_argument("--workers", type=int, default=d.workers)
    p.add_argument("--max-cost", type=float, default=d.max_cost_usd, help="stop when treg spend reaches this (USD)")
    p.add_argument("--classifier", choices=["auto", "api", "cli"], default=d.classifier)
    p.add_argument("--db", default=os.path.join(HERE, "data", "igr.sqlite"))
    a = p.parse_args(argv)
    if not a.keywords and not a.hashtags:
        p.error("give at least one --keywords or --hashtags")

    os.makedirs(os.path.dirname(a.db), exist_ok=True)
    s = Settings(keywords=a.keywords, hashtags=[h.lstrip("#") for h in a.hashtags], target_creators=a.creators,
                 max_followers=a.max_followers, initial_reels=a.initial_reels, max_reels=a.max_reels,
                 window_start_days=a.window[0], window_end_days=a.window[1], min_reels=a.min_reels,
                 hit_multiple=a.hit_multiple, min_hit_comments=a.min_hit_comments, song_skip=not a.no_song_skip,
                 workers=a.workers, max_cost_usd=a.max_cost, classifier=a.classifier, db_path=a.db)
    run = Run(s)
    summary = run.execute()
    out = report.write(run.db, summary, os.path.join(HERE, "runs"))
    report.print_summary(summary, out)


if __name__ == "__main__":
    main()
