"""treg endpoints used by the pipeline, each normalised to plain dicts.

Providers are called directly (not through treg's routed tools) so each step always
gets the same response shape and every creator's reels come from one view counter.
"""
from __future__ import annotations

from datetime import datetime

from .rules import is_song_only
from .treg import Treg

SEARCH = "anyapi.instagram.search.reels"                # ~12-22 reels a page, $0.0015-0.0019
HASHTAG = "scrapecreators.x.v1-instagram-search-hashtag"  # 10 posts a page, max 11 pages, $0.00188
PROFILE = "treg.instagram.user.profile"                 # routed, normalised output, $0.00084-0.001
USER_REELS = "tikhub.x.instagram-v1-fetch-user-reels"   # 12 reels a page, $0.001
TRANSCRIPT = "anyapi.instagram.media_transcript"        # flat $0.0012-0.002
TRANSCRIPT_MAX_COST = "0.003"
COMMENTS = "anyapi.instagram.post.comments"             # ~15-25 comments a page, $0.0007-0.0015
COMMENTS_MAX_COST = "0.003"
HASHTAG_MAX_PAGE = 11

SEARCH_FIELDS = "shortcode,username,userId,comments,views,likes,createdUtc,durationSeconds"


def _iso_ts(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return int(v)
    try:
        return int(datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def search_reels(treg: Treg, query: str, cursor: str | None):
    """Keyword reel search. Returns (rows, next_cursor)."""
    body = {"query": query}
    if cursor:
        body["cursor"] = cursor
    res = treg.call(SEARCH, data=body, query={"fields": SEARCH_FIELDS})
    data = ((res.get("output") or {}).get("data")) or {}
    rows = [{
        "shortcode": r.get("shortcode"),
        "username": r.get("username"),
        "user_id": str(r["userId"]) if r.get("userId") else None,
        "comments": r.get("comments"),
        "views": r.get("views"),
        "taken_at": _iso_ts(r.get("createdUtc")),
    } for r in data.get("reels") or [] if r.get("shortcode") and r.get("username")]
    nxt = data.get("nextCursor")
    return rows, (nxt if nxt and rows else None)


def hashtag_reels(treg: Treg, hashtag: str, cursor: str | None):
    """Hashtag search, reels only. Returns (rows, next_cursor)."""
    q = {"hashtag": hashtag.lstrip("#"), "media_type": "reels"}
    if cursor:
        q["cursor"] = cursor
    res = treg.call(HASHTAG, query=q)
    rows = []
    for p in res.get("posts") or []:
        owner = p.get("owner") or {}
        if not p.get("shortcode") or not owner.get("username"):
            continue
        rows.append({
            "shortcode": p["shortcode"],
            "username": owner["username"],
            "user_id": str(owner["id"]) if owner.get("id") else None,
            "comments": p.get("comment_count"),
            "views": p.get("video_view_count"),
            "taken_at": _iso_ts(p.get("taken_at")),
        })
    nxt = res.get("cursor")
    try:
        nxt = str(nxt) if nxt is not None and int(nxt) <= HASHTAG_MAX_PAGE and rows else None
    except (TypeError, ValueError):
        nxt = None
    return rows, nxt


def profile(treg: Treg, username: str) -> dict | None:
    res = treg.call(PROFILE, data={"username": username})
    out = res.get("output") or {}
    if not out.get("user_id"):
        return None
    return {
        "user_id": str(out["user_id"]),
        "username": out.get("username") or username,
        "full_name": out.get("full_name"),
        "followers": out.get("followers"),
        "following": out.get("following"),
        "posts_count": out.get("posts_count"),
        "is_private": out.get("is_private"),
        "is_verified": out.get("is_verified"),
        "biography": out.get("biography"),
    }


def _norm_media(m: dict, user_id: str) -> dict:
    cm = m.get("clips_metadata") or {}
    mi = cm.get("music_info") or {}
    asset = mi.get("music_asset_info") or {}
    cons = mi.get("music_consumption_info") or {}
    orig = cm.get("original_sound_info") or {}
    r = {
        "shortcode": m.get("code"),
        "user_id": user_id,
        "taken_at": m.get("taken_at"),
        "views": m.get("play_count") or m.get("ig_play_count") or m.get("view_count"),
        "likes": m.get("like_count"),
        "comments": m.get("comment_count") or 0,
        "duration": m.get("video_duration"),
        "caption": (m.get("caption") or {}).get("text") or "",
        "audio_type": cm.get("audio_type"),
        "audio_title": asset.get("title") or orig.get("original_audio_title"),
        "audio_subtype": asset.get("licensed_music_subtype"),
        "audio_overlap_ms": cons.get("overlap_duration_in_ms"),
        # Cover image, used only to check who is on camera. Instagram's links expire, so it isn't stored.
        "cover_url": (((m.get("image_versions2") or {}).get("candidates") or [{}])[0]).get("url"),
    }
    r["song_only"] = int(is_song_only(r))
    return r


def user_reels_in_window(treg: Treg, user_id: str, start: int, end: int, max_pages: int = 10,
                         limit: int | None = None) -> list[dict]:
    """Reels posted between start and end (unix seconds), newest first, at most `limit` of them.

    Pages back only as far as needed: until the window ends or `limit` reels are found.
    Pinned reels sit at the top of page one and can be old, so paging stops on the
    oldest reel of a page (the last one), not on the first old reel seen.
    """
    out, max_id = [], None
    for _ in range(max_pages):
        q = {"user_id": user_id, "count": 12}
        if max_id:
            q["max_id"] = max_id
        res = treg.call(USER_REELS, query=q)
        data = res.get("data") or {}
        items = [it.get("media") or {} for it in data.get("items") or []]
        for m in items:
            ts = m.get("taken_at")
            if m.get("code") and ts and start <= ts <= end:
                out.append(_norm_media(m, user_id))
        paging = data.get("paging_info") or {}
        oldest = items[-1].get("taken_at") if items else None
        if not items or not paging.get("more_available") or (oldest and oldest < start):
            break
        if limit and len(out) >= limit:
            break
        max_id = paging.get("max_id")
        if not max_id:
            break
    out.sort(key=lambda r: r["taken_at"], reverse=True)
    return out[:limit] if limit else out


def download(url: str, timeout: int = 20) -> bytes | None:
    """A reel's cover image from Instagram's CDN (not through treg, and free). None if it can't be fetched."""
    import urllib.request
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read(5_000_000)
        return data if data[:3] == b"\xff\xd8\xff" or data[:4] == b"\x89PNG" or data[:4] == b"RIFF" else None
    except Exception:
        return None


def transcript(treg: Treg, shortcode: str) -> tuple[str | None, str]:
    """Returns (text, status) where status is ok | none."""
    res = treg.call(TRANSCRIPT, data={"url": f"https://www.instagram.com/reel/{shortcode}/"},
                    headers={"X-Treg-Route-Max-Cost": TRANSCRIPT_MAX_COST,
                             # Same key for the same reel: a repeat within 24h replays the stored answer for free.
                             "Idempotency-Key": f"igr-transcript-{shortcode}"})
    out = res.get("output") or {}
    items = ((out.get("data") or {}).get("transcripts")) or []
    text = " ".join((t.get("text") or "").strip() for t in items).strip()
    return (text, "ok") if (out.get("found") and text) else (None, "none")


def comments(treg: Treg, shortcode: str, want: int) -> tuple[list[dict], str]:
    """About `want` of a reel's top comments as [{author, text, likes}], and ok | none."""
    out, cursor = [], None
    for _ in range(max(1, want // 10)):         # pages hold 15-25, so this is a generous cap
        body = {"url": f"https://www.instagram.com/reel/{shortcode}/"}
        if cursor:
            body["cursor"] = cursor
        res = treg.call(COMMENTS, data=body, query={"fields": "author,text,likes"},
                        headers={"X-Treg-Route-Max-Cost": COMMENTS_MAX_COST})
        o = res.get("output") or {}
        d = o.get("data") or {}
        for c in d.get("comments") or []:
            if (c.get("text") or "").strip():
                out.append({"author": c.get("author"), "text": c["text"].strip(), "likes": c.get("likes")})
        cursor = d.get("nextCursor")
        if len(out) >= want or not cursor:
            break
    return (out[:want], "ok") if out else ([], "none")
