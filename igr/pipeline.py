"""One research run, end to end."""
from __future__ import annotations

import json
import math
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
from dataclasses import asdict, dataclass, field

from . import sources
from .classify import Classifier
from .db import DB, now
from .rules import (TRANSCRIPT_MAX_S, best_format, latest_reels, score_creator, speech_verdict, winners,
                    woman_from_note, woman_verdict)
from .treg import BudgetExceeded, Treg, TregError

DAY = 86400
MAX_PAGES_PER_QUERY = 15


@dataclass
class Settings:
    keywords: list[str] = field(default_factory=list)
    hashtags: list[str] = field(default_factory=list)
    creators_per_query: int = 30      # each keyword and hashtag needs this many qualified creators of its own;
                                      # a creator counts for every search she showed up in. 0 = off: use the
                                      # single shared target_creators instead (older runs worked that way)
    target_creators: int = 30         # only used when creators_per_query is 0
    max_followers: int = 20_000
    initial_reels: int = 150
    max_reels: int = 0                # cap on the search pool; 0 = no cap (the spend cap still stops a run)
    window_start_days: int = 60       # never look at reels older than about 2 months
    window_end_days: int = 3          # the last 3 days are left out so comment counts can settle
    reels_per_creator: int = 30       # only each creator's latest 30 reels in the window
    min_reels: int = 3
    woman_on_camera: bool = True      # a woman must be the main person in her reel covers (not whether she talks)
    covers_to_check: int = 5          # her newest reels' covers that Claude looks at
    min_talking_head_share: float = 0.5   # at least this share of her reels must be talking head; 0 = off
    speech_sample: int = 5            # before buying all her reels' transcripts, transcribe her newest 5...
    min_speech_in_sample: int = 2     # ...and drop her unless she speaks (20+ words) in at least 2 of them
    hit_multiple: float = 0           # 0 = off: a hit is just min_hit_comments or more
    min_hit_comments: int = 150
    min_good_share: float = 0.0       # off: comments are not read or sorted. Set e.g. 0.5 to make a hit also need
                                      # that share of link/app asks, guide asks or real talk
    comments_per_reel: int = 45       # comments read from each reel over the comment bar
    song_skip: bool = True
    spot_check_share: float = 0.10
    spot_check_max_speech: float = 0.20
    profile_max_age_days: int = 7
    workers: int = 6
    max_cost_usd: float = 4.0
    resume_from: int = 0              # continue an earlier run's search pool and creator checks; 0 = fresh run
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
        self._checked = 0                          # creators taken from the queue so far
        self._spare: list[dict] = []               # qualified after the target was full: used first on a refill
        self._done_users: set[str] = set()         # creators taken from the queue (lower-case usernames)
        self._q_users: dict[tuple, set[str]] = {}  # (kind, text) of a search -> creators it found
        self._user_q: dict[str, set[tuple]] = {}   # creator -> the searches that found her
        self.classifier: Classifier | None = None
        self.budget_hit = False                    # no more treg calls: spend cap reached, or stopped by the user
        self.stopped = False
        self._sorting = False
        self._skip_sort = threading.Event()

    @classmethod
    def reopen(cls, db_path: str, run_id: int, log=print, classifier: str = "auto") -> "Run":
        """A finished run, ready to be re-sorted and re-scored from stored data. Makes no treg calls."""
        self = cls.__new__(cls)
        self.db, self.log, self.run_id = DB(db_path), log, run_id
        row = self.db.q("SELECT * FROM ig_research_runs WHERE run_id=?", (run_id,))[0]
        known = Settings.__dataclass_fields__
        inputs = json.loads(row["inputs_json"])
        self.s = Settings(**{k: v for k, v in inputs.items() if k in known})
        self.s.creators_per_query = inputs.get("creators_per_query", 0)   # runs before it had one shared target
        self.s.classifier = classifier
        self.window_start, self.window_end = row["window_start"], row["window_end"]
        self.qualified = [dict(r) for r in self.db.q(
            """SELECT user_id, username, followers FROM ig_research_run_creators
               WHERE run_id=? AND status='qualified' ORDER BY queue_rank""", (run_id,))]
        self.pool, self.classifier = {}, None
        self.stopped, self._sorting, self._skip_sort = False, False, threading.Event()
        self.old_summary = json.loads(row["summary_json"] or "{}")
        self.old_ai_cost, self.treg_cost = row["ai_cost_usd"] or 0.0, row["treg_cost_usd"] or 0.0
        return self

    def resort(self) -> dict:
        """Sort every reel of a finished run again, then re-score it."""
        self.sort_formats(self.collect_reels(), again=True)
        self.sort_comments(self.collect_reels(), again=True)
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
    def request_stop(self):
        """End the run early, from any thread. No new treg calls are made; calls already out finish.

        The creators found so far are still sorted and scored. Called again, or while formats are being
        sorted, it also ends the sorting after the current batch and scores what is labelled."""
        if self.stopped or self._sorting:
            self._skip_sort.set()
            self.log("Stop: ending the sorting after the current batch, then scoring")
        else:
            self.log("Stop: no more searching or checking; sorting and scoring what was found")
        self.stopped = self.budget_hit = True
        self.treg.stop.set()

    def execute(self) -> dict:
        t0 = time.time()
        status, error, summary = "done", None, None
        try:
            self.log(f"Run {self.run_id}: {len(self.queries)} queries, each creator's latest "
                     f"{self.s.reels_per_creator} reels from {self.s.window_start_days}-{self.s.window_end_days} days ago")
            if self.s.resume_from:
                self.resume(self.s.resume_from)
            else:
                self.discover_until(self.s.initial_reels)
            self.find_creators()
            if not self.budget_hit:
                self.read_comments(self.collect_reels())
            # Sorting and scoring cost no treg money, so they run on whatever was gathered.
            self.sort_formats(self.collect_reels())
            self.sort_comments(self.collect_reels())
            summary = self.score(self.collect_reels())
            if self.stopped:
                status, error = "stopped", "stopped by user; results are partial"
                summary["status"] = status
                self.log("Stopped by user; results are partial")
            elif self.budget_hit:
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

    def _pool_full(self) -> bool:
        return bool(self.s.max_reels) and len(self.pool) >= self.s.max_reels

    def discover_round(self, only: list[Query] | None = None) -> int:
        """Fetch one more page for every open query (or only those given); merge results round-robin by rank."""
        open_q = [q for q in (self.queries if only is None else only) if not q.done]
        if not open_q:
            return 0
        with ThreadPoolExecutor(self.s.workers) as ex:
            results = list(ex.map(self._fetch_page, open_q))
        added, depth = 0, max((len(r) for _, r in results), default=0)
        new_by_q = {id(q): 0 for q, _ in results}
        for pos in range(depth):
            for q, rows in results:
                if pos >= len(rows) or self._pool_full():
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
                self._note(r["username"], q.kind, q.text)
                key = r["username"].lower()
                if key not in self._queued:
                    self._queued.add(key)
                    self.queue.append({"username": r["username"], "user_id": r.get("user_id"),
                                       "rank": len(self.queue) + 1})
        for q, _ in results:            # repeated pages would cost money without adding reels
            if new_by_q[id(q)] == 0 and not self._pool_full():
                q.done = True
        self.log(f"  search: +{added} reels, pool {len(self.pool)}, {len(self.queue)} creators, "
                 f"{sum(not q.done for q in self.queries)} queries with more pages  (${self.treg.spent_usd:.3f})")
        return added

    def discover_until(self, n_reels: int):
        self.log(f"Searching for the first {n_reels} reels")
        while len(self.pool) < n_reels and not self._pool_full() and not self.budget_hit:
            if not self.discover_round() and all(q.done for q in self.queries):
                break

    # ---------------------------------------------------- targets per search
    def _note(self, username: str, kind: str, text: str):
        u = username.lower()
        self._q_users.setdefault((kind, text), set()).add(u)
        self._user_q.setdefault(u, set()).add((kind, text))

    def _need(self, key: tuple) -> int:
        """Qualified creators this search is still short of."""
        users = self._q_users.get(key, set())
        have = sum(1 for c in self.qualified if c["username"].lower() in users)
        return max(0, self.s.creators_per_query - have)

    def _short(self) -> list[Query]:
        return [q for q in self.queries if self._need((q.kind, q.text))]

    def _target_met(self) -> bool:
        if not self.s.creators_per_query:
            return len(self.qualified) >= self.s.target_creators
        return not self._short()

    def _wanted(self, c: dict) -> bool:
        """Would one more qualified creator like her help? With a target per search: only if a search she
        showed up in is still short."""
        if not self.s.creators_per_query:
            return len(self.qualified) < self.s.target_creators
        return any(self._need(k) for k in self._user_q.get(c["username"].lower(), ()))

    def _pending(self) -> list[dict]:
        return [c for c in self.queue if c["username"].lower() not in self._done_users]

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
                reels = sources.user_reels_in_window(self.treg, p["user_id"], self.window_start, self.window_end,
                                                     limit=s.reels_per_creator)
                if reels:
                    self.db.upsert_reels(reels)
                res["reels_in_window"] = len(reels)
                res["status"] = "qualified" if len(reels) >= s.min_reels else "too_few_reels"
                if res["status"] == "qualified" and s.woman_on_camera:
                    self._cover_check(p, reels, res)
                if res["status"] == "qualified" and s.min_talking_head_share > 0 and s.speech_sample > 0:
                    self._speech_check(p, reels, res)
        except BudgetExceeded:
            self.budget_hit = True
            res["status"], res["note"] = "not_checked", "run budget reached"
        except TregError as e:
            res["note"] = str(e)[:200]
        except Exception as e:      # e.g. a bad row; record it and carry on
            res["note"] = f"{type(e).__name__}: {e}"[:200]
        return res

    def _cover_check(self, p: dict, reels: list[dict], res: dict):
        """Claude looks at the covers of her newest reels: is a woman the main person? Cached for 30 days.

        Only who is in them is judged here; whether she talks comes from her transcripts (_speech_check)."""
        fresh = p.get("on_camera_note") and p.get("on_camera_at") and now() - p["on_camera_at"] < 30 * DAY
        ok = woman_from_note(p["on_camera_note"]) if fresh else None
        if ok is not None:
            note = p["on_camera_note"]
        else:
            imgs = [sources.download(r["cover_url"]) for r in reels[:self.s.covers_to_check * 2] if r.get("cover_url")]
            imgs = [i for i in imgs if i][:self.s.covers_to_check]
            if not imgs:
                res["status"], res["note"] = "error", "cover images couldn't be downloaded"
                return
            covers = self._classifier().check_covers(imgs)
            if covers is None:
                res["status"], res["note"] = "error", "cover check (AI) failed"
                return
            ok, note = woman_verdict(covers)
            note += ": " + "; ".join((c.get("what") or "")[:60] for c in covers)
            self.db.set_on_camera(p["user_id"], ok, note[:500])
        if not ok:
            res["status"] = "not_woman"
        res["note"] = note[:300]

    def _speech_check(self, p: dict, reels: list[dict], res: dict):
        """Transcribe her newest few reels and drop her if she barely speaks in them.

        Transcripts are stored, so the ones bought here are not bought again later. Song-only reels count as
        silent without a transcript; reels too long to transcribe cheaply are left out of the judgement.
        A budget stop raises BudgetExceeded to _check."""
        s = self.s
        stored = {r["shortcode"]: dict(r) for r in self.db.reels_for(p["user_id"], self.window_start, self.window_end)}
        sample = []
        for r in reels[:s.speech_sample]:                    # newest first
            r = stored.get(r["shortcode"], dict(r))
            if r.get("transcript_status") in (None, "failed"):
                if (r.get("duration") or 0) > TRANSCRIPT_MAX_S:
                    r["transcript_status"] = "too_long"
                elif s.song_skip and r.get("song_only"):
                    r["transcript_status"] = "skipped_song"   # local only: the spot check later still sees it
                else:
                    try:
                        text, st = sources.transcript(self.treg, r["shortcode"])
                    except TregError:
                        text, st = None, "failed"
                    self.db.set_transcript(r["shortcode"], text, st)
                    r["transcript"], r["transcript_status"] = text, st
            sample.append(r)
        ok, note = speech_verdict(sample, s.min_speech_in_sample)
        res["note"] = (note + ("; " + res["note"] if res.get("note") else ""))[:300]
        if not ok:
            res["status"] = "no_speech"

    # Statuses an earlier run settled for good; anything else (errors, not checked) is checked again.
    # "not_woman_on_camera" (the old cover rule, which also judged talking) is left out, so those creators are
    # checked again under today's rule: their stored cover notes make that free.
    SETTLED = {"over_cap", "too_few_reels", "not_found", "private", "not_woman", "no_speech",
               "not_talking_head", "duplicate"}

    def resume(self, old_run: int):
        """Pick up where run `old_run` stopped: its search pool in the same order, its settled creators
        copied as they are, its qualified creators re-used (their talking-head check runs again for free),
        and only the creators it never finished get checked. Search cursors aren't stored, so if the
        pool runs out the queries start again from page 1 (repeats are skipped)."""
        rows = self.db.q("SELECT * FROM ig_research_discovery WHERE run_id=? ORDER BY rowid", (old_run,))
        if not rows:
            raise ValueError(f"run {old_run} has no search pool to resume from")
        old = {r["username"].lower(): dict(r) for r in self.db.q(
            "SELECT * FROM ig_research_run_creators WHERE run_id=?", (old_run,))}
        rank, settled, reused = 0, 0, []
        for r in rows:
            r = dict(r)
            self.pool[r["shortcode"]] = r
            self.db.x("""INSERT OR IGNORE INTO ig_research_discovery
                         (run_id, shortcode, username, query, query_type, page, position, comments, views)
                         VALUES (?,?,?,?,?,?,?,?,?)""",
                      (self.run_id, r["shortcode"], r["username"], r["query"], r["query_type"], r["page"],
                       r["position"], r["comments"], r["views"]))
            self._note(r["username"], r["query_type"], r["query"])
            key = r["username"].lower()
            if key in self._queued:
                continue
            self._queued.add(key)
            rank += 1
            o = old.get(key)
            c = {"username": r["username"], "user_id": (o or {}).get("user_id"), "rank": rank,
                 "status": None, "followers": (o or {}).get("followers"),
                 "reels_in_window": (o or {}).get("reels_in_window"), "note": (o or {}).get("note")}
            if o and o["status"] in self.SETTLED:
                c["status"] = o["status"]
                self._record(c)
                settled += 1
            elif o and o["status"] in ("qualified", "not_needed") and o["user_id"]:
                reused.append(c)
            else:
                self.queue.append(c)
        self._spare = reused                # moved into qualified first, then checked for talking head
        self.log(f"Resuming run {old_run}: pool {len(self.pool)} reels, {rank} creators; "
                 f"{settled} already settled, {len(reused)} qualified re-used, {len(self.queue)} left to check")

    def _record(self, r: dict):
        self.db.x("""INSERT OR REPLACE INTO ig_research_run_creators
                     (run_id, username, user_id, queue_rank, status, followers, reels_in_window, note)
                     VALUES (?,?,?,?,?,?,?,?)""",
                  (self.run_id, r["username"], r["user_id"], r["rank"], r["status"], r["followers"],
                   r["reels_in_window"], r["note"]))

    def find_creators(self):
        """Qualify creators, then keep only those whose reels are mostly talking head, until the target is met.

        Transcripts and format labels are made here, creator by creator, because the talking-head share
        comes from the labels. Creators who fail it are replaced by the next ones in the queue."""
        s = self.s
        while not self.budget_hit and not self._target_met():
            before = {c["user_id"] for c in self.qualified}
            self.qualify_creators()
            new = [c for c in self.qualified if c["user_id"] not in before]
            if not new:
                break
            if not self.budget_hit:
                self.transcribe(self.collect_reels(new))
            self.sort_formats(self.collect_reels(new))
            if s.min_talking_head_share <= 0 or self.budget_hit:
                break
            dropped = self.filter_talking_head(new)
            if not dropped:
                break
        for c in self._pending():
            self._record({"username": c["username"], "user_id": c.get("user_id"), "rank": c["rank"],
                          "status": "not_checked", "followers": None, "reels_in_window": None, "note": None})

    def filter_talking_head(self, creators: list[dict]) -> int:
        """Drop creators whose sorted reels are under min_talking_head_share talking head. Returns how many."""
        dropped = 0
        for c in creators:
            rs = [r for r in self.collect_reels([c]) if r.get("delivery")]
            if not rs:
                continue                    # labels failed: can't judge, keep her
            th = sum(1 for r in rs if r["delivery"] == "talking_head")
            if th / len(rs) < self.s.min_talking_head_share:
                c["status"] = "not_talking_head"
                c["note"] = f"talking head in {th}/{len(rs)} reels"
                self._record(c)
                self.qualified.remove(c)
                dropped += 1
        self.log(f"  talking-head check: {len(creators) - dropped} of {len(creators)} kept "
                 f"(need {self.s.min_talking_head_share:.0%}+ talking-head reels), {len(self.qualified)} creators so far")
        return dropped

    def qualify_creators(self):
        s = self.s
        rule = ", a woman in her reel covers" if s.woman_on_camera else ""
        if s.min_talking_head_share > 0 and s.speech_sample > 0:
            rule += f", speaking in {s.min_speech_in_sample}+ of her {s.speech_sample} newest reels"
        goal = (f"each of the {len(self.queries)} searches has {s.creators_per_query} qualified creators"
                if s.creators_per_query else f"{s.target_creators} qualify")
        self.log(f"Checking creators until {goal} "
                 f"(under {s.max_followers:,} followers, at least {s.min_reels} reels in the window{rule})")
        if s.woman_on_camera:
            self._classifier()          # made once, before the checks run in parallel
        keep = []
        for c in self._spare:
            if not self._target_met() and self._wanted(c):
                c["status"], c["note"] = "qualified", None
                self._record(c)
                self.qualified.append(c)
            else:
                keep.append(c)
        self._spare = keep
        while not self._target_met() and not self.budget_hit:
            wanted = [c for c in self._pending() if self._wanted(c)]
            if not wanted:
                # Only searches still short of their target get more pages.
                more = [q for q in (self._short() if s.creators_per_query else self.queries) if not q.done]
                if self._pool_full() or not more or self.budget_hit:
                    self.log(f"  search exhausted: {len(self.qualified)} creators qualified"
                             + (f", {len(self._short())} searches short of {s.creators_per_query}"
                                if s.creators_per_query else ""))
                    break
                self.discover_round(more)
                continue
            if s.creators_per_query:
                batch = wanted[:s.workers]
            else:
                need = s.target_creators - len(self.qualified)
                batch = wanted[:max(1, min(s.workers, need * 2))]
            with ThreadPoolExecutor(s.workers) as ex:
                results = list(ex.map(self._check, batch))
            self._checked += len(batch)
            self._done_users.update(c["username"].lower() for c in batch)
            for r in sorted(results, key=lambda r: r["rank"]):
                if r["status"] == "qualified" and r["user_id"] in {q["user_id"] for q in self.qualified}:
                    r["status"], r["note"] = "duplicate", "same account under another username"
                if r["status"] == "qualified" and not self._wanted(r):
                    r["status"], r["note"] = "not_needed", "target already reached"
                    self._spare.append(r)
                self._record(r)
                if r["status"] == "qualified":
                    self.qualified.append(r)
            short = f", {len(self._short())} searches still short" if s.creators_per_query else ""
            self.log(f"  checked {self._checked} creators, {len(self.qualified)} qualified{short}  "
                     f"(${self.treg.spent_usd:.3f})")

    def collect_reels(self, creators: list[dict] | None = None) -> list[dict]:
        out = []
        for c in (self.qualified if creators is None else creators):
            rs = [dict(r) for r in self.db.reels_for(c["user_id"], self.window_start, self.window_end)]
            out += latest_reels(rs, self.s.reels_per_creator)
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
    # --------------------------------------------------------------- comments
    def read_comments(self, reels: list[dict]):
        """Read the comments of reels over the comment bar: only they can be hits."""
        s = self.s
        if s.min_good_share <= 0:
            return
        over = [r for r in reels if int(r.get("comments") or 0) >= s.min_hit_comments]
        todo = [r for r in over if r.get("comments_status") not in ("ok", "none")]
        self.log(f"Comments: {len(over)} reels have {s.min_hit_comments}+ comments, {len(over) - len(todo)} already read, "
                 f"{len(todo)} to read (about {s.comments_per_reel} each)")

        def one(r):
            try:
                rows, st = sources.comments(self.treg, r["shortcode"], s.comments_per_reel)
            except BudgetExceeded:
                self.budget_hit = True
                return "budget"
            except TregError:
                rows, st = [], "failed"
            self.db.set_comments(r["shortcode"], rows, st)
            return st

        with ThreadPoolExecutor(s.workers) as ex:
            res = list(ex.map(one, todo))
        self.log(f"  comments: {res.count('ok')} read, {res.count('none')} with none, {res.count('failed')} failed"
                 f"  (${self.treg.spent_usd:.3f})")

    def sort_comments(self, reels: list[dict], again: bool = False):
        """Sort each read comment: link/app ask, guide ask, real talk or low effort. The creator's own replies are left out."""
        if self.s.min_good_share <= 0 and not again:
            return
        names = {c["user_id"]: (c["username"] or "").lower() for c in self.qualified}
        todo = []
        for r in reels:
            if r.get("comments_status") != "ok" or (r.get("comments_read") is not None and not again):
                continue
            rows = self.db.comments_of(r["shortcode"])
            own = names.get(r["user_id"])
            mine = {c["idx"] for c in rows if own and (c["author"] or "").lower() == own}
            todo.append({"shortcode": r["shortcode"], "pattern": r.get("content_pattern"), "caption": r.get("caption"),
                         "comments": [{"i": c["idx"], "text": c["text"] or ""} for c in rows if c["idx"] not in mine],
                         "mine": mine})
        if not todo:
            return
        self.log(f"Sorting the comments of {len(todo)} reels")
        kinds = self._classifier().comment_kinds(todo)
        for t in todo:
            k = kinds.get(t["shortcode"])
            if k is None:
                continue                # the AI call failed: left unsorted, tried again next time
            self.db.set_comment_kinds(t["shortcode"], {**k, **{i: "creator" for i in t["mine"]}})
        self.log(f"  sorted {sum(t['shortcode'] in kinds for t in todo)} of {len(todo)}")

    def _classifier(self) -> Classifier:
        if not self.classifier:
            self.classifier = Classifier(backend=self.s.classifier, log=self.log, stop=self._skip_sort)
            self.log(f"  AI backend: {self.classifier.backend} ({self.classifier.model})")
        return self.classifier

    def sort_formats(self, reels: list[dict], again: bool = False):
        # A run stopped early labels reels from the caption alone; once the transcript is there, label them again.
        def stale(r):
            return (r.get("transcript_status") == "ok" and r.get("formatted_at")
                    and (r.get("transcript_at") or 0) > r["formatted_at"])
        todo = [r for r in reels if again or not r.get("format") or stale(r)]
        self.log(f"Formats: {len(reels) - len(todo)} reels already sorted, {len(todo)} to sort")
        if not todo or self._skip_sort.is_set():
            return
        self._sorting = True
        try:
            self._sort(todo)
        finally:
            self._sorting = False

    def _sort(self, todo: list[dict]):
        clf = self._classifier()
        new = []

        def on_new(name, desc):
            self.db.add_format(name, desc, self.run_id)
            new.append(name)

        result = clf.classify(todo, self.db.formats(), on_new_format=on_new)
        left = [r for r in todo if r["shortcode"] not in result]
        if left:                             # a batch failed or skipped a reel: one more try
            result.update(clf.classify(left, self.db.formats(), on_new_format=on_new))
        for sc, lab in result.items():
            self.db.set_format(sc, lab["format"], lab["reason"], lab["delivery"], lab["pattern"])
        missing = len(todo) - len(result)
        self.log(f"  sorted {len(result)} reels, {missing} left unsorted, new formats: {', '.join(new) or 'none'}"
                 f"  (AI ${clf.cost_usd:.4f})")

    # ---------------------------------------------------------------- scoring
    def score(self, reels: list[dict]) -> dict:
        s = self.s
        by_user: dict[str, list[dict]] = {}
        for r in reels:
            by_user.setdefault(r["user_id"], []).append(r)
        creators, best_by, dropped, unjudged = [], {}, 0, 0
        for c in self.qualified:
            scores = score_creator(by_user.get(c["user_id"], []), multiple=s.hit_multiple,
                                   min_hit_comments=s.min_hit_comments, min_reels=s.min_reels,
                                   min_good_share=s.min_good_share)
            best = best_format(scores)
            best_by[c["username"]] = best.format if best else None
            dropped += sum(sc.dropped for sc in scores)
            unjudged += sum(sc.unjudged_hits for sc in scores)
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
        # Per search: each creator counts under every keyword or hashtag whose results she showed up in.
        users_of: dict[tuple, set[str]] = {}
        for x in self.db.q("SELECT DISTINCT query, query_type, lower(username) AS u FROM ig_research_discovery "
                           "WHERE run_id=?", (self.run_id,)):
            users_of.setdefault((x["query_type"], x["query"]), set()).add(x["u"])
        per_query = []
        for kind, text in [("keyword", k) for k in s.keywords] + [("hashtag", h) for h in s.hashtags]:
            mine = [best_by.get(c["username"]) for c in self.qualified
                    if c["username"].lower() in users_of.get((kind, text), ())]
            fc = Counter(f for f in mine if f)
            per_query.append({"query": text, "type": kind, "qualified": len(mine), "with_hit": sum(fc.values()),
                              "best_format_counts": dict(fc.most_common())})
        n_queries = len(s.keywords) + len(s.hashtags)
        return {
            "run_id": self.run_id, "status": "done",
            "creators_qualified": len(self.qualified),
            "creators_target": s.creators_per_query * n_queries if s.creators_per_query else s.target_creators,
            "creators_per_query": s.creators_per_query,
            "per_query": per_query,
            "creators_checked": self.db.q("SELECT COUNT(*) n FROM ig_research_run_creators WHERE run_id=? AND status!='not_checked'",
                                          (self.run_id,))[0]["n"],
            "pool_reels": len(self.pool), "reels_scored": len(reels),
            "creators_with_no_hit": sum(1 for v in best_by.values() if v is None),
            "reels_dropped_for_comments": dropped, "hits_comments_unread": unjudged,
            "winning_formats": top, "best_format_counts": dict(counts.most_common()),
            "creators": creators,
        }
