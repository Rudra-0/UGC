"""Streamlit dashboard: start a run, watch it, read and re-score the results.

    .venv/bin/streamlit run app.py
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime

import altair as alt
import pandas as pd
import streamlit as st

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from igr import report  # noqa: E402
from igr.pipeline import Run, Settings  # noqa: E402
from igr.rules import best_format, latest_reels, score_creator, winners  # noqa: E402
from igr.treg import TregError, balance  # noqa: E402

DB_PATH = os.path.join(HERE, "data", "igr.sqlite")
BAR = "#257de0"

# Each keyword and hashtag gets its own creator target; there is no shared total any more.
# A full run has no spend cap of its own: it can be large, so the cap is set by hand (see the estimate).
PRESETS = {
    "Quick test (1 creator per search)": dict(creators_per_query=1, initial_reels=40, max_cost_usd=0.50),
    "Full run (30 creators per search)": dict(creators_per_query=30, initial_reels=150, max_cost_usd=0.0),
}
# Rough per-creator figures from runs 7 and 8 (Dec 2026): treg $0.016-0.043. Claude about $0.007 with Haiku;
# Sonnet cost about 10x that on a 20-reel test batch (24 Dec 2026).
# About 1.5 minutes of run time per qualified creator.
TREG_PER_CREATOR = (0.016, 0.043)
AI_PER_CREATOR = 0.07
MIN_PER_CREATOR = 1.5


def estimate(n_searches: int, per_search: int) -> str:
    n = n_searches * per_search
    lo, hi = (n * x for x in TREG_PER_CREATOR)
    return (f"{n_searches} searches × {per_search} creators = up to {n:,} creators (fewer if creators overlap "
            f"or a search runs out). Roughly ${lo:,.0f}–{hi:,.0f} in treg credit plus about "
            f"${n * AI_PER_CREATOR:,.0f} of Claude, and about {n * MIN_PER_CREATOR / 60:,.0f} hours.")

st.set_page_config(page_title="Reel format research", layout="wide")


# --------------------------------------------------------------------------- run in the background
@dataclass
class Job:
    settings: Settings
    lines: list[str] = field(default_factory=list)
    summary: dict | None = None
    error: str | None = None
    run_id: int | None = None
    started: float = field(default_factory=time.time)
    done: bool = False
    run: Run | None = None

    def log(self, msg: str):
        self.lines.append(f"{datetime.now():%H:%M:%S}  {msg}")

    def start(self):
        threading.Thread(target=self._go, daemon=True).start()

    def _go(self):
        try:
            run = self.run = Run(self.settings, log=self.log)
            self.run_id = run.run_id
            self.summary = run.execute()
            report.write(run.db, self.summary, os.path.join(HERE, "runs"))
        except Exception as e:  # shown in the page, kept in the run row
            self.error = f"{type(e).__name__}: {e}"
            self.log(f"Failed: {self.error}")
        finally:
            self.settings.treg_token = None     # the key isn't needed any more
            self.done = True


@st.cache_resource
def _current() -> dict:
    """The latest run started from this dashboard. Shared by all tabs, so a page refresh doesn't lose it."""
    return {}


def job() -> Job | None:
    return _current().get("job")


# --------------------------------------------------------------------------- data
def conn():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    c = sqlite3.connect(DB_PATH)
    return c


def df(sql, args=()):
    with conn() as c:
        try:
            return pd.read_sql_query(sql, c, params=args)
        except Exception:
            return pd.DataFrame()


def last_queries(kind: str, default: str) -> str:
    """The keywords or hashtags of the last run started here, so a restart doesn't lose them."""
    try:
        with open(os.path.join(HERE, "data", f"last_{kind}.txt")) as f:
            return f.read().strip("\n") or default
    except OSError:
        return default


def save_queries(kw: str, ht: str):
    for kind, text in (("keywords", kw), ("hashtags", ht)):
        with open(os.path.join(HERE, "data", f"last_{kind}.txt"), "w") as f:
            f.write(text.strip("\n") + "\n")


def runs_table():
    return df("""SELECT run_id, started_at, finished_at, status, inputs_json, treg_cost_usd, ai_cost_usd, summary_json
                 FROM ig_research_runs ORDER BY run_id DESC""")


