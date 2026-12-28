"""Writes a run's results to runs/run_<id>/ and prints a short summary."""
from __future__ import annotations

import csv
import json
import os

from .db import DB


def write(db: DB, summary: dict, out_root: str = "runs") -> str:
    rid = summary["run_id"]
    d = os.path.join(out_root, f"run_{rid}")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "summary.json"), "w") as f:
        json.dump(summary, f, indent=2, ensure_ascii=False)

    _csv(os.path.join(d, "creators.csv"), db.q(
        """SELECT queue_rank, username, status, followers, reels_in_window, note
           FROM ig_research_run_creators WHERE run_id=? ORDER BY queue_rank""", (rid,)))
    _csv(os.path.join(d, "format_scores.csv"), db.q(
        """SELECT c.username, s.format, s.n_reels, s.median_comments, s.threshold, s.hits,
                  ROUND(s.hit_rate, 3) AS hit_rate, s.is_best
           FROM ig_research_run_scores s JOIN ig_research_creators c USING (user_id)
           WHERE s.run_id=? ORDER BY c.username, s.hit_rate DESC""", (rid,)))
    run = db.q("SELECT window_start, window_end, inputs_json FROM ig_research_runs WHERE run_id=?", (rid,))[0]
    per_creator = json.loads(run["inputs_json"] or "{}").get("reels_per_creator") or 1_000_000
    # Each creator's latest reels in the window, as scored.
    _csv(os.path.join(d, "reels.csv"), db.q(
        """SELECT username, shortcode, posted, views, likes, comments, seconds, audio_type, audio_title, song_only,
                  transcript_status, content_pattern, format, delivery, format_reason,
                  comments_read, link_asks, guide_asks, real_talk, low_effort, good_share, caption FROM (
             SELECT c.username, r.shortcode, datetime(r.taken_at,'unixepoch') AS posted, r.taken_at, r.views, r.likes,
                    r.comments, ROUND(r.duration) AS seconds, r.audio_type, r.audio_title, r.song_only,
                    r.transcript_status, r.content_pattern, r.format, r.delivery, r.format_reason,
                    r.comments_read, r.c_link AS link_asks, r.c_guide AS guide_asks, r.c_talk AS real_talk,
                    r.c_low AS low_effort,
                    CASE WHEN r.comments_read >= 5
                         THEN ROUND(1.0 * (r.c_link + r.c_guide + r.c_talk) / r.comments_read, 2) END AS good_share,
                    substr(replace(r.caption, char(10), ' '), 1, 120) AS caption,
                    ROW_NUMBER() OVER (PARTITION BY r.user_id ORDER BY r.taken_at DESC) AS n
             FROM ig_research_reels r JOIN ig_research_creators c USING (user_id)
             JOIN ig_research_run_creators rc ON rc.run_id=? AND rc.user_id=r.user_id AND rc.status='qualified'
             WHERE r.taken_at BETWEEN ? AND ?)
           WHERE n <= ? ORDER BY username, taken_at""", (rid, run["window_start"], run["window_end"], per_creator)))

    with open(os.path.join(d, "report.md"), "w") as f:
        f.write(markdown(summary))
    return d


def _csv(path, rows):
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        if rows:
            w.writerow(rows[0].keys())
            w.writerows([tuple(r) for r in rows])


def markdown(s: dict) -> str:
    if "creators" not in s:
        return f"# Run {s['run_id']}\n\nStatus: {s.get('status')}\n\n{s.get('error') or ''}\n"
    win = ", ".join(s["winning_formats"]) or "none (no creator had a hit)"
    lines = [
        f"# Run {s['run_id']}: winning format {win}",
        "",
        f"- Creators: {s['creators_qualified']} of {s['creators_target']} qualified "
        f"({s['creators_checked']} checked), {s['creators_with_no_hit']} with no hit in any format",
        f"- Reels: {s['pool_reels']} in the search pool, {s['reels_scored']} scored",
        f"- Comment check: {s.get('reels_dropped_for_comments', 0)} reels over the comment bar were not hits because "
        f"too few comments were link/app asks, guide asks or real talk; {s.get('hits_comments_unread', 0)} hits "
        f"counted without a comment check (comments couldn't be read)",
        f"- Cost: treg ${s['treg_cost_usd']:.3f} over {s['treg_calls']} calls, AI ${s['ai_cost_usd']:.4f}, "
        f"{s['seconds']}s",
        "",
        "## Creators per best format",
        "",
        "| Format | Creators |",
        "|---|---|",
        *[f"| {f} | {n} |" for f, n in s["best_format_counts"].items()],
        "",
        *_by_search(s),
        "## Each creator",
        "",
        "| Creator | Followers | Reels | Best format | Hits | Hit rate | Median comments |",
        "|---|---|---|---|---|---|---|",
    ]
    for c in sorted(s["creators"], key=lambda c: (-c["hit_rate"], c["username"])):
        lines.append(f"| @{c['username']} | {c['followers']:,} | {c['reels']} | {c['best_format'] or 'no hit'} | "
                     f"{c['hits']}/{c['n_in_format']} | {c['hit_rate']:.0%} | "
                     f"{'' if c['median_comments'] is None else c['median_comments']} |")
    return "\n".join(lines) + "\n"


def _by_search(s: dict) -> list[str]:
    rows = s.get("per_query")
    if not rows:
        return []
    target = s.get("creators_per_query") or "-"
    out = ["## By search", "",
           "Each creator counts under every keyword or hashtag whose results she showed up in.", "",
           "| Search | Qualified | Target | With a hit | Best formats |", "|---|---|---|---|---|"]
    for q in sorted(rows, key=lambda q: (-q["with_hit"], -q["qualified"], q["query"])):
        name = ("#" if q["type"] == "hashtag" else "") + q["query"]
        counts = " · ".join(f"{f} {n}" for f, n in q["best_format_counts"].items())
        out.append(f"| {name} | {q['qualified']} | {target} | {q['with_hit']} | {counts} |")
    return out + [""]


def print_summary(s: dict, out_dir: str):
    print()
    if "creators" not in s:
        print(f"Run {s['run_id']} ended: {s.get('status')} {s.get('error') or ''}")
    else:
        win = ", ".join(s["winning_formats"]) or "none"
        print(f"Winning format: {win}")
        print(f"  creators per best format: {s['best_format_counts']}")
        print(f"  {s['creators_qualified']}/{s['creators_target']} creators qualified, "
              f"{s['creators_with_no_hit']} with no hit")
    print(f"  cost: treg ${s.get('treg_cost_usd', 0):.3f} ({s.get('treg_calls', 0)} calls), "
          f"AI ${s.get('ai_cost_usd', 0):.4f}, {s.get('seconds', 0)}s")
    print(f"  results: {out_dir}/")
