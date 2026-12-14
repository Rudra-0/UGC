"""Local SQLite store. Table names carry the ig_research_ prefix planned for Postgres."""
from __future__ import annotations

import json
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS ig_research_creators (
  user_id TEXT PRIMARY KEY,
  username TEXT UNIQUE,
  full_name TEXT,
  followers INTEGER,
  following INTEGER,
  posts_count INTEGER,
  is_private INTEGER,
  is_verified INTEGER,
  biography TEXT,
  profile_fetched_at INTEGER,
  first_seen INTEGER,
  last_seen INTEGER
);
CREATE TABLE IF NOT EXISTS ig_research_reels (
  shortcode TEXT PRIMARY KEY,
  user_id TEXT,
  taken_at INTEGER,
  views INTEGER,
  likes INTEGER,
  comments INTEGER,
  duration REAL,
  caption TEXT,
  audio_type TEXT,            -- original_sounds | licensed_music | ...
  audio_title TEXT,
  audio_subtype TEXT,         -- DEFAULT | SOUND_EFFECT | ...
  audio_overlap_ms INTEGER,   -- how long the licensed track plays
  song_only INTEGER,          -- 1 = rule says no speech, transcript skipped
  transcript TEXT,
  transcript_status TEXT,     -- ok | none | skipped_song | too_long | failed
  transcript_at INTEGER,
  format TEXT,
  format_reason TEXT,         -- why the classifier chose it
  formatted_at INTEGER,
  first_seen INTEGER,
  stats_updated_at INTEGER
);
CREATE INDEX IF NOT EXISTS ig_research_reels_user ON ig_research_reels(user_id, taken_at);
CREATE TABLE IF NOT EXISTS ig_research_formats (
  name TEXT PRIMARY KEY,
  description TEXT,
  is_seed INTEGER,
  created_at INTEGER,
  created_run_id INTEGER
);
CREATE TABLE IF NOT EXISTS ig_research_runs (
  run_id INTEGER PRIMARY KEY AUTOINCREMENT,
  started_at INTEGER,
  finished_at INTEGER,
  status TEXT,
  inputs_json TEXT,
  window_start INTEGER,
  window_end INTEGER,
  treg_cost_usd REAL,
  ai_cost_usd REAL,
  summary_json TEXT,
  error TEXT
);
CREATE TABLE IF NOT EXISTS ig_research_discovery (
  run_id INTEGER,
  shortcode TEXT,
  username TEXT,
  query TEXT,
  query_type TEXT,
  page INTEGER,
  position INTEGER,
  comments INTEGER,
  views INTEGER,
  PRIMARY KEY (run_id, shortcode)
);
CREATE TABLE IF NOT EXISTS ig_research_run_creators (
  run_id INTEGER,
  username TEXT,
  user_id TEXT,
  queue_rank INTEGER,
  status TEXT,                -- qualified | over_cap | too_few_reels | private | not_found | error | not_checked
  followers INTEGER,
  reels_in_window INTEGER,
  note TEXT,
  PRIMARY KEY (run_id, username)
);
CREATE TABLE IF NOT EXISTS ig_research_run_scores (
  run_id INTEGER,
  user_id TEXT,
  format TEXT,
  n_reels INTEGER,
  median_comments REAL,
  threshold REAL,
  hits INTEGER,
  hit_rate REAL,
  is_best INTEGER,
  PRIMARY KEY (run_id, user_id, format)
);
CREATE TABLE IF NOT EXISTS ig_research_api_calls (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER,
  endpoint TEXT,
  http_status INTEGER,
  cost_micro INTEGER,
  call_id TEXT,
  at INTEGER
);
"""

SEED_FORMATS = [
    ("talking_head", "Creator speaks to camera in sustained speech, making their own point; what they say carries the reel."),
    ("voiceover", "Creator narrates off camera over b-roll, products or screen footage."),
    ("skit", "Acted scene with a character or situation, usually comedy or drama."),
    ("pov", "First-person 'POV:' scenario acted or captioned from the viewer's point of view."),
    ("listicle", "A numbered or clearly listed set of tips, products or facts."),
    ("storytime", "A personal story told from start to finish."),
    ("tutorial", "Step-by-step how-to or demonstration the viewer can follow."),
    ("routine_vlog", "Get-ready-with-me, day-in-my-life or routine footage, often with narration."),
    ("product_review", "Review, unboxing, haul or real-vs-fake comparison of specific products."),
    ("before_after", "Transformation shown as before and after."),
    ("trend_lipsync", "Trending or reused audio, lip-sync, dance, challenge or meme clip."),
    ("text_on_screen", "Information delivered mainly as on-screen text over music."),
    ("aesthetic_montage", "Mood or aesthetic visuals set to a song, little information."),
    ("reaction_commentary", "Creator reacts to or comments on other content (green screen, duet, stitch)."),
]


def now() -> int:
    return int(time.time())


class DB:
    def __init__(self, path: str):
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.lock = threading.Lock()
        self.conn.executescript(SCHEMA)
        with self.lock:
            cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(ig_research_reels)")}
            if "format_reason" not in cols:      # databases made before reasons were stored
                self.conn.execute("ALTER TABLE ig_research_reels ADD COLUMN format_reason TEXT")
            for name, desc in SEED_FORMATS:
                self.conn.execute(
                    """INSERT INTO ig_research_formats(name, description, is_seed, created_at) VALUES (?,?,1,?)
                       ON CONFLICT(name) DO UPDATE SET description=excluded.description, is_seed=1""",
                    (name, desc, now()))

    def q(self, sql: str, args=()) -> list[sqlite3.Row]:
        with self.lock:
            return self.conn.execute(sql, args).fetchall()

    def x(self, sql: str, args=()) -> int:
        with self.lock:
            cur = self.conn.execute(sql, args)
            return cur.lastrowid

    def xmany(self, sql: str, rows):
        with self.lock:
            self.conn.execute("BEGIN")
            try:
                self.conn.executemany(sql, rows)
            except Exception:
                self.conn.execute("ROLLBACK")
                raise
            self.conn.execute("COMMIT")

    # --- runs ---------------------------------------------------------------
    def start_run(self, inputs: dict, window_start: int, window_end: int) -> int:
        return self.x(
            "INSERT INTO ig_research_runs(started_at, status, inputs_json, window_start, window_end) VALUES (?,?,?,?,?)",
            (now(), "running", json.dumps(inputs), window_start, window_end))

    def finish_run(self, run_id: int, status: str, treg_cost: float, ai_cost: float,
                   summary: dict | None = None, error: str | None = None):
        self.x("""UPDATE ig_research_runs SET finished_at=?, status=?, treg_cost_usd=?, ai_cost_usd=?,
                  summary_json=?, error=? WHERE run_id=?""",
               (now(), status, treg_cost, ai_cost, json.dumps(summary) if summary else None, error, run_id))

    def log_call(self, run_id, endpoint, status, cost, call_id):
        self.x("INSERT INTO ig_research_api_calls(run_id, endpoint, http_status, cost_micro, call_id, at) VALUES (?,?,?,?,?,?)",
               (run_id, endpoint, status, cost, call_id, now()))

    # --- creators -----------------------------------------------------------
    def get_creator(self, username: str):
        rows = self.q("SELECT * FROM ig_research_creators WHERE username=?", (username,))
        return rows[0] if rows else None

    def upsert_creator(self, p: dict):
        t = now()
        # A handle can move to another account: free it from the old owner first.
        self.x("UPDATE ig_research_creators SET username=NULL WHERE username=? AND user_id!=?",
               (p["username"], p["user_id"]))
        self.x("""INSERT INTO ig_research_creators(user_id, username, full_name, followers, following, posts_count,
                    is_private, is_verified, biography, profile_fetched_at, first_seen, last_seen)
                  VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                  ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, full_name=excluded.full_name,
                    followers=excluded.followers, following=excluded.following, posts_count=excluded.posts_count,
                    is_private=excluded.is_private, is_verified=excluded.is_verified, biography=excluded.biography,
                    profile_fetched_at=excluded.profile_fetched_at, last_seen=excluded.last_seen""",
               (p["user_id"], p["username"], p.get("full_name"), p.get("followers"), p.get("following"),
                p.get("posts_count"), int(bool(p.get("is_private"))), int(bool(p.get("is_verified"))),
                p.get("biography"), t, t, t))

    # --- reels --------------------------------------------------------------
    def upsert_reels(self, reels: list[dict]):
        """New reels are inserted; known reels get fresh stats. Transcript and format are kept."""
        t = now()
        self.xmany("""INSERT INTO ig_research_reels(shortcode, user_id, taken_at, views, likes, comments, duration,
                        caption, audio_type, audio_title, audio_subtype, audio_overlap_ms, song_only,
                        first_seen, stats_updated_at)
                      VALUES (:shortcode,:user_id,:taken_at,:views,:likes,:comments,:duration,:caption,:audio_type,
                        :audio_title,:audio_subtype,:audio_overlap_ms,:song_only,:t,:t)
                      ON CONFLICT(shortcode) DO UPDATE SET views=excluded.views, likes=excluded.likes,
                        comments=excluded.comments, caption=excluded.caption, stats_updated_at=excluded.stats_updated_at""",
                   [dict(r, t=t) for r in reels])

    def reels_for(self, user_id: str, start: int, end: int) -> list[sqlite3.Row]:
        return self.q("SELECT * FROM ig_research_reels WHERE user_id=? AND taken_at BETWEEN ? AND ? ORDER BY taken_at",
                      (user_id, start, end))

    def set_transcript(self, shortcode: str, text: str | None, status: str):
        self.x("UPDATE ig_research_reels SET transcript=?, transcript_status=?, transcript_at=? WHERE shortcode=?",
               (text, status, now(), shortcode))

    def set_format(self, shortcode: str, fmt: str, reason: str | None = None):
        self.x("UPDATE ig_research_reels SET format=?, format_reason=?, formatted_at=? WHERE shortcode=?",
               (fmt, reason, now(), shortcode))

    # --- formats ------------------------------------------------------------
    def formats(self) -> list[tuple[str, str]]:
        return [(r["name"], r["description"]) for r in
                self.q("SELECT name, description FROM ig_research_formats ORDER BY is_seed DESC, created_at, name")]

    def add_format(self, name: str, desc: str, run_id: int):
        self.x("INSERT OR IGNORE INTO ig_research_formats(name, description, is_seed, created_at, created_run_id) VALUES (?,?,0,?,?)",
               (name, desc, now(), run_id))