def rescore(run_id: int, window: tuple[int, int], multiple: float, min_comments: int, min_reels: int,
            per_creator: int | None = None, key: str = "format", min_good: float = 0.0):
    """Best format (or delivery) per creator from stored reels: free, no API calls."""
    creators = df("""SELECT rc.username, rc.user_id, rc.followers, rc.reels_in_window
                     FROM ig_research_run_creators rc WHERE rc.run_id=? AND rc.status='qualified'
                     ORDER BY rc.queue_rank""", (run_id,))
    reels = df("""SELECT r.* FROM ig_research_reels r JOIN ig_research_run_creators rc
                  ON rc.user_id=r.user_id AND rc.run_id=? AND rc.status='qualified'
                  WHERE r.taken_at BETWEEN ? AND ?""", (run_id, *window))
    reels = reels.astype(object).where(pd.notna(reels), None)    # NaN would count as a format
    rows, scores_rows, best_by, kept = [], [], {}, []
    for c in creators.itertuples():
        rs = latest_reels(reels[reels.user_id == c.user_id].to_dict("records"), per_creator)
        kept += rs
        scores = score_creator(rs, multiple=multiple, min_hit_comments=min_comments, min_reels=min_reels, key=key,
                              min_good_share=min_good)
        b = best_format(scores)
        best_by[c.username] = b.format if b else None
        rows.append({
            "Creator": f"https://www.instagram.com/{c.username}/",
            "Followers": c.followers, "Reels": len(rs),
            "Best format": b.format if b else "no hit",
            "Hits": f"{b.hits}/{b.n_reels}" if b else "",
            "Hit rate": b.hit_rate if b else 0.0,
            "Median comments": b.median_comments if b else None,
        })
        for s in scores:
            scores_rows.append({"Creator": c.username, "Format": s.format, "Reels": s.n_reels,
                                "Median comments": s.median_comments, "Hit needs": s.threshold,
                                "Hits": s.hits, "Hit rate": s.hit_rate, "Best": b is s})
    top, counts = winners(best_by)
    reels = pd.DataFrame(kept, columns=reels.columns)
    ccols = ["Creator", "Followers", "Reels", "Best format", "Hits", "Hit rate", "Median comments"]
    scols = ["Creator", "Format", "Reels", "Median comments", "Hit needs", "Hits", "Hit rate", "Best"]
    return pd.DataFrame(rows, columns=ccols), pd.DataFrame(scores_rows, columns=scols), top, counts, reels


# --------------------------------------------------------------------------- sidebar
with st.sidebar:
    st.header("treg key")
    key = st.text_input("Key for this session", type="password", key="treg_key",
                        help="Kept in this browser session only; never saved to disk or the database. "
                             "Leave empty to use the key in the project's .env file, or else the treg CLI's own login.")
    if st.button("Check key and balance", width="stretch"):
        try:
            st.session_state["balance"] = (balance(key or None), "this key" if key else (".env key" if os.environ.get("TREG_TOKEN") else "CLI login"))
        except TregError as e:
            st.session_state["balance"] = None
            st.error(f"treg refused: {e.detail}")
    if st.session_state.get("balance"):
        bal, who = st.session_state["balance"]
        st.success(f"Balance ${bal:.2f} ({who})")
    st.caption("Format sorting uses the Anthropic API if a key is set, otherwise your Claude Code login.")


tab_run, tab_results = st.tabs(["New run", "Results"])

