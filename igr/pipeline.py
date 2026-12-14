"""One research run, end to end."""
from __future__ import annotations

import json
import math
import random
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field

from . import sources
from .classify import Classifier
from .db import DB, now
from .rules import TRANSCRIPT_MAX_S, best_format, score_creator, winners
from .treg import BudgetExceeded, Treg, TregError

DAY = 86400
MAX_PAGES_PER_QUERY = 15


@dataclass
class Settings:
    keywords: list[str] = field(default_factory=list)
    hashtags: list[str] = field(default_factory=list)
    target_creators: int = 30
    max_followers: int = 20_000
    initial_reels: int = 150
    max_reels: int = 1_000            # safety cap on the search pool
    window_start_days: int = 33
    window_end_days: int = 3
    min_reels: int = 3
    hit_multiple: float = 20
    min_hit_comments: int = 20
    song_skip: bool = True
    spot_check_share: float = 0.10
    spot_check_max_speech: float = 0.20
    profile_max_age_days: int = 7
    workers: int = 6
    max_cost_usd: float = 3.0
    classifier: str = "auto"
    db_path: str = "data/igr.sqlite"
    treg_token: str | None = field(default=None, repr=False)   # never stored


@dataclass
class Query:
    kind: str          # keyword | hashtag
    text: str
    cursor: str | None = None
    page: int = 0
    done: bool = False


