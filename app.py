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
from dataclasses import dataclass, field
from datetime import datetime

import altair as alt
import pandas as pd
import streamlit as st

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from igr import report  # noqa: E402
from igr.pipeline import Run, Settings  # noqa: E402
from igr.rules import best_format, score_creator, winners  # noqa: E402
from igr.treg import TregError, balance  # noqa: E402

DB_PATH = os.path.join(HERE, "data", "igr.sqlite")
BAR = "#257de0"

PRESETS = {
    "Quick test (about 2 min)": dict(target_creators=3, initial_reels=40, max_cost_usd=0.30),
    "Full run (30 creators)": dict(target_creators=30, initial_reels=150, max_cost_usd=3.00),
}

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

    def log(self, msg: str):
        self.lines.append(f"{datetime.now():%H:%M:%S}  {msg}")

    def start(self):
        threading.Thread(target=self._go, daemon=True).start()

    def _go(self):
        try:
            run = Run(self.settings, log=self.log)
            self.run_id = run.run_id
            self.summary = run.execute()
            report.write(run.db, self.summary, os.path.join(HERE, "runs"))
        except Exception as e:  # shown in the page, kept in the run row
            self.error = f"{type(e).__name__}: {e}"
            self.log(f"Failed: {self.error}")
        finally:
            self.done = True


def job() -> Job | None:
    return st.session_state.get("job")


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


def runs_table():
    return df("""SELECT run_id, started_at, finished_at, status, inputs_json, treg_cost_usd, ai_cost_usd, summary_json
                 FROM ig_research_runs ORDER BY run_id DESC""")


def rescore(run_id: int, window: tuple[int, int], multiple: float, min_comments: int, min_reels: int):
    """Best format per creator from stored reels: free, no API calls."""
    creators = df("""SELECT rc.username, rc.user_id, rc.followers, rc.reels_in_window
                     FROM ig_research_run_creators rc WHERE rc.run_id=? AND rc.status='qualified'
                     ORDER BY rc.queue_rank""", (run_id,))
    reels = df("""SELECT r.* FROM ig_research_reels r JOIN ig_research_run_creators rc
                  ON rc.user_id=r.user_id AND rc.run_id=? AND rc.status='qualified'
                  WHERE r.taken_at BETWEEN ? AND ?""", (run_id, *window))
    reels = reels.astype(object).where(pd.notna(reels), None)    # NaN would count as a format
    rows, scores_rows, best_by = [], [], {}
    for c in creators.itertuples():
        rs = reels[reels.user_id == c.user_id].to_dict("records")
        scores = score_creator(rs, multiple=multiple, min_hit_comments=min_comments, min_reels=min_reels)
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
    return pd.DataFrame(rows), pd.DataFrame(scores_rows), top, counts, reels


