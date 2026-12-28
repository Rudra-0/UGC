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
  last_seen INTEGER,
  on_camera INTEGER,          -- 1 = a woman is the main person in her reel covers, 0 = not
  on_camera_note TEXT,
  on_camera_at INTEGER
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
  delivery TEXT,              -- how it is shot: talking_head | voiceover | acted | ...
  content_pattern TEXT,       -- what the reel is, in a few words: "5 things I learned before 25"
  formatted_at INTEGER,
  comments_status TEXT,       -- ok | none | failed: whether its comments were read
  comments_read INTEGER,      -- comments read from it, the creator's own replies left out
  c_link INTEGER,             -- asking for the link or the app
  c_guide INTEGER,            -- asking for a guide, resource, DM or part 2
  c_talk INTEGER,             -- real conversation
  c_low INTEGER,              -- emojis, bare tags, "nice", spam
  comments_at INTEGER,
  first_seen INTEGER,
  stats_updated_at INTEGER
);
CREATE INDEX IF NOT EXISTS ig_research_reels_user ON ig_research_reels(user_id, taken_at);
CREATE TABLE IF NOT EXISTS ig_research_comments (
  shortcode TEXT,
  idx INTEGER,                -- order the comment came in (Instagram's top comments first)
  author TEXT,
  text TEXT,
  likes INTEGER,
  kind TEXT,                  -- link_ask | guide_ask | real_talk | low_effort | creator (own reply, not counted)
  PRIMARY KEY (shortcode, idx)
);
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

# What a reel is (its content structure), judged from what it actually says. Runs are scored on these.
SEED_FORMATS = [
    # lists
    ("life_lessons_list", "A list of lessons from the creator's own life: 'things I learned before turning 25', 'things I wish I knew before marriage', 'what my 20s taught me'."),
    ("tips_list", "A list of practical tips, hacks, habits or steps: '3 ways to…', '5 tips for…', 'habits that changed my life'."),
    ("recommendations_list", "A list of things to try or buy: products, books, apps, places, shows: '5 serums under 500', 'apps I can't live without'."),
    ("signs_flags_list", "Signs, red flags or green flags: 'signs you are…', 'red flags in a partner', 'you're an introvert if…'."),
    ("mistakes_dos_donts", "Mistakes to avoid, do's and don'ts, 'stop doing this', the wrong way vs the right way."),
    # talk
    ("advice_talk", "Direct advice, reassurance or a pep talk to the viewer, not built as a list: 'if you're feeling stuck, hear this'."),
    ("hot_take", "An unpopular opinion, controversial take or 'nobody talks about this' argument that invites debate."),
    ("explainer", "Explains a concept, fact, process or piece of news: 'why X happens', 'what is X', 'the science of X'."),
    ("myth_vs_fact", "Busts a myth or corrects a common belief: 'myth vs fact', 'stop believing that…'."),
    ("storytime", "A personal story told from start to finish, often with a twist or a lesson at the end."),
    ("vulnerable_share", "The creator opens up about a personal struggle, insecurity, mental health or a hard phase."),
    ("relatable_rant", "Venting about an everyday annoyance or shared experience, for laughs or 'it's not just me'."),
    ("qna_comment_reply", "Answers a viewer's question or replies to a comment, often shown on screen."),
    ("interview_street", "Asks other people questions: street interviews, vox pops, a guest or a family member."),
    # acted
    ("skit", "An acted scene with characters or a situation, usually comedy or drama."),
    ("pov_relatable", "A 'POV:' or 'when you…' relatable moment, acted or captioned from the viewer's side."),
    # show and demo
    ("tutorial", "A step-by-step how-to or demonstration the viewer can follow."),
    ("grwm_chat", "Get ready with me while talking about something else: a story, opinion or update."),
    ("day_in_life_vlog", "Day in my life, routine, week or event vlog footage."),
    ("product_review", "Review, unboxing, haul, try-on or comparison of specific products."),
    ("before_after", "A transformation shown as before and after."),
    ("series_episode", "One part of a running series: 'Day 12 of…', 'Part 3', a recurring segment."),
    # visual and audio
    ("trend_lipsync", "Trending or reused audio: lip-sync, dance, challenge, meme sound."),
    ("text_on_screen", "The point is carried by on-screen text over music, with no speech and no clear list or story."),
    ("quote_affirmation", "A quote, affirmation or motivational line over visuals or music."),
    ("aesthetic_montage", "Mood or aesthetic visuals set to a song, little information."),
    ("reaction_commentary", "The creator reacts to or comments on other content: green screen, duet, stitch."),
]

# How a reel is shot. A second label, so runs can also be scored by delivery.
DELIVERY = {
    "talking_head": "the creator speaks to camera in sustained speech",
    "voiceover": "the creator narrates off camera over footage",
    "acted": "acted or role-played scene",
    "on_screen_text": "words mainly on screen, no meaningful speech",
    "lipsync_dance": "lip-sync, dance or reused audio",
    "visuals_music": "footage or montage with music, little or no text or speech",
    "mixed": "a clear mix of the above",
}



# The kinds of comment a reel's comments are sorted into. The first three are the ones we want.
COMMENT_KINDS = {
    "link_ask": "asks for the link, the app or product name, where to get it, or comments the keyword the reel asked "
                "for to get a link (\"link pls\", \"which app is this?\", \"APP\")",
    "guide_ask": "asks for a guide, list, template, resource, a DM, part 2 or more detail (\"pls share the guide\", "
                 "\"part 2??\", \"how do I start?\")",
    "real_talk": "a real reply in their own words: shares their own experience, an opinion, a real question, or "
                 "agrees or argues with a reason",
    "low_effort": "emojis only, a bare @tag, one-word or stock reactions (\"nice\", \"so true\", \"same\", "
                  "\"first\"), spam or self-promotion",
}
GOOD_COMMENT_KINDS = ("link_ask", "guide_ask", "real_talk")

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
            added = {"format_reason": "TEXT", "delivery": "TEXT", "content_pattern": "TEXT",   # after the first release
                     "comments_status": "TEXT", "comments_read": "INTEGER", "c_link": "INTEGER",
                     "c_guide": "INTEGER", "c_talk": "INTEGER", "c_low": "INTEGER", "comments_at": "INTEGER"}
            for col, typ in added.items():
                if col not in cols:
                    self.conn.execute(f"ALTER TABLE ig_research_reels ADD COLUMN {col} {typ}")
            ccols = {r["name"] for r in self.conn.execute("PRAGMA table_info(ig_research_creators)")}
            for col, typ in {"on_camera": "INTEGER", "on_camera_note": "TEXT", "on_camera_at": "INTEGER"}.items():
                if col not in ccols:
                    self.conn.execute(f"ALTER TABLE ig_research_creators ADD COLUMN {col} {typ}")
            # Seed formats replaced by the content-based list are no longer offered.
            # Reels already sorted into them keep that label until re-sorted (resort.py).
            names = [n for n, _ in SEED_FORMATS]
            self.conn.execute(f"DELETE FROM ig_research_formats WHERE is_seed=1 AND name NOT IN ({','.join('?' * len(names))})",
                              names)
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

    def set_on_camera(self, user_id: str, ok: bool, note: str):
        self.x("UPDATE ig_research_creators SET on_camera=?, on_camera_note=?, on_camera_at=? WHERE user_id=?",
               (int(ok), note, now(), user_id))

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

    def set_format(self, shortcode: str, fmt: str, reason: str | None = None,
                   delivery: str | None = None, pattern: str | None = None):
        self.x("""UPDATE ig_research_reels SET format=?, format_reason=?, delivery=?, content_pattern=?, formatted_at=?
                  WHERE shortcode=?""", (fmt, reason, delivery, pattern, now(), shortcode))

    # --- comments -----------------------------------------------------------
    def set_comments(self, shortcode: str, rows: list[dict], status: str):
        """Store a reel's comments as read; their kinds are filled in later by set_comment_kinds."""
        self.x("DELETE FROM ig_research_comments WHERE shortcode=?", (shortcode,))
        self.xmany("INSERT INTO ig_research_comments(shortcode, idx, author, text, likes) VALUES (?,?,?,?,?)",
                   [(shortcode, i, c.get("author"), c.get("text"), c.get("likes")) for i, c in enumerate(rows)])
        self.x("""UPDATE ig_research_reels SET comments_status=?, comments_read=NULL, c_link=NULL, c_guide=NULL,
                  c_talk=NULL, c_low=NULL, comments_at=? WHERE shortcode=?""", (status, now(), shortcode))

    def comments_of(self, shortcode: str) -> list[sqlite3.Row]:
        return self.q("SELECT * FROM ig_research_comments WHERE shortcode=? ORDER BY idx", (shortcode,))

    def set_comment_kinds(self, shortcode: str, kinds: dict[int, str]):
        """Save each comment's kind and the reel's counts. Comments the AI skipped stay uncounted."""
        self.xmany("UPDATE ig_research_comments SET kind=? WHERE shortcode=? AND idx=?",
                   [(k, shortcode, i) for i, k in kinds.items()])
        n = {k: 0 for k in COMMENT_KINDS}
        for k in kinds.values():
            if k in n:
                n[k] += 1
        self.x("""UPDATE ig_research_reels SET comments_read=?, c_link=?, c_guide=?, c_talk=?, c_low=?
                  WHERE shortcode=?""", (sum(n.values()), n["link_ask"], n["guide_ask"], n["real_talk"],
                                           n["low_effort"], shortcode))

    # --- formats ------------------------------------------------------------
    def formats(self) -> list[tuple[str, str]]:
        return [(r["name"], r["description"]) for r in
                self.q("SELECT name, description FROM ig_research_formats ORDER BY is_seed DESC, created_at, name")]

    def add_format(self, name: str, desc: str, run_id: int):
        self.x("INSERT OR IGNORE INTO ig_research_formats(name, description, is_seed, created_at, created_run_id) VALUES (?,?,0,?,?)",
               (name, desc, now(), run_id))
