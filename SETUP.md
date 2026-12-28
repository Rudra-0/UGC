# Setup guide

This gets the project running on your own computer. It takes about 10 minutes, most of it signing in to two services.

Works on **macOS and Linux**. On Windows, use [WSL](https://learn.microsoft.com/windows/wsl/install) and follow the Linux steps inside it.

## What you need

| | Why | Cost |
|---|---|---|
| **Python 3.10 or newer** | Runs the pipeline and the dashboard | Free |
| **A treg account with credit** | Every Instagram call (search, profiles, reels, transcripts) goes through [treg](https://treg.to) | Pay per call: roughly $0.02–0.04 per qualified creator |
| **Claude Code**, or an **Anthropic API key** | Claude sorts each reel into a format (Sonnet through Claude Code, Haiku through the API) | About $0.05–0.08 per qualified creator with Sonnet; about a tenth of that with Haiku |
| **git** | To download the project | Free |

You do **not** need your own ScrapeCreators, TikHub, AnyAPI or Meta keys: treg pays those providers and bills your treg balance.

## 1. Download the project

```bash
git clone https://github.com/Rudra-0/UGC.git
cd UGC
```

## 2. Install treg and sign in

```bash
curl -fsSL https://treg.to/install.sh | sh
treg login
```

`treg login` opens your browser and shows a short code to type on the sign-in page. Then check it worked:

```bash
treg            # shows your account, team and balance
```

New accounts get some free credit. To add more: `treg topup`, or the treg dashboard (Team → Billing).

## 3. Set up Claude for format sorting

Pick **one**:

**Option A: Claude Code (simplest if you already use it).** Install it from https://claude.com/claude-code, then run `claude` once and log in. The pipeline calls `claude -p` with the Sonnet model in the background; usage counts against your Claude plan.

**Option B: Anthropic API.** Sign in with `ant auth login` (Anthropic's CLI), or set a key from https://console.anthropic.com:

```bash
export ANTHROPIC_API_KEY=...     # add to ~/.zshrc or ~/.bashrc to keep it
```

When API credentials are present they are used automatically; otherwise the pipeline falls back to Claude Code.

## 4. Run the setup script

```bash
./setup.sh
```

It creates a private Python environment in `.venv`, installs the dashboard's packages (Streamlit, pandas, Altair, Anthropic SDK), checks treg and Claude, and runs the tests. Anything still missing is listed as `[todo]` with the command that fixes it. You can run it again any time.

<details>
<summary>Doing it by hand instead</summary>

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m unittest discover -s tests
```
</details>

## 5. Start the dashboard

```bash
./dashboard.sh
```

Open **http://localhost:8501**. It only listens on your own computer, because anyone who can open it can spend your treg balance.

Your first run:

1. **New run** tab: type a few search phrases under *Keywords* and a hashtag or two under *Hashtags*, one per line.
2. Leave the size on **Quick test (1 creator per search)**, capped at $0.50 of treg credit.
3. Click **Start run** and watch the log.
4. Open the **Results** tab when it says finished.

To stop the dashboard, press `Ctrl+C` in its terminal.

## 6. Or run from the terminal

```bash
.venv/bin/python run.py --keywords "skincare routine india" "skincare hindi" --hashtags skincareindia --creators-per-search 1 --initial-reels 40 --max-cost 0.50
```

For a full run, drop `--creators-per-search 1 --initial-reels 40` to get 30 creators per search, and raise `--max-cost` to what you want to spend on treg. Results land in `runs/run_<id>/`; see the README for every option.

## Using a different treg account

Either sign the CLI in to the other account:

```bash
treg logout
treg login
```

or paste a treg key into the **treg key** box in the dashboard's sidebar. A key there is used for that browser session only and never saved. For the terminal, keep it out of your shell history like this:

```bash
read -s "TREG_TOKEN?treg key: " && export TREG_TOKEN      # zsh
read -s -p "treg key: " TREG_TOKEN && export TREG_TOKEN    # bash
```

## Where your data goes

Everything stays on your computer:

- `data/igr.sqlite`: creators, reels, transcripts, formats, every run and every treg call with its cost. Transcripts and formats are stored once and never paid for twice.
- `runs/run_<id>/`: each run's report and CSV files.

Both folders are in `.gitignore`. They contain other people's Instagram data, so don't commit or share them.

## Troubleshooting

| You see | Fix |
|---|---|
| `treg: not signed in, or this token is invalid` | `treg login`, or check the key in the sidebar |
| `402 insufficient_balance` from treg | Top up with `treg topup` |
| `classifier (claude -p) error: Not logged in` | Run `claude` once and log in, or set `ANTHROPIC_API_KEY` |
| `command not found: treg` / `claude` | Open a new terminal after installing, or add the install folder to your `PATH` |
| `Port 8501 is already in use` | Another dashboard is running. Close it, or `./dashboard.sh --server.port 8502` |
| `.venv/bin/streamlit: not found` | Run `./setup.sh` first |
| Run says "search exhausted" before reaching the creator target | Add more keywords or hashtags, or raise the follower cap |
| "Winning format: none" | No creator had a reel with 150+ comments. On the Results tab, lower the comment bar (try 100) to re-score for free |
| Reels over 2 minutes show `too_long` | By design: transcripts over 120 seconds cost 25–50× more, so those reels are sorted from their caption |
