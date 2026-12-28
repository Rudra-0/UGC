"""AI steps: sort reels into formats, and check whether song-only reels really have no speech.

Two backends:
  api - the official Anthropic SDK (used when ANTHROPIC_API_KEY or an `ant auth login` profile exists)
  cli - headless Claude Code (`claude -p`), which uses the existing Claude Code login
"""
from __future__ import annotations

import base64
import json
import os
import threading
import re
import subprocess
import tempfile
from dataclasses import dataclass, field

from .db import COMMENT_KINDS, DELIVERY
from .rules import spoken_words, too_little_speech

_COST_LOCK = threading.Lock()   # cover checks run in parallel threads
API_MODEL = "claude-haiku-5-5"
CLI_MODEL = "sonnet"
# Claude Haiku 5.5 list prices per million tokens (prompts up to 100K tokens).
PRICE_IN, PRICE_OUT = 0.10, 0.50

FORMAT_SCHEMA = {
    "type": "object",
    "properties": {"reels": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "pattern": {"type": "string"},
            "format": {"type": "string"},
            "new_format_description": {"type": "string"},
            "delivery": {"type": "string", "enum": list(DELIVERY)},
            "reason": {"type": "string"},
        },
        "required": ["id", "pattern", "format", "new_format_description", "delivery", "reason"],
        "additionalProperties": False,
    }}},
    "required": ["reels"],
    "additionalProperties": False,
}

SPEECH_SCHEMA = {
    "type": "object",
    "properties": {"reels": {"type": "array", "items": {
        "type": "object",
        "properties": {"id": {"type": "string"}, "creator_speaks": {"type": "boolean"}},
        "required": ["id", "creator_speaks"],
        "additionalProperties": False,
    }}},
    "required": ["reels"],
    "additionalProperties": False,
}

COVER_SCHEMA = {
    "type": "object",
    "properties": {"covers": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "i": {"type": "integer"},
            "woman": {"type": "boolean"},
            "talking": {"type": "boolean"},
            "what": {"type": "string"},
        },
        "required": ["i", "woman", "talking", "what"],
        "additionalProperties": False,
    }}},
    "required": ["covers"],
    "additionalProperties": False,
}

COVER_SYSTEM = """You check Instagram reel cover images for a research tool that looks for women creators who talk on camera.
For each numbered cover answer:
- woman: the main person in the frame appears to be a woman. False when there is no person, only text or scenery,
  a man is the main person, or it is a clip of a film, show or celebrity.
- talking: that woman looks like she is speaking: facing the camera, mid-sentence, or interview/podcast style.
  False for posing, dancing, lip-syncing, or someone just in the background.
- what: a few words on what the cover shows."""

COMMENT_SCHEMA = {
    "type": "object",
    "properties": {"reels": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "comments": {"type": "array", "items": {
                "type": "object",
                "properties": {"i": {"type": "integer"}, "kind": {"type": "string", "enum": list(COMMENT_KINDS)}},
                "required": ["i", "kind"],
                "additionalProperties": False,
            }},
        },
        "required": ["id", "comments"],
        "additionalProperties": False,
    }}},
    "required": ["reels"],
    "additionalProperties": False,
}

COMMENT_SYSTEM = """You sort Instagram reel comments for a research tool. We want reels whose comments show real
interest: people asking for the link or the app, asking for a guide, or actually talking. Not reels full of emojis.

For each reel you get what the reel is, the start of its caption, and its comments numbered by "i".
Give every comment exactly one kind:
{kinds}

Notes:
- Read Hinglish, Hindi and other languages as they are meant.
- If the caption says "comment X to get the link/guide" and the comment is that keyword, it is link_ask or guide_ask.
- An @tag with words of their own ("@riya this is us 😭 we did this in goa") is real_talk; a bare @tag is low_effort.
- A short reply still counts as real_talk when it says something specific ("my mom literally sent me 3 biodatas this week").
Return every reel id once, and every comment "i" once."""