# --------------------------------------------------------------------------- new run
with tab_run:
    st.subheader("Find the reel format that wins for small creators in a niche")
    j = job()
    running = bool(j and not j.done)

    with st.form("run"):
        c1, c2 = st.columns(2)
        kw = c1.text_area("Keywords, one per line", last_queries("keywords", "skincare routine india\nskincare hindi"),
                          height=120)
        ht = c2.text_area("Hashtags, one per line", last_queries("hashtags", "skincareindia"), height=120)
        preset = st.radio("Size", list(PRESETS), horizontal=True)
        with st.expander("Settings"):
            d = Settings()
            a1, a2, a3 = st.columns(3)
            max_followers = a1.number_input("Follower cap", 1000, 1_000_000, d.max_followers, step=1000)
            min_hit = a2.number_input("Hit = at least this many comments", 0, 100_000, d.min_hit_comments, step=50)
            hit_multiple = a3.number_input("…and at least this × the format's median (0 = off)", 0.0, 100.0,
                                           float(d.hit_multiple), step=1.0)
            b1, b2, b3 = st.columns(3)
            win_from = b1.number_input("Reels posted from (days ago)", 2, 365, d.window_start_days,
                                       help="Nothing older than this is used. 60 = about 2 months.")
            win_to = b2.number_input("…to (days ago)", 0, 364, d.window_end_days,
                                     help="The newest days are left out so comment counts can settle.")
            per_creator = b3.number_input("Latest reels per creator", 3, 200, d.reels_per_creator,
                                          help="Only each creator's most recent reels in the window are used.")
            w1, w2, _ = st.columns(3)
            woman_cam = w1.checkbox("Only women", d.woman_on_camera,
                                    help="Claude looks at the covers of each creator's 5 newest reels. She passes "
                                         "when a woman is the main person in at least 2. Whether she talks is "
                                         "checked from transcripts, not covers. Uses your Claude login, no treg cost.")
            th_share = w2.number_input("…and at least this share of talking-head reels (0 = off)", 0.0, 1.0,
                                       float(d.min_talking_head_share), step=0.1,
                                       help="First her 5 newest reels are transcribed: she must speak (20+ words) "
                                            "in at least 2, or she is dropped before the rest of her reels are "
                                            "bought (about $0.015 a creator). Then, from the labels of all her "
                                            "reels, at least this share must be talking head. Creators who fail "
                                            "either are replaced by the next ones. 0 = both off.")
            song_skip = st.checkbox("Skip transcripts for song-only reels", d.song_skip)
            o1, o2, o3 = st.columns(3)
            per_search_override = o1.number_input(
                "Creators per keyword/hashtag (0 = use size)", 0, 200, 0,
                help="Each keyword and hashtag needs this many qualified creators of its own. A creator counts "
                     "for every search she showed up in. Searches that run out of results stop short.")
            cost_override = o2.number_input("Spend cap in USD (0 = use size)", 0.0, 500.0, 0.0, step=1.0,
                                            help="The run stops when treg spend reaches this. A full run has "
                                                 "no cap of its own, so set one here.")
            classifier = o3.selectbox("AI for formats", ["auto", "cli", "api"])
        go = st.form_submit_button("Start run", type="primary", disabled=running)

    if go:
        save_queries(kw, ht)
        keywords = [x.strip() for x in kw.splitlines() if x.strip()]
        hashtags = [x.strip().lstrip("#") for x in ht.splitlines() if x.strip()]
        if not keywords and not hashtags:
            st.error("Add at least one keyword or hashtag.")
        elif win_to >= win_from:
            st.error("The window's start must be further back than its end.")
        elif not cost_override and not PRESETS[preset]["max_cost_usd"]:
            per = int(per_search_override) or PRESETS[preset]["creators_per_query"]
            st.error(estimate(len(keywords) + len(hashtags), per) + " Set a spend cap under Settings to start.")
        else:
            p = dict(PRESETS[preset])
            if per_search_override:
                p["creators_per_query"] = int(per_search_override)
            if cost_override:
                p["max_cost_usd"] = float(cost_override)
            s = Settings(keywords=keywords, hashtags=hashtags, max_followers=int(max_followers),
                         hit_multiple=float(hit_multiple), min_hit_comments=int(min_hit),
                         min_good_share=0.0,
                         woman_on_camera=bool(woman_cam), min_talking_head_share=float(th_share),
                         window_start_days=int(win_from), window_end_days=int(win_to),
                         reels_per_creator=int(per_creator), song_skip=song_skip,
                         classifier=classifier, db_path=DB_PATH, treg_token=key or None, **p)
            if job() and not job().done:        # started meanwhile from another tab
                st.error("A run is already going. Stop it or wait for it to finish.")
            else:
                _current()["job"] = Job(s)
                job().start()
                st.rerun()

    @st.fragment(run_every=1.0)
    def progress():
        j = job()
        if not j:
            st.info("Pick keywords and hashtags, then start a run. Each keyword and hashtag gets its own "
                    "creators: the quick test finds 1 per search (capped at $0.50), a full run 30 per search. "
                    "A full run needs a spend cap under Settings; starting without one shows its cost estimate. "
                    "Comments are not read or sorted.")
            return
        if j.done and running:
            st.rerun()                          # the whole page, so Start run is enabled again
        elapsed = int(time.time() - j.started)
        if not j.done:
            stopping = bool(j.run and j.run.stopped)
            skipping = bool(j.run and j.run._skip_sort.is_set())
            p1, p2 = st.columns([3, 1])
            p1.write(f"**{'Stopping' if stopping else 'Running'}** · {elapsed // 60}:{elapsed % 60:02d}")
            if stopping:
                p1.caption("Finishing the current step, then scoring." if skipping else
                           "No more searching. Sorting and scoring the creators found so far.")
            if p2.button("Skip sorting" if stopping else "Stop run", key="stop_run", width="stretch",
                         disabled=not j.run or skipping,
                         help="Score only the reels already sorted into formats." if stopping else
                              "Stops searching and spending treg credit. The creators found so far are still "
                              "sorted and scored."):
                j.run.request_stop()
                st.rerun(scope="fragment")
        elif j.error:
            st.error(f"Run failed: {j.error}")
        else:
            s = j.summary or {}
            win = ", ".join(s.get("winning_formats") or []) or "no format had a hit"
            how = "stopped after" if s.get("status") == "stopped" else "finished in"
            st.success(f"Run {j.run_id} {how} {s.get('seconds', elapsed)}s: winning format **{win}**. "
                       f"treg ${s.get('treg_cost_usd', 0):.3f}, AI ${s.get('ai_cost_usd', 0):.4f}. "
                       "Open the Results tab.")
        st.code("\n".join(j.lines[-40:]) or "starting…", language=None)

    progress()

