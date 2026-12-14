# Reel format research

Finds which Instagram reel format (talking head, skit, trend/lip-sync, listicle, voiceover and so on) wins for small creators in a niche.

You give it search phrases and hashtags. It finds the top reels for them, picks creators under a follower cap, pulls every reel they posted in the last month, transcribes them, has Claude sort each reel into a format, and scores which format brings each creator the most comment hits. A **hit** is a reel whose comments are at least 20× the creator's median for that format and at least 20 in total.

A Streamlit dashboard starts runs, shows progress and lets you re-score results without paying again. All data comes through [treg](https://treg.to); nothing else needs an API key.

> Proof of concept. A full 30-creator run costs about $0.80 in treg calls plus about $0.08 of Claude, and takes about 25 minutes. A 3-creator quick test costs a few cents and takes about 2 minutes.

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

Format sorting uses the official Anthropic SDK when an API key or `ant auth login` profile is present. Otherwise it uses headless Claude Code (`claude -p`, Haiku) with your existing Claude Code login.

Results go to `runs/run_<id>/`:

| File | What's in it |
|---|---|
| `report.md` | Winning format, creators per best format, each creator's best format and hit rate |
| `creators.csv` | Every creator checked, in search order, with why they were kept or dropped |
| `format_scores.csv` | Each qualified creator's score in every format with 3+ reels |
| `reels.csv` | Every scored reel with stats, audio, transcript status, format and the AI's reason |
| `summary.json` | Everything above plus cost and timing |

## Settings

| Flag | Default | Meaning |
|---|---|---|
| `--creators` | 30 | Creators to qualify before stopping |
| `--max-followers` | 20000 | Follower cap |
| `--initial-reels` | 150 | Reels pooled from search before checking creators; more pages are fetched if 30 don't qualify |
| `--max-reels` | 1000 | Safety cap on the search pool |
| `--window` | 33 3 | Reels posted between 33 and 3 days ago |
| `--min-reels` | 3 | Reels needed in the window to qualify, and in a format to score it |
| `--hit-multiple` | 20 | Hit = comments ≥ this × the format's median… |
| `--min-hit-comments` | 20 | …and at least this many comments |
| `--no-song-skip` | off | Transcribe song-only reels too |
| `--max-cost` | 3.00 | Stop when treg spend for the run reaches this (USD) |
| `--classifier` | auto | `api`, `cli` or `auto` |

## How it works

1. **Search.** Each keyword goes through AnyAPI reel search and each hashtag through ScrapeCreators hashtag search (reels only), both via treg. Results are merged in turns by rank into one pool.
2. **Qualify.** Creators are taken in pool order. Each gets a profile lookup (cached for 7 days). Those under the follower cap have their reels from the window pulled from TikHub, and a creator qualifies with 3+ reels. Checking stops at the target; if the queue runs dry, the next search pages are fetched.
3. **Transcripts.** One transcript per reel (AnyAPI, flat price, $0.003 cap per call). Song-only reels are skipped: a licensed song, not a sound effect, playing for at least 90% of a video of 60 seconds or less. 10% of skipped reels are transcribed as a spot check, and if more than 20% of those have the creator speaking, the rest are transcribed too.
4. **Formats.** Claude Haiku sorts reels in batches of 20 against a shared list that starts with 14 seed formats and grows when nothing fits.
5. **Score.** Per creator and format: median comments, hits, hit rate. Formats with fewer than 3 reels are skipped. Best format = highest hit rate, then more reels, then higher median. Creators with no hit are counted separately and left out of the winner count.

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

Each reel keeps the AI's reason in `format_reason`. A reel with under 20 spoken words can never be `talking_head`.

## Tests

```bash
.venv/bin/python -m unittest discover -s tests
```

## Dashboard

```bash
./dashboard.sh          # http://localhost:8501 (this computer only)
```

- **New run:** keywords, hashtags, size (quick test: 3 creators, about 2 min, under $0.10; full run: 30 creators). Progress streams on the page.
- **treg key (sidebar):** optional, used for this browser session only and never written to disk or the database. Empty means the treg CLI's own login. "Check key and balance" confirms it works.
- **Results:** pick any run; change the hit rule to re-score it from stored data, at no cost.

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
| `igr/rules.py` | Song-only skip rule, talking-head speech rule, hit scoring |
| `igr/db.py` | SQLite storage |
| `igr/report.py` | Writes `runs/run_<id>/` |
| `docs/plan.html` | The pipeline plan as a flowchart page (open it in a browser) |
| `tests/` | Unit tests for the rules and scoring |