FORMAT_SYSTEM = """You label Instagram reels for a research tool that finds which kinds of reels get the most comments.

For each reel you get its length, its audio, its full caption (with hashtags) and, when available, a transcript of the speech.
Read the actual words first. The hook is usually the first line of the caption or the first sentence spoken, and it
tells you what the reel is: "5 things I learned before turning 25" is a life_lessons_list, "red flags in a guy" is a
signs_flags_list, "unpopular opinion: …" is a hot_take, "story time: my landlord…" is storytime.

Give every reel three labels:
1. pattern: what this reel is, in at most 12 words, in plain English, using the reel's own hook when it has one.
   Examples: "list: 5 things I learned before turning 25", "story: how I quit my job at 23",
   "tips: 3 ways to stop overthinking at night", "opinion: therapy is not only for broken people".
2. format: the content structure, from the list below. This is what the reel is, judged from its words, not its topic
   and not how it is filmed. A list told to camera is a list format, not advice_talk.
3. delivery: how it is shot: {delivery}

Rules for format:
- Use a format from the list whenever one reasonably fits. Return its exact name.
- Only if none fits, invent a new one: a short snake_case name for a content structure (never a topic like "skincare"),
  and a one-sentence description in new_format_description, general enough to reuse for other creators and niches.
  For existing formats, new_format_description is "".
- When the audio is a licensed song, words in the transcript may be song lyrics rather than the creator speaking. Use the song title to tell them apart.
- "not transcribed" means the reel is set to a song with no expected speech: decide from the caption, length and song.
- You cannot see the video or its on-screen text. "creator's own audio" only means the sound was uploaded with the reel: it is often a song, a film line, a meme sound or a lip-sync, not the creator talking.
- With little speech and a thin caption, choose by what the words suggest: trend_lipsync for memes, challenges, reused audio and lyrics; skit for an acted moment; text_on_screen when the caption says the point is written on screen; aesthetic_montage for mood visuals.

Rules for delivery:
- talking_head needs the creator making their own point in sustained speech. Song lyrics, repeated sounds, chants, tongue-twisters, film dialogue and one-line jokes are not talking_head. Reels with "talking_head_allowed": false have too little speech for it.

reason: one short sentence naming the words in the input that decided the format. Say "low confidence" when the evidence is thin.
Return every reel id exactly once.

Formats:
{formats}"""

SPEECH_SYSTEM = """For each Instagram reel, decide whether the creator speaks (to camera or as a voiceover).
The audio is a licensed song, so the transcript may contain only song lyrics; lyrics do not count as the creator speaking.
Return every reel id exactly once."""


def _reel_line(r: dict) -> dict:
    if r.get("audio_type") == "licensed_music":
        kind = "sound effect" if (r.get("audio_subtype") or "").upper() == "SOUND_EFFECT" else "licensed song"
        audio = f"{kind}: {r.get('audio_title') or 'unknown'}"
    else:
        audio = "creator's own audio"
    status = r.get("transcript_status")
    if status == "ok":
        tr = (r.get("transcript") or "")[:3000]
    elif status == "skipped_song":
        tr = "not transcribed (set to a song, no speech expected)"
    elif status == "too_long":
        tr = "not transcribed (over 2 minutes): decide from the caption and length"
    elif status == "none":
        tr = "no speech found"
    else:
        tr = "transcript unavailable"
    return {
        "id": r["shortcode"],
        "length_s": round(float(r.get("duration") or 0)),
        "audio": audio,
        "caption": (r.get("caption") or "")[:1200],
        "transcript": tr,
        "spoken_words": spoken_words(r),
        "talking_head_allowed": not too_little_speech(r),
    }


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")[:40] or "other"