# --------------------------------------------------------------------------- sidebar
with st.sidebar:
    st.header("treg key")
    key = st.text_input("Key for this session", type="password", key="treg_key",
                        help="Kept in this browser session only; never saved to disk or the database. "
                             "Leave empty to use the treg CLI's own login.")
    if st.button("Check key and balance", width="stretch"):
        try:
            st.session_state["balance"] = (balance(key or None), "this key" if key else "CLI login")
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
        kw = c1.text_area("Keywords, one per line", "skincare routine india\nskincare hindi", height=120)
        ht = c2.text_area("Hashtags, one per line", "skincareindia", height=120)
        preset = st.radio("Size", list(PRESETS), horizontal=True)
        with st.expander("Settings"):
            d = Settings()
            a1, a2, a3 = st.columns(3)
            max_followers = a1.number_input("Follower cap", 1000, 1_000_000, d.max_followers, step=1000)
            hit_multiple = a2.number_input("Hit = comments ≥ this × median", 1.0, 100.0, float(d.hit_multiple), step=1.0)
            min_hit = a3.number_input("…and at least this many comments", 0, 10_000, d.min_hit_comments)
            b1, b2, b3 = st.columns(3)
            win_from = b1.number_input("Reels posted from (days ago)", 2, 365, d.window_start_days)
            win_to = b2.number_input("…to (days ago)", 0, 364, d.window_end_days)
            song_skip = b3.checkbox("Skip transcripts for song-only reels", d.song_skip)
            o1, o2, o3 = st.columns(3)
            creators_override = o1.number_input("Creators (0 = use size)", 0, 200, 0)
            cost_override = o2.number_input("Spend cap in USD (0 = use size)", 0.0, 20.0, 0.0, step=0.5)
            classifier = o3.selectbox("AI for formats", ["auto", "cli", "api"])
        go = st.form_submit_button("Start run", type="primary", disabled=running)

    if go:
        keywords = [x.strip() for x in kw.splitlines() if x.strip()]
        hashtags = [x.strip().lstrip("#") for x in ht.splitlines() if x.strip()]
        if not keywords and not hashtags:
            st.error("Add at least one keyword or hashtag.")
        elif win_to >= win_from:
            st.error("The window's start must be further back than its end.")
        else:
            p = dict(PRESETS[preset])
            if creators_override:
                p["target_creators"] = int(creators_override)
            if cost_override:
                p["max_cost_usd"] = float(cost_override)
            s = Settings(keywords=keywords, hashtags=hashtags, max_followers=int(max_followers),
                         hit_multiple=float(hit_multiple), min_hit_comments=int(min_hit),
                         window_start_days=int(win_from), window_end_days=int(win_to), song_skip=song_skip,
                         classifier=classifier, db_path=DB_PATH, treg_token=key or None, **p)
            st.session_state["job"] = Job(s)
            st.session_state["job"].start()
            st.rerun()

    @st.fragment(run_every=1.0)
    def progress():
        j = job()
        if not j:
            st.info("Pick keywords and hashtags, then start a run. The quick test checks 3 creators and costs "
                    "under $0.10; a full run is about $0.50–0.80.")
            return
        elapsed = int(time.time() - j.started)
        if not j.done:
            st.write(f"**Running** · {elapsed // 60}:{elapsed % 60:02d}")
        elif j.error:
            st.error(f"Run failed: {j.error}")
        else:
            s = j.summary or {}
            win = ", ".join(s.get("winning_formats") or []) or "no format had a hit"
            st.success(f"Run {j.run_id} finished in {s.get('seconds', elapsed)}s: winning format **{win}**. "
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

    st.caption("Change the hit rule to re-score this run from stored data. No API calls, no cost.")
    s1, s2, s3 = st.columns(3)
    mult = s1.number_input("Hit = comments ≥ this × median", 1.0, 100.0,
                           float(inputs.get("hit_multiple", 20)), step=1.0, key=f"m{r.run_id}")
    minc = s2.number_input("…and at least", 0, 10_000, int(inputs.get("min_hit_comments", 20)), key=f"c{r.run_id}")
    minr = s3.number_input("Reels needed in a format", 2, 20, int(inputs.get("min_reels", 3)), key=f"r{r.run_id}")

    creators, scores, top, counts, reels = rescore(r.run_id, window, mult, minc, minr)
    n_q, n_nohit = len(creators), int((creators["Best format"] == "no hit").sum()) if len(creators) else 0

    st.header(f"Winning format: {', '.join(top)}" if top else "No winning format: no creator had a hit")
    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Creators qualified", f"{n_q} / {inputs.get('target_creators', '?')}")
    k2.metric("Creators with no hit", n_nohit)
    k3.metric("Reels scored", len(reels))
    k4.metric("Cost", f"${(r.treg_cost_usd or 0) + (r.ai_cost_usd or 0):.3f}",
              help=f"treg ${r.treg_cost_usd or 0:.3f} + AI ${r.ai_cost_usd or 0:.4f}")

    # ---- format buckets: every format the reels were sorted into
    if len(reels):
        rb = pd.DataFrame({"Format": reels["format"].fillna("unsorted").replace("", "unsorted"),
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
            )[["Creator", "Reel", "Posted", "views", "likes", "comments", "duration", "audio_title",
               "transcript_status", "format", "format_reason", "transcript", "caption"]]
            st.dataframe(rv.sort_values(["Creator", "Posted"]), hide_index=True, width="stretch",
                         column_config={"Reel": st.column_config.LinkColumn(display_text="open"),
                                        "duration": st.column_config.NumberColumn("seconds", format="%d"),
                                        "format_reason": st.column_config.TextColumn("why this format", width="large")})

    with st.expander("How creators were picked"):
        picked = df("""SELECT queue_rank AS "Search order", username AS Creator, status AS Status,
                              followers AS Followers, reels_in_window AS "Reels in window", note AS Note
                       FROM ig_research_run_creators WHERE run_id=? AND status!='not_checked'
                       ORDER BY queue_rank""", (r.run_id,))
        st.dataframe(picked.Status.value_counts().rename("Creators"), width="content")
        st.dataframe(picked, hide_index=True, width="stretch")