# --------------------------------------------------------------------------- results
with tab_results:
    runs = runs_table()
    if runs.empty:
        st.info("No runs yet.")
        st.stop()

    def label(r):
        inp = json.loads(r.inputs_json or "{}")
        q = ", ".join((inp.get("keywords") or []) + ["#" + h for h in inp.get("hashtags") or []])
        when = datetime.fromtimestamp(r.started_at).strftime("%d %b %H:%M")
        return f"Run {r.run_id} · {when} · {r.status} · {q[:60]}"

    opts = {label(r): r for r in runs.itertuples()}
    r = opts[st.selectbox("Run", list(opts))]
    inputs = json.loads(r.inputs_json or "{}")
    window = tuple(df("SELECT window_start, window_end FROM ig_research_runs WHERE run_id=?", (r.run_id,)).iloc[0])

    d = Settings()
    st.caption("Change the hit rule to re-score this run from stored data. No API calls, no cost.")
    s1, s2, s3, s4 = st.columns(4)
    minc = s1.number_input("Hit = at least this many comments", 0, 100_000,
                           int(inputs.get("min_hit_comments", d.min_hit_comments)), step=50, key=f"c{r.run_id}")
    mult = s2.number_input("…and ≥ this × median (0 = off)", 0.0, 100.0,
                           float(inputs.get("hit_multiple", d.hit_multiple)), step=1.0, key=f"m{r.run_id}")
    minr = s3.number_input("Reels needed in a format", 2, 20, int(inputs.get("min_reels", d.min_reels)), key=f"r{r.run_id}")
    by = s4.radio("Score by", ["Format", "Delivery"], horizontal=True, key=f"b{r.run_id}",
                  help="Format: what the reel is (a life-lessons list, a hot take…). Delivery: how it is shot "
                       "(talking head, voiceover…).")
    score_key = by.lower()

    creators, scores, top, counts, reels = rescore(r.run_id, window, mult, minc, minr,
                                                   inputs.get("reels_per_creator"), score_key, 0.0)
    n_q, n_nohit = len(creators), int((creators["Best format"] == "no hit").sum()) if len(creators) else 0

    st.header(f"Winning format: {', '.join(top)}" if top else "No winning format: no creator had a hit")
    k1, k2, k3, k4 = st.columns(4)
    per_q = inputs.get("creators_per_query") or 0
    n_searches = len(inputs.get("keywords") or []) + len(inputs.get("hashtags") or [])
    k1.metric("Creators qualified",
              f"{n_q} / {per_q} per search" if per_q else f"{n_q} / {inputs.get('target_creators', '?')}",
              help=f"Target: {per_q} for each of {n_searches} searches; a creator counts for every search she "
                   "showed up in." if per_q else "Older run: one shared target for all searches.")
    k2.metric("Creators with no hit", n_nohit)
    k3.metric("Reels scored", len(reels))
    k4.metric("Cost", f"${(r.treg_cost_usd or 0) + (r.ai_cost_usd or 0):.3f}",
              help=f"treg ${r.treg_cost_usd or 0:.3f} + AI ${r.ai_cost_usd or 0:.4f}")

    # ---- format buckets: every format the reels were sorted into
    if len(reels):
        rb = pd.DataFrame({"Format": reels[score_key].fillna("unsorted").replace("", "unsorted"),
                           "user_id": reels["user_id"],
                           "comments": pd.to_numeric(reels["comments"], errors="coerce")})
        buckets = rb.groupby("Format").agg(Reels=("user_id", "size"), Creators=("user_id", "nunique"),
                                           **{"Median comments": ("comments", "median")}).reset_index()
        if len(scores):
            sc = scores.groupby("Format").agg(**{"Creators scored": ("Creator", "nunique"),
                                                "Hits": ("Hits", "sum")}).reset_index()
            buckets = buckets.merge(sc, on="Format", how="left")
        else:
            buckets["Creators scored"], buckets["Hits"] = 0, 0
        buckets["Best for"] = buckets["Format"].map(lambda f: counts.get(f, 0))
        buckets = buckets.fillna({"Creators scored": 0, "Hits": 0}).astype(
            {"Creators scored": int, "Hits": int}).sort_values("Reels", ascending=False)

        st.subheader("Format buckets")
        st.caption(f"Every reel sorted into a format. \"Creators scored\" posted at least {minr} reels in it; "
                   "a hit is a reel that beat the hit rule; \"Best for\" counts creators whose best format it is.")
        fb = alt.Chart(buckets).mark_bar(color=BAR, size=18, cornerRadiusEnd=4).encode(
            x=alt.X("Reels:Q", axis=alt.Axis(tickMinStep=1, grid=True, gridOpacity=0.15, title="Reels")),
            y=alt.Y("Format:N", sort="-x", title=None),
            tooltip=["Format", "Reels", "Creators", "Median comments", "Creators scored", "Hits", "Best for"])
        fl = fb.mark_text(align="left", dx=6).encode(text="Reels:Q")
        left, right = st.columns([3, 4])
        left.altair_chart((fb + fl).properties(height=30 * len(buckets) + 30), width="stretch")
        right.dataframe(buckets, hide_index=True, width="stretch",
                        column_config={"Median comments": st.column_config.NumberColumn(format="%.1f")})

    if counts:
        cdf = pd.DataFrame(counts.most_common(), columns=["Format", "Creators"])
        h = 34 * len(cdf) + 30
        bars = alt.Chart(cdf).mark_bar(color=BAR, size=20, cornerRadiusEnd=4).encode(
            x=alt.X("Creators:Q", axis=alt.Axis(tickMinStep=1, grid=True, gridOpacity=0.15, title="Creators")),
            y=alt.Y("Format:N", sort="-x", title=None),
            tooltip=["Format", "Creators"])
        labels = bars.mark_text(align="left", dx=6).encode(text="Creators:Q")
        st.subheader("Creators per best format")
        st.altair_chart((bars + labels).properties(height=h), width="stretch")

    # ---- best formats by search: which keyword or hashtag found each creator, and what wins for her
    st.subheader(f"Best {by.lower()}s by search")
    st.caption("Each creator counts under every keyword or hashtag whose search results she showed up in. Her best "
               f"{by.lower()} comes from her own latest reels, not from the reels in that search. Searches that "
               "found no qualified creator are listed too.")
    best_of = {str(u).rstrip("/").rsplit("/", 1)[-1].lower(): f
               for u, f in zip(creators["Creator"], creators["Best format"])}
    found = df("""SELECT query, query_type, COUNT(*) AS reels, GROUP_CONCAT(DISTINCT lower(username)) AS users
                  FROM ig_research_discovery WHERE run_id=? GROUP BY query, query_type""", (r.run_id,))
    seen = {(x.query_type, x.query) for x in found.itertuples()}
    rows_q = []
    for x in found.itertuples():
        mine = [best_of[u] for u in (x.users or "").split(",") if u in best_of]
        wins = Counter(f for f in mine if f != "no hit")
        rows_q.append({"Search": ("#" if x.query_type == "hashtag" else "") + x.query,
                       "Type": x.query_type, "Reels found": int(x.reels), "Qualified creators": len(mine),
                       "Target": per_q or None,
                       "Creators with a hit": sum(wins.values()),
                       f"Top {by.lower()}": ", ".join(f for f, n in wins.most_common() if n == max(wins.values()))
                       if wins else "",
                       f"Best {by.lower()} counts": " · ".join(f"{f} {n}" for f, n in wins.most_common())})
    for kind, key in (("keyword", "keywords"), ("hashtag", "hashtags")):
        for q in inputs.get(key) or []:
            if (kind, q) not in seen:
                rows_q.append({"Search": ("#" if kind == "hashtag" else "") + q, "Type": kind, "Reels found": 0,
                               "Qualified creators": 0, "Target": per_q or None, "Creators with a hit": 0,
                               f"Top {by.lower()}": "", f"Best {by.lower()} counts": ""})
    by_q = pd.DataFrame(rows_q)
    if by_q.empty:
        st.caption("No search results were stored for this run.")
    else:
        show = st.radio("Show", ["All", "Hashtags", "Keywords"], horizontal=True, key=f"q{r.run_id}")
        if show != "All":
            by_q = by_q[by_q["Type"] == show[:-1].lower()]
        st.dataframe(by_q.sort_values(["Creators with a hit", "Qualified creators", "Reels found"],
                                      ascending=False),
                     hide_index=True, width="stretch",
                     column_config={f"Best {by.lower()} counts": st.column_config.TextColumn(width="large")})

    st.subheader("Each creator")
    st.dataframe(creators.sort_values(["Hit rate", "Reels"], ascending=False), hide_index=True,
                 width="stretch",
                 column_config={
                     "Creator": st.column_config.LinkColumn(display_text=r"instagram\.com/([^/]+)"),
                     "Followers": st.column_config.NumberColumn(format="%d"),
                     "Hit rate": st.column_config.ProgressColumn(format="percent", min_value=0, max_value=1),
                 })

    with st.expander("Format scores for every creator"):
        st.dataframe(scores, hide_index=True, width="stretch",
                     column_config={"Hit rate": st.column_config.NumberColumn(format="percent")})

    with st.expander(f"Reels ({len(reels)})"):
        if len(reels):
            rv = reels.assign(
                Reel="https://www.instagram.com/reel/" + reels.shortcode + "/",
                Posted=pd.to_datetime(reels.taken_at, unit="s").dt.strftime("%d %b"),
                Creator=reels.user_id.map(dict(zip(
                    df("SELECT user_id, username FROM ig_research_creators").user_id,
                    df("SELECT user_id, username FROM ig_research_creators").username))),
            )[["Creator", "Reel", "Posted", "views", "likes", "comments", "duration", "content_pattern", "format", "delivery", "format_reason", "audio_title", "transcript_status", "transcript", "caption"]]
            st.dataframe(rv.sort_values(["Creator", "Posted"]), hide_index=True, width="stretch",
                         column_config={"Reel": st.column_config.LinkColumn(display_text="open"),
                                        "duration": st.column_config.NumberColumn("seconds", format="%d"),
                                        "content_pattern": st.column_config.TextColumn("what it is", width="medium"),
                                        "format_reason": st.column_config.TextColumn("why this format", width="large")})

    with st.expander("How creators were picked"):
        picked = df("""SELECT queue_rank AS "Search order", username AS Creator, status AS Status,
                              followers AS Followers, reels_in_window AS "Reels in window", note AS Note
                       FROM ig_research_run_creators WHERE run_id=? AND status!='not_checked'
                       ORDER BY queue_rank""", (r.run_id,))
        st.dataframe(picked.Status.value_counts().rename("Creators"), width="content")
        st.dataframe(picked, hide_index=True, width="stretch")
