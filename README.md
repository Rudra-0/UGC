# Reel format research

Finds which Instagram reel format (a life-lessons list, a hot take, a storytime, a skit, a trend and so on) wins for small creators in a niche.

You give it search phrases and hashtags. It finds the top reels for them, picks creators under a follower cap, pulls each creator's latest 30 reels from the last 2 months, transcribes them, has Claude read each reel's words and label what it is, and scores which format brings each creator the most comment hits. A **hit** is a reel with **150 or more comments**; both that number and an optional "× the format's median" rule can be changed. An optional check, off by default, also needs a share of the comments to be good: people asking for the link or app, asking for a guide, or really talking (not emojis, bare tags or "nice").

A Streamlit dashboard starts runs, shows progress and lets you re-score results without paying again. All data comes through [treg](https://treg.to); nothing else needs an API key.

> Proof of concept. Each qualified creator costs roughly $0.02–0.04 in treg calls plus $0.05–0.08 of Claude usage (Sonnet), and takes about 1.5–2 minutes. The target is per search, so 5 searches × 30 creators can mean up to 150 creators. A quick test finds 1 creator per search and is capped at $0.50 of treg credit. The spend cap covers treg only, not Claude.

## Quick start

```bash
git clone https://github.com/Rudra-0/UGC.git
cd UGC
./setup.sh          # Python environment, packages, checks treg and Claude
./dashboard.sh      # then open http://localhost:8501
```

You need Python 3.10+, a signed-in [treg](https://treg.to) account with credit, and either Claude Code or an Anthropic API key. **[SETUP.md](SETUP.md)** walks through each step, and has a troubleshooting table.

## Run from the terminal

```bash
.venv/bin/python run.py \
  --keywords "skincare routine india" "skincare hindi" \
  --hashtags skincareindia desiskincare
```

Format sorting uses the official Anthropic SDK when an API key or `ant auth login` profile is present. Otherwise it uses headless Claude Code (`claude -p`, Sonnet) with your existing Claude Code login.

Results go to `runs/run_<id>/`:

| File | What's in it |
|---|---|
| `report.md` | Winning format, creators per best format, each creator's best format and hit rate |
| `creators.csv` | Every creator checked, in search order, with why they were kept or dropped |
| `format_scores.csv` | Each qualified creator's score in every format with 3+ reels |
| `reels.csv` | Every scored reel with stats, audio, transcript status, what it is, format, delivery and the AI's reason |
| `summary.json` | Everything above plus cost and timing |

## Settings

| Flag | Default | Meaning |
|---|---|---|
| `--creators-per-search` | 30 | Qualified creators each keyword and hashtag needs of its own; a creator counts for every search she showed up in. 0 = use one shared `--creators` total |
| `--creators` | 30 | Shared total, only used with `--creators-per-search 0` |
| `--max-followers` | 20000 | Follower cap |
| `--initial-reels` | 150 | Reels pooled from search before checking creators; more pages are fetched if 30 don't qualify |
| `--max-reels` | 0 (no cap) | Cap on the search pool; the spend cap still stops a run |
| `--window` | 60 3 | Reels posted between 60 and 3 days ago; nothing older is used |
| `--reels-per-creator` | 30 | Only each creator's latest 30 reels in the window |
| `--min-reels` | 3 | Reels needed in the window to qualify, and in a format to score it |
| `--min-hit-comments` | 150 | Hit = a reel with at least this many comments… |
| `--hit-multiple` | 0 (off) | …and at least this × the format's median, if set |
| `--min-good-share` | 0 (off) | …and at least this share of good comments; 0 = comments are not read or sorted |
| `--comments-per-reel` | 45 | Comments read from each reel over the comment bar |
| `--any-creator` | off | Skip the woman-in-the-covers check |
| `--min-talking-head` | 0.5 | Share of a creator's reels that must be talking head (0 = off, also turns off the speech sample) |
| `--speech-sample` | 5 | Newest reels transcribed first to check she speaks (0 = off) |
| `--min-speech` | 2 | …she must speak (20+ words) in at least this many of them |
| `--no-song-skip` | off | Transcribe song-only reels too |
| `--max-cost` | 3.00 | Stop when treg spend for the run reaches this (USD) |
| `--classifier` | auto | `api`, `cli` or `auto` |

## How it works

1. **Search.** Each keyword goes through AnyAPI reel search and each hashtag through ScrapeCreators hashtag search (reels only), both via treg. Results are merged in turns by rank into one pool.
2. **Qualify.** Creators are taken in pool order. Each gets a profile lookup (cached for 7 days). Those under the follower cap have their latest 30 reels from the last 60 days (leaving out the last 3) pulled from TikHub. A creator who posts daily is covered by about a month; one who posts less is covered back to 2 months, never further. A creator qualifies with 3+ reels, and only if Claude sees a woman as the main person in at least 2 of the covers of her 5 newest reels. Covers decide only who is in the reels, not whether she talks: thumbnails are picked for looks. Next her 5 newest reels are transcribed (about $0.015), and she is dropped unless she speaks (20+ words) in at least 2 of them; song-only reels count as silent. These transcripts are kept, so they are not bought again. After all her reels are transcribed and labelled, she must also have 50%+ talking-head reels; creators who don't are replaced by the next ones in the queue. Checking stops at the target; if the queue runs dry, the next search pages are fetched.
3. **Transcripts.** One transcript per reel (AnyAPI, flat price, $0.003 cap per call). Song-only reels are skipped: a licensed song, not a sound effect, playing for at least 90% of a video of 60 seconds or less. 10% of skipped reels are transcribed as a spot check, and if more than 20% of those have the creator speaking, the rest are transcribed too.
4. **Labels.** Claude (Sonnet through Claude Code, Haiku through the API) reads each reel's full caption and transcript, in batches of 20, and gives it three labels:
   - **what it is**: a short line in the reel's own words, like "list: 5 things I learned before turning 25";
   - **format**: its content structure, from a shared list of 27 (life-lessons list, tips list, signs/flags list, hot take, storytime, myth vs fact, Q&A reply, skit, GRWM chat, trend lip-sync and so on), which grows when nothing fits;
   - **delivery**: how it is shot (talking head, voiceover, acted, on-screen text, lip-sync/dance, visuals with music, mixed).
   It can't see the video, so text written only on screen (not in the caption) isn't read.
5. **Comments (off by default; set `--min-good-share` above 0).** Reels over the comment bar get about 45 of their top comments read (AnyAPI via treg, about $0.0013 a reel). Claude sorts each comment as a link/app ask, a guide ask, real talk or low effort; the creator's own replies are left out.
6. **Score.** Per creator and format: median comments, hits (150+ comments by default), hit rate. If the comment check is on, a hit also needs its share of good comments, and a reel whose comments couldn't be read counts on its comment count alone. Formats with fewer than 3 reels are skipped. The dashboard can also score by delivery instead of format. Best format = highest hit rate, then more reels, then higher median. Creators with no hit are counted separately and left out of the winner count.

## Storage

SQLite at `data/igr.sqlite`. Tables use the `ig_research_` prefix planned for the Wavelength Postgres:

- `creators`, `reels`: one row each, ever. Stats refresh every run; transcripts and formats are never bought twice.
- `formats`: the shared, growing list.
- `runs`, `discovery`, `run_creators`, `run_scores`: per-run inputs, search pool, creator decisions and score snapshots.
- `api_calls`: every treg call with its cost.

## Re-sort a finished run

```bash
.venv/bin/python resort.py 5     # sorts run 5's reels again and re-scores it; AI cost only, no treg calls
```

Each reel keeps the AI's reason in `format_reason` and its short description in `content_pattern`. A reel with under 20 spoken words can never have `talking_head` delivery.

## Tests

```bash
.venv/bin/python -m unittest discover -s tests
```

## Dashboard

```bash
./dashboard.sh          # http://localhost:8501 (this computer only)
```

- **New run:** keywords, hashtags, size (quick test: 3 creators, about 2 min, under $0.10; full run: 30 creators). Progress streams on the page.
- **Stop run:** ends a run early. Searching and treg spending stop, and the creators found so far are still sorted and scored. Press it again (**Skip sorting**) to score only what is already labelled.
- **treg key (sidebar):** optional, used for this browser session only and never written to disk or the database. Empty means the treg CLI's own login. "Check key and balance" confirms it works.
- **Results:** pick any run; change the hit rule, or score by delivery instead of format, from stored data at no cost.

First-time setup: `./setup.sh` (see [SETUP.md](SETUP.md)).

## Project layout

| Path | What it is |
|---|---|
| `run.py` | Command-line entry point for one run |
| `resort.py` | Sort a finished run's reels again and re-score it (AI only, no treg calls) |
| `app.py`, `dashboard.sh` | Streamlit dashboard |
| `setup.sh` | One-time setup and checks |
| `igr/treg.py` | Calls the treg CLI; logs every call's cost; enforces the run's spending cap |
| `igr/sources.py` | The Instagram endpoints used through treg |
| `igr/pipeline.py` | The run: search, qualify creators, transcribe, sort formats, score |
| `igr/classify.py` | Claude format sorting (API or `claude -p`) |
| `igr/rules.py` | Song-only skip rule, talking-head speech rule, latest-reels cap, hit scoring |
| `igr/db.py` | SQLite storage |
| `igr/report.py` | Writes `runs/run_<id>/` |
| `docs/plan.html` | The pipeline plan as a flowchart page (open it in a browser) |
| `tests/` | Unit tests for the rules and scoring |