class Run:
    def __init__(self, s: Settings, log=print):
        self.s, self.log = s, log
        self.db = DB(s.db_path)
        t = now()
        self.window_start = t - s.window_start_days * DAY
        self.window_end = t - s.window_end_days * DAY
        inputs = {k: v for k, v in asdict(s).items() if k != "treg_token"}
        self.run_id = self.db.start_run(inputs, self.window_start, self.window_end)
        self.treg = Treg(max_cost_usd=s.max_cost_usd, token=s.treg_token,
                         on_call=lambda e, st, c, cid: self.db.log_call(self.run_id, e, st, c, cid))
        self.queries = [Query("keyword", k) for k in s.keywords] + [Query("hashtag", h) for h in s.hashtags]
        self.pool: dict[str, dict] = {}            # shortcode -> discovery row, in discovery order
        self.queue: list[dict] = []                # unique creators in discovery order
        self._queued: set[str] = set()
        self.qualified: list[dict] = []
        self.classifier: Classifier | None = None
        self.budget_hit = False

    @classmethod
    def reopen(cls, db_path: str, run_id: int, log=print, classifier: str = "auto") -> "Run":
        """A finished run, ready to be re-sorted and re-scored from stored data. Makes no treg calls."""
        self = cls.__new__(cls)
        self.db, self.log, self.run_id = DB(db_path), log, run_id
        row = self.db.q("SELECT * FROM ig_research_runs WHERE run_id=?", (run_id,))[0]
        known = Settings.__dataclass_fields__
        self.s = Settings(**{k: v for k, v in json.loads(row["inputs_json"]).items() if k in known})
        self.s.classifier = classifier
        self.window_start, self.window_end = row["window_start"], row["window_end"]
        self.qualified = [dict(r) for r in self.db.q(
            """SELECT user_id, username, followers FROM ig_research_run_creators
               WHERE run_id=? AND status='qualified' ORDER BY queue_rank""", (run_id,))]
        self.pool, self.classifier = {}, None
        self.old_summary = json.loads(row["summary_json"] or "{}")
        self.old_ai_cost, self.treg_cost = row["ai_cost_usd"] or 0.0, row["treg_cost_usd"] or 0.0
        return self

    def resort(self) -> dict:
        """Sort every reel of a finished run again, then re-score it."""
        self.sort_formats(self.collect_reels(), again=True)
        self.db.x("DELETE FROM ig_research_run_scores WHERE run_id=?", (self.run_id,))
        summary = self.score(self.collect_reels())
        for k in ("status", "pool_reels", "treg_cost_usd", "treg_calls", "seconds"):
            if k in self.old_summary:
                summary[k] = self.old_summary[k]
        ai = self.old_ai_cost + self._ai_cost()
        summary["ai_cost_usd"] = round(ai, 4)
        self.db.x("UPDATE ig_research_runs SET ai_cost_usd=?, summary_json=? WHERE run_id=?",
                  (ai, json.dumps(summary), self.run_id))
        return summary

    # ------------------------------------------------------------------ main
    def execute(self) -> dict:
        t0 = time.time()
        status, error, summary = "done", None, None
        try:
            self.log(f"Run {self.run_id}: {len(self.queries)} queries, window "
                     f"{self.s.window_start_days}-{self.s.window_end_days} days ago")
            self.discover_until(self.s.initial_reels)
            if not self.budget_hit:
                self.qualify_creators()
            if not self.budget_hit:
                self.transcribe(self.collect_reels())
            # Format sorting and scoring cost no treg money, so they run on whatever was gathered.
            self.sort_formats(self.collect_reels())
            summary = self.score(self.collect_reels())
            if self.budget_hit:
                status, error = "stopped_budget", f"treg budget ${self.s.max_cost_usd:.2f} reached; results are partial"
                summary["status"] = status
                self.log(f"Stopped early: {error}")
        except Exception as e:  # keep the run row honest, then re-raise
            status, error = "failed", f"{type(e).__name__}: {e}"
            self.db.finish_run(self.run_id, status, self.treg.spent_usd, self._ai_cost(), None, error)
            raise
        if summary is None:
            summary = {"run_id": self.run_id, "status": status, "error": error}
        summary.update(treg_cost_usd=round(self.treg.spent_usd, 4), treg_calls=self.treg.calls,
                       ai_cost_usd=round(self._ai_cost(), 4), seconds=round(time.time() - t0))
        self.db.finish_run(self.run_id, status, self.treg.spent_usd, self._ai_cost(), summary, error)
        return summary

    def _ai_cost(self):
        return self.classifier.cost_usd if self.classifier else 0.0

    # ------------------------------------------------------------- discovery
    def _fetch_page(self, q: Query):
        try:
            if q.kind == "keyword":
                rows, nxt = sources.search_reels(self.treg, q.text, q.cursor)
            else:
                rows, nxt = sources.hashtag_reels(self.treg, q.text, q.cursor)
        except BudgetExceeded:
            self.budget_hit = True
            rows, nxt = [], None
        except TregError as e:
            self.log(f"  search '{q.text}' failed: {e}")
            rows, nxt = [], None
        q.page += 1
        q.cursor, q.done = nxt, nxt is None or q.page >= MAX_PAGES_PER_QUERY
        return q, rows

    def discover_round(self) -> int:
        """Fetch one more page for every open query; merge results round-robin by rank."""
        open_q = [q for q in self.queries if not q.done]
        if not open_q:
            return 0
        with ThreadPoolExecutor(self.s.workers) as ex:
            results = list(ex.map(self._fetch_page, open_q))
        added, depth = 0, max((len(r) for _, r in results), default=0)
        new_by_q = {id(q): 0 for q, _ in results}
        for pos in range(depth):
            for q, rows in results:
                if pos >= len(rows) or len(self.pool) >= self.s.max_reels:
                    continue
                r = rows[pos]
                if r["shortcode"] in self.pool:
                    continue
                self.pool[r["shortcode"]] = r
                added += 1
                new_by_q[id(q)] += 1
                self.db.x("""INSERT OR IGNORE INTO ig_research_discovery
                             (run_id, shortcode, username, query, query_type, page, position, comments, views)
                             VALUES (?,?,?,?,?,?,?,?,?)""",
                          (self.run_id, r["shortcode"], r["username"], q.text, q.kind, q.page, pos,
                           r.get("comments"), r.get("views")))
                key = r["username"].lower()
                if key not in self._queued:
                    self._queued.add(key)
                    self.queue.append({"username": r["username"], "user_id": r.get("user_id"),
                                       "rank": len(self.queue) + 1})
        for q, _ in results:            # repeated pages would cost money without adding reels
            if new_by_q[id(q)] == 0 and len(self.pool) < self.s.max_reels:
                q.done = True
        self.log(f"  search: +{added} reels, pool {len(self.pool)}, {len(self.queue)} creators, "
                 f"{sum(not q.done for q in self.queries)} queries with more pages  (${self.treg.spent_usd:.3f})")
        return added

    def discover_until(self, n_reels: int):
        self.log(f"Searching for the first {n_reels} reels")
        while len(self.pool) < n_reels and len(self.pool) < self.s.max_reels and not self.budget_hit:
            if not self.discover_round() and all(q.done for q in self.queries):
                break

    # --------------------------------------------------------- qualification
    def _check(self, c: dict) -> dict:
        s = self.s
        res = {"username": c["username"], "rank": c["rank"], "user_id": None, "status": "error",
               "followers": None, "reels_in_window": None, "note": None}
        try:
            row = self.db.get_creator(c["username"])
            fresh = row and row["profile_fetched_at"] and now() - row["profile_fetched_at"] < s.profile_max_age_days * DAY
            if fresh:
                p = dict(row)
            else:
                p = sources.profile(self.treg, c["username"])
                if not p:
                    res["status"] = "not_found"
                    return res
                self.db.upsert_creator(p)
            res.update(user_id=p["user_id"], followers=p.get("followers"))
            if p.get("is_private"):
                res["status"] = "private"
            elif p.get("followers") is None:
                res["note"] = "no follower count"
            elif p["followers"] >= s.max_followers:
                res["status"] = "over_cap"
            else:
                reels = sources.user_reels_in_window(self.treg, p["user_id"], self.window_start, self.window_end)
                if reels:
                    self.db.upsert_reels(reels)
                res["reels_in_window"] = len(reels)
                res["status"] = "qualified" if len(reels) >= s.min_reels else "too_few_reels"
        except BudgetExceeded:
            self.budget_hit = True
            res["status"], res["note"] = "not_checked", "run budget reached"
        except TregError as e:
            res["note"] = str(e)[:200]
        except Exception as e:      # e.g. a bad row; record it and carry on
            res["note"] = f"{type(e).__name__}: {e}"[:200]
        return res

    def _record(self, r: dict):
        self.db.x("""INSERT OR REPLACE INTO ig_research_run_creators
                     (run_id, username, user_id, queue_rank, status, followers, reels_in_window, note)
                     VALUES (?,?,?,?,?,?,?,?)""",
                  (self.run_id, r["username"], r["user_id"], r["rank"], r["status"], r["followers"],
                   r["reels_in_window"], r["note"]))

    def qualify_creators(self):
        s = self.s
        self.log(f"Checking creators until {s.target_creators} qualify "
                 f"(under {s.max_followers:,} followers, at least {s.min_reels} reels in the window)")
        checked = 0
        while len(self.qualified) < s.target_creators and not self.budget_hit:
            pending = self.queue[checked:]
            if not pending:
                if len(self.pool) >= s.max_reels or all(q.done for q in self.queries) or self.budget_hit:
                    self.log(f"  search exhausted: {len(self.qualified)} creators qualified")
                    break
                self.discover_round()
                continue
            need = s.target_creators - len(self.qualified)
            batch = pending[:max(1, min(s.workers, need * 2))]
            with ThreadPoolExecutor(s.workers) as ex:
                results = list(ex.map(self._check, batch))
            checked += len(batch)
            for r in sorted(results, key=lambda r: r["rank"]):
                if r["status"] == "qualified" and r["user_id"] in {q["user_id"] for q in self.qualified}:
                    r["status"], r["note"] = "duplicate", "same account under another username"
                if r["status"] == "qualified" and len(self.qualified) >= s.target_creators:
                    r["status"], r["note"] = "not_needed", "target already reached"
                self._record(r)
                if r["status"] == "qualified":
                    self.qualified.append(r)
            self.log(f"  checked {checked} creators, {len(self.qualified)} qualified  (${self.treg.spent_usd:.3f})")
        for c in self.queue[checked:]:
            self._record({"username": c["username"], "user_id": c.get("user_id"), "rank": c["rank"],
                          "status": "not_checked", "followers": None, "reels_in_window": None, "note": None})

    def collect_reels(self) -> list[dict]:
        out = []
        for c in self.qualified:
            out += [dict(r) for r in self.db.reels_for(c["user_id"], self.window_start, self.window_end)]
        return out

    # ------------------------------------------------------------ transcripts
    def _transcribe_one(self, r: dict):
        try:
            text, st = sources.transcript(self.treg, r["shortcode"])
        except BudgetExceeded:
            self.budget_hit = True
            return r["shortcode"], None, "budget"
        except TregError:
            text, st = None, "failed"
        self.db.set_transcript(r["shortcode"], text, st)
        return r["shortcode"], text, st

    def _transcribe_many(self, reels: list[dict]):
        if not reels:
            return []
        with ThreadPoolExecutor(self.s.workers) as ex:
            return list(ex.map(self._transcribe_one, reels))

    def transcribe(self, reels: list[dict]):
        s = self.s
        todo = [r for r in reels if r.get("transcript_status") in (None, "failed")
                or (r.get("transcript_status") == "skipped_song" and not s.song_skip)]
        too_long = [r for r in todo if (r.get("duration") or 0) > TRANSCRIPT_MAX_S]
        todo = [r for r in todo if (r.get("duration") or 0) <= TRANSCRIPT_MAX_S]
        spoken = [r for r in todo if not (s.song_skip and r.get("song_only"))]
        songs = [r for r in todo if s.song_skip and r.get("song_only") and r.get("transcript_status") != "skipped_song"]
        cached = len(reels) - len(todo) - len(too_long)
        self.log(f"Transcripts: {len(reels)} reels, {cached} already stored, {len(spoken)} to transcribe, "
                 f"{len(songs)} song-only skipped, {len(too_long)} over {TRANSCRIPT_MAX_S}s skipped")
        for r in songs:
            self.db.set_transcript(r["shortcode"], None, "skipped_song")
        for r in too_long:
            self.db.set_transcript(r["shortcode"], None, "too_long")

        if songs:   # spot check: do the skipped reels really have no speech?
            rng = random.Random(self.run_id)
            sample = rng.sample(songs, max(1, math.ceil(len(songs) * s.spot_check_share)))
            done = self._transcribe_many(sample)
            checked = [(r, t, st) for r, (_, t, st) in zip(sample, done) if st in ("ok", "none")]
            with_text = [dict(r, transcript=t) for r, t, st in checked if st == "ok"]
            ids = {r["shortcode"] for r in with_text}
            speaks = self._classifier().creator_speaks(with_text) if with_text else {}
            n_speak = sum(1 for k, v in speaks.items() if v and k in ids)
            if with_text and not speaks:
                share = 1.0         # couldn't judge: be safe and transcribe the rest
                self.log("  spot check: speech check failed, transcribing all skipped reels")
            else:
                share = n_speak / len(checked) if checked else 0.0
                self.log(f"  spot check: {n_speak} of {len(checked)} skipped reels have speech ({share:.0%})")
            if share > s.spot_check_max_speech and not self.budget_hit:
                rest = [r for r in songs if r not in sample]
                self.log(f"  over {s.spot_check_max_speech:.0%}: transcribing the other {len(rest)} skipped reels")
                spoken += rest

        results = self._transcribe_many(spoken)
        n_ok = sum(st == "ok" for _, _, st in results)
        n_none = sum(st == "none" for _, _, st in results)
        n_fail = sum(st == "failed" for _, _, st in results)
        self.log(f"  transcripts: {n_ok} with speech, {n_none} without, {n_fail} failed  (${self.treg.spent_usd:.3f})")

    # ---------------------------------------------------------------- formats
    def _classifier(self) -> Classifier:
        if not self.classifier:
            self.classifier = Classifier(backend=self.s.classifier, log=self.log)
            self.log(f"  AI backend: {self.classifier.backend}")
        return self.classifier

    def sort_formats(self, reels: list[dict], again: bool = False):
        todo = [r for r in reels if again or not r.get("format")]
        self.log(f"Formats: {len(reels) - len(todo)} reels already sorted, {len(todo)} to sort")
        if not todo:
            return
        clf = self._classifier()
        new = []

        def on_new(name, desc):
            self.db.add_format(name, desc, self.run_id)
            new.append(name)

        result = clf.classify(todo, self.db.formats(), on_new_format=on_new)
        left = [r for r in todo if r["shortcode"] not in result]
        if left:                             # a batch failed or skipped a reel: one more try
            result.update(clf.classify(left, self.db.formats(), on_new_format=on_new))
        for sc, (fmt, reason) in result.items():
            self.db.set_format(sc, fmt, reason)
        missing = len(todo) - len(result)
        self.log(f"  sorted {len(result)} reels, {missing} left unsorted, new formats: {', '.join(new) or 'none'}"
                 f"  (AI ${clf.cost_usd:.4f})")

    # ---------------------------------------------------------------- scoring
    def score(self, reels: list[dict]) -> dict:
        s = self.s
        by_user: dict[str, list[dict]] = {}
        for r in reels:
            by_user.setdefault(r["user_id"], []).append(r)
        creators, best_by = [], {}
        for c in self.qualified:
            scores = score_creator(by_user.get(c["user_id"], []), multiple=s.hit_multiple,
                                   min_hit_comments=s.min_hit_comments, min_reels=s.min_reels)
            best = best_format(scores)
            best_by[c["username"]] = best.format if best else None
            for sc in scores:
                self.db.x("""INSERT OR REPLACE INTO ig_research_run_scores
                             (run_id, user_id, format, n_reels, median_comments, threshold, hits, hit_rate, is_best)
                             VALUES (?,?,?,?,?,?,?,?,?)""",
                          (self.run_id, c["user_id"], sc.format, sc.n_reels, sc.median_comments, sc.threshold,
                           sc.hits, sc.hit_rate, int(best is sc)))
            creators.append({
                "username": c["username"], "followers": c["followers"], "reels": len(by_user.get(c["user_id"], [])),
                "best_format": best.format if best else None,
                "hit_rate": round(best.hit_rate, 3) if best else 0.0,
                "hits": best.hits if best else 0, "n_in_format": best.n_reels if best else 0,
                "median_comments": best.median_comments if best else None,
                "scored_formats": len(scores),
            })
        top, counts = winners(best_by)
        return {
            "run_id": self.run_id, "status": "done",
            "creators_qualified": len(self.qualified), "creators_target": s.target_creators,
            "creators_checked": self.db.q("SELECT COUNT(*) n FROM ig_research_run_creators WHERE run_id=? AND status!='not_checked'",
                                          (self.run_id,))[0]["n"],
            "pool_reels": len(self.pool), "reels_scored": len(reels),
            "creators_with_no_hit": sum(1 for v in best_by.values() if v is None),
            "winning_formats": top, "best_format_counts": dict(counts.most_common()),
            "creators": creators,
        }