@dataclass
class Classifier:
    backend: str = "auto"            # auto | api | cli
    batch_size: int = 20
    cost_usd: float = 0.0
    log: callable = print
    stop: threading.Event = field(default_factory=threading.Event, repr=False)   # set = sort no more batches
    _client: object = field(default=None, repr=False)

    def __post_init__(self):
        if self.backend == "auto":
            self.backend = "api" if _api_available() else "cli"
        if self.backend == "api":
            import anthropic
            self._client = anthropic.Anthropic()

    @property
    def model(self) -> str:
        return API_MODEL if self.backend == "api" else CLI_MODEL

    # --- public -------------------------------------------------------------
    def classify(self, reels: list[dict], formats: list[tuple[str, str]],
                 on_new_format=None) -> dict[str, dict]:
        """Returns {shortcode: {format, reason, delivery, pattern}}.

        New formats are reported through on_new_format(name, desc)."""
        known = {n for n, _ in formats}
        fmts = list(formats)
        out: dict[str, tuple[str, str]] = {}
        for i in range(0, len(reels), self.batch_size):
            if self.stop.is_set():
                break
            batch = reels[i:i + self.batch_size]
            system = FORMAT_SYSTEM.format(formats="\n".join(f"- {n}: {d}" for n, d in fmts),
                                          delivery="; ".join(f"{k} ({v})" for k, v in DELIVERY.items()))
            user = json.dumps([_reel_line(r) for r in batch], ensure_ascii=False)
            res = self._ask(system, user, FORMAT_SCHEMA)
            ids = {r["shortcode"]: r for r in batch}
            for row in (res or {}).get("reels", []):
                if row.get("id") not in ids:
                    continue
                name, reason = slug(row.get("format") or ""), (row.get("reason") or "").strip()
                delivery = row.get("delivery") if row.get("delivery") in DELIVERY else "mixed"
                if delivery == "talking_head" and too_little_speech(ids[row["id"]]):
                    delivery = "lipsync_dance"
                    reason = f"{reason} (Too little speech for talking_head delivery, moved to lipsync_dance by rule.)"
                if name not in known:
                    desc = (row.get("new_format_description") or "").strip() or "Added by the classifier."
                    known.add(name)
                    fmts.append((name, desc))
                    if on_new_format:
                        on_new_format(name, desc)
                out[row["id"]] = {"format": name, "reason": reason, "delivery": delivery,
                                  "pattern": (row.get("pattern") or "").strip()[:120]}
            self.log(f"    formats: {min(i + self.batch_size, len(reels))}/{len(reels)} reels sorted")
        return out

    def creator_speaks(self, reels: list[dict]) -> dict[str, bool]:
        user = json.dumps([{"id": r["shortcode"], "song": r.get("audio_title"),
                            "transcript": (r.get("transcript") or "")[:1500]} for r in reels], ensure_ascii=False)
        res = self._ask(SPEECH_SYSTEM, user, SPEECH_SCHEMA)
        return {row["id"]: bool(row["creator_speaks"]) for row in (res or {}).get("reels", [])}

    def comment_kinds(self, reels: list[dict], batch_comments: int = 150) -> dict[str, dict[int, str]]:
        """reels: [{shortcode, pattern, caption, comments: [{i, text}]}] -> {shortcode: {i: kind}}."""
        out: dict[str, dict[int, str]] = {}
        batch, size = [], 0
        def flush():
            if not batch:
                return
            user = json.dumps([{"id": r["shortcode"], "reel": r.get("pattern") or "",
                                "caption": (r.get("caption") or "")[:300],
                                "comments": [{"i": c["i"], "text": c["text"][:300]} for c in r["comments"]]}
                               for r in batch], ensure_ascii=False)
            system = COMMENT_SYSTEM.format(kinds="\n".join(f"- {k}: {v}" for k, v in COMMENT_KINDS.items()))
            res = self._ask(system, user, COMMENT_SCHEMA)
            want = {r["shortcode"]: {c["i"] for c in r["comments"]} for r in batch}
            for row in (res or {}).get("reels", []):
                ok = want.get(row.get("id"))
                if ok is None:
                    continue
                out[row["id"]] = {c["i"]: c["kind"] for c in row.get("comments", [])
                                  if c.get("i") in ok and c.get("kind") in COMMENT_KINDS}
            batch.clear()
        for r in reels:
            if size and size + len(r["comments"]) > batch_comments:
                flush()
                size = 0
            batch.append(r)
            size += len(r["comments"])
        flush()
        return out

    def check_covers(self, images: list[bytes]) -> list[dict] | None:
        """[{woman, talking, what}] for each cover image, or None if the AI call failed."""
        blocks = []
        for i, img in enumerate(images):
            mt = "image/png" if img[:4] == b"\x89PNG" else "image/webp" if img[:4] == b"RIFF" else "image/jpeg"
            blocks += [{"type": "text", "text": f"Cover {i}:"},
                       {"type": "image", "source": {"type": "base64", "media_type": mt,
                                                    "data": base64.b64encode(img).decode()}}]
        blocks.append({"type": "text", "text": f"Answer for all {len(images)} covers."})
        res = self._ask(COVER_SYSTEM, blocks, COVER_SCHEMA)
        if not res:
            return None
        rows = {r.get("i"): r for r in res.get("covers", [])}
        return [rows[i] for i in range(len(images)) if i in rows] or None

    # --- backends -----------------------------------------------------------
    def _ask(self, system: str, user, schema: dict) -> dict | None:
        """user is text, or a list of content blocks (text and images)."""
        return self._ask_api(system, user, schema) if self.backend == "api" else self._ask_cli(system, user, schema)

    def _ask_api(self, system, user, schema):
        import anthropic
        try:
            resp = self._client.messages.create(
                model=API_MODEL,
                max_tokens=8000,
                system=system,
                messages=[{"role": "user", "content": user}],
                output_config={"effort": "low", "format": {"type": "json_schema", "schema": schema}},
            )
        except anthropic.APIStatusError as e:
            self.log(f"    classifier API error {e.status_code}: {e.message}")
            return None
        except anthropic.APIConnectionError:
            self.log("    classifier network error")
            return None
        u = resp.usage
        with _COST_LOCK:
            self.cost_usd += (u.input_tokens * PRICE_IN + u.output_tokens * PRICE_OUT) / 1e6
        if resp.stop_reason != "end_turn":
            self.log(f"    classifier stopped early: {resp.stop_reason}")
            return None
        text = next((b.text for b in resp.content if b.type == "text"), "")
        try:
            return json.loads(text) if text else None
        except json.JSONDecodeError:
            self.log("    classifier returned invalid JSON")
            return None

    def _ask_cli(self, system, user, schema):
        blocks = not isinstance(user, str)      # images go in as stream-json content blocks
        fmt = ["--input-format", "stream-json", "--output-format", "stream-json", "--verbose"] if blocks \
            else ["--output-format", "json"]
        cmd = ["claude", "-p", "--model", CLI_MODEL, *fmt, "--no-session-persistence",
               "--disable-slash-commands", "--tools", "", "--strict-mcp-config", "--setting-sources", "",
               "--system-prompt", system, "--json-schema", json.dumps(schema)]
        stdin = json.dumps({"type": "user", "message": {"role": "user", "content": user}}) + "\n" if blocks else user
        try:
            proc = subprocess.run(cmd, input=stdin, capture_output=True, text=True, timeout=300,
                                  cwd=tempfile.gettempdir())
            if blocks:
                lines = [json.loads(x) for x in proc.stdout.splitlines() if x.strip().startswith("{")]
                env = next((e for e in reversed(lines) if e.get("type") == "result"), None)
                if env is None:
                    raise json.JSONDecodeError("no result line", proc.stdout[:100], 0)
            else:
                env = json.loads(proc.stdout)
        except (subprocess.TimeoutExpired, json.JSONDecodeError) as e:
            self.log(f"    classifier (claude -p) failed: {type(e).__name__}")
            return None
        with _COST_LOCK:
            self.cost_usd += float(env.get("total_cost_usd") or 0)
        if env.get("is_error"):
            self.log(f"    classifier (claude -p) error: {str(env.get('result'))[:200]}")
            return None
        return env.get("structured_output")


def _api_available() -> bool:
    try:
        import anthropic  # noqa: F401
    except ImportError:
        return False
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
        return True
    return os.path.isdir(os.path.expanduser("~/.config/anthropic"))
