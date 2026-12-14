"""AI steps: sort reels into formats, and check whether song-only reels really have no speech.

Two backends:
  api - the official Anthropic SDK (used when ANTHROPIC_API_KEY or an `ant auth login` profile exists)
  cli - headless Claude Code (`claude -p`), which uses the existing Claude Code login
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, field

from .rules import spoken_words, too_little_speech

API_MODEL = "claude-haiku-5-5"
CLI_MODEL = "haiku"
# Claude Haiku 5.5 list prices per million tokens (prompts up to 100K tokens).
PRICE_IN, PRICE_OUT = 0.10, 0.50

FORMAT_SCHEMA = {
    "type": "object",
    "properties": {"reels": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "format": {"type": "string"},
            "new_format_description": {"type": "string"},
            "reason": {"type": "string"},
        },
        "required": ["id", "reason", "format", "new_format_description"],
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

FORMAT_SYSTEM = """You sort Instagram reels into content formats for a research tool.

For each reel you get its length, its audio, its caption and, when available, a transcript of the speech.
Pick the one format that best describes how the reel is made and delivered (not its topic).

Rules:
- Use a format from the list whenever one reasonably fits. Return its exact name.
- Only if none fits, invent a new format: a short snake_case name and a one-sentence description in new_format_description. Make it general enough to reuse for other creators. For existing formats, new_format_description is "".
- When the audio is a licensed song, words in the transcript may be song lyrics rather than the creator speaking. Use the song title to tell them apart.
- "not transcribed" means the reel is set to a song with no expected speech: decide from the caption, length and song.
- You cannot see the video. "creator's own audio" only means the sound was uploaded with the reel: it is often a song, a film line, a meme sound or a lip-sync, not the creator talking.
- talking_head needs the creator making their own point in sustained speech. Song lyrics, repeated sounds, chants, tongue-twisters, film dialogue and one-line jokes are not talking_head, however short the reel. Reels with "talking_head_allowed": false have too little speech for it.
- For a very short clip with little speech, choose by what the caption and words suggest: trend_lipsync for memes, challenges, reused audio and lyrics; skit for an acted moment; text_on_screen when the caption or on-screen text clearly carries the point; aesthetic_montage for mood visuals.
- reason: one short sentence naming what in the input decided the format. Say "low confidence" when the evidence is thin.
- Return every reel id exactly once.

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
        tr = (r.get("transcript") or "")[:1500]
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
        "caption": (r.get("caption") or "")[:500],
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
    _client: object = field(default=None, repr=False)

    def __post_init__(self):
        if self.backend == "auto":
            self.backend = "api" if _api_available() else "cli"
        if self.backend == "api":
            import anthropic
            self._client = anthropic.Anthropic()

    # --- public -------------------------------------------------------------
    def classify(self, reels: list[dict], formats: list[tuple[str, str]],
                 on_new_format=None) -> dict[str, tuple[str, str]]:
        """Returns {shortcode: (format, reason)}. New formats are reported through on_new_format(name, desc)."""
        known = {n for n, _ in formats}
        fmts = list(formats)
        out: dict[str, tuple[str, str]] = {}
        for i in range(0, len(reels), self.batch_size):
            batch = reels[i:i + self.batch_size]
            system = FORMAT_SYSTEM.format(formats="\n".join(f"- {n}: {d}" for n, d in fmts))
            user = json.dumps([_reel_line(r) for r in batch], ensure_ascii=False)
            res = self._ask(system, user, FORMAT_SCHEMA)
            ids = {r["shortcode"]: r for r in batch}
            for row in (res or {}).get("reels", []):
                if row.get("id") not in ids:
                    continue
                name, reason = slug(row.get("format") or ""), (row.get("reason") or "").strip()
                if name == "talking_head" and too_little_speech(ids[row["id"]]):
                    name = "trend_lipsync"
                    reason = f"Too little speech for talking_head, moved by rule. AI said: {reason}"
                if name not in known:
                    desc = (row.get("new_format_description") or "").strip() or "Added by the classifier."
                    known.add(name)
                    fmts.append((name, desc))
                    if on_new_format:
                        on_new_format(name, desc)
                out[row["id"]] = (name, reason)
            self.log(f"    formats: {min(i + self.batch_size, len(reels))}/{len(reels)} reels sorted")
        return out

    def creator_speaks(self, reels: list[dict]) -> dict[str, bool]:
        user = json.dumps([{"id": r["shortcode"], "song": r.get("audio_title"),
                            "transcript": (r.get("transcript") or "")[:1500]} for r in reels], ensure_ascii=False)
        res = self._ask(SPEECH_SYSTEM, user, SPEECH_SCHEMA)
        return {row["id"]: bool(row["creator_speaks"]) for row in (res or {}).get("reels", [])}

    # --- backends -----------------------------------------------------------
    def _ask(self, system: str, user: str, schema: dict) -> dict | None:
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
        cmd = ["claude", "-p", "--model", CLI_MODEL, "--output-format", "json", "--no-session-persistence",
               "--disable-slash-commands", "--tools", "", "--strict-mcp-config", "--setting-sources", "",
               "--system-prompt", system, "--json-schema", json.dumps(schema)]
        try:
            proc = subprocess.run(cmd, input=user, capture_output=True, text=True, timeout=300,
                                  cwd=tempfile.gettempdir())
            env = json.loads(proc.stdout)
        except (subprocess.TimeoutExpired, json.JSONDecodeError) as e:
            self.log(f"    classifier (claude -p) failed: {type(e).__name__}")
            return None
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
