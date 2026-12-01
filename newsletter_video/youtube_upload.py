"""Uploads each day's videos to YouTube as Shorts (YouTube Data API v3).

One-time setup (see README "Uploading to YouTube"):
    1. Put your OAuth client file at secrets/youtube_client_secret.json
    2. ./venv/bin/python -m newsletter_video.youtube_upload --auth
       (opens a browser to sign in to the channel; saves secrets/youtube_token.json)

After that, run_pipeline uploads automatically when YOUTUBE_UPLOAD=1 is in .env.
Manual use:
    ./venv/bin/python -m newsletter_video.youtube_upload 2026-10-08            # upload a day
    ./venv/bin/python -m newsletter_video.youtube_upload 2026-10-08 --dry-run  # show what would upload
    ./venv/bin/python -m newsletter_video.youtube_upload 2026-10-08 --publish  # make a day's uploads public
    ./venv/bin/python -m newsletter_video.youtube_upload --thumbnails 2026-10-08  # set thumbnails of a day's uploads
    ./venv/bin/python -m newsletter_video.youtube_upload --thumbnails 2026-10-08 --final  # re-set them after processing

Each video's title/description/tags come from the `<video>.json` sidecar the
pipeline writes next to it. Uploaded video IDs are recorded in
`uploads.json` in the day's folder, so re-running never posts twice.
"""
from __future__ import annotations

import html
import json
import logging
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .runstate import now_iso, read_json, record_video, write_json_atomic
from .script_writer import Script

PROJECT_ROOT = Path(__file__).resolve().parent.parent
OUTPUT_DIR = PROJECT_ROOT / "output"
SECRETS_DIR = PROJECT_ROOT / "secrets"
CLIENT_SECRET = SECRETS_DIR / "youtube_client_secret.json"
TOKEN = SECRETS_DIR / "youtube_token.json"
SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",  # show which channel is linked
    "https://www.googleapis.com/auth/youtube",  # change visibility of uploaded videos (--publish)
]

CATEGORY_SCIENCE_TECH = "28"
MAX_TITLE = 100
DEFAULT_TAGS = ["tech news", "ai", "technology", "tldr", "shorts"]
# Uploads go up in resumable chunks (so a dropped connection costs one chunk,
# not the whole 30 MB file) with the client library's own exponential-backoff
# retries on 5xx/429/socket errors, and an HTTP timeout of their own —
# independent of any process-wide socket default.
UPLOAD_CHUNK_BYTES = 8 * 1024 * 1024
UPLOAD_RETRIES = 5
UPLOAD_HTTP_TIMEOUT_SECONDS = 120

log = logging.getLogger("newsletter_video")


class YouTubeAuthError(RuntimeError):
    """The saved sign-in is missing, expired or revoked: nothing can be
    uploaded until the owner reruns `--auth`. Raised (not just logged) so the
    daily run can notify instead of silently skipping every upload."""


# --- metadata ------------------------------------------------------------

def _clean_url(url: str) -> str:
    """Drops tracking parameters (utm_*, share tokens) and HTML entities."""
    parts = urlsplit(html.unescape(url))
    query = [(k, v) for k, v in parse_qsl(parts.query)
             if not k.startswith("utm_") and k not in {"st", "reflink"}]
    return urlunsplit(parts._replace(query=urlencode(query)))


def _format_record(video: Path) -> dict:
    """The format fields of this video (style, preset, colours, avatar, batch, slot, date) for the upload
    record, read from its sidecar, so uploads.json alone says which format each posted video was."""
    try:
        meta = json.loads(video.with_suffix(".json").read_text())
    except (OSError, ValueError):
        return {}
    info = meta.get("lineup") if isinstance(meta, dict) else None
    if isinstance(info, dict):
        return {"format": info.get("format"), "style": info.get("style"), "preset": info.get("preset"), "bg": info.get("bg"),
                "accent": info.get("accent"), "character": info.get("character"), "batch": info.get("batch"),
                "batch_name": info.get("batch_name"), "slot": info.get("slot"), "date": info.get("date")}
    look = meta.get("look") if isinstance(meta, dict) else None
    if isinstance(look, dict):
        return {"style": look.get("style"), "preset": look.get("preset"), "bg": look.get("bg"), "accent": look.get("accent"),
                "character": look.get("character")}
    return {}


def write_metadata(script: Script, video_path: Path, privacy: str | None = None) -> Path:
    """Writes the post's title/description/tags next to the video, so the
    upload (or a manual post to TikTok) can reuse them later. `privacy`
    pins this one video's visibility regardless of YOUTUBE_PRIVACY (used to
    keep rule-based fallback scripts private)."""
    title = script.title.strip()
    if len(title) + len(" #shorts") <= MAX_TITLE:
        title += " #shorts"
    sources = "\n".join(f"• {s.title} — {_clean_url(s.url)}" for s in script.stories if s.url)
    hashtags = list(dict.fromkeys((script.hashtags or ["technews", "ai"]) + ["shorts"]))
    caption = script.post_caption or f"{script.hook} {script.outro}"
    description = "\n\n".join(part for part in [
        caption,
        f"Sources (via the TLDR newsletter):\n{sources}" if sources else "",
        "Daily tech news in under a minute.",
        " ".join(f"#{h}" for h in hashtags),
    ] if part)
    badge_tags = [w.lower() for w in script.badge.split() if len(w) > 1]
    metadata = {
        "title": title[:MAX_TITLE],
        "caption": caption,  # short post text, e.g. for TikTok
        "description": description[:4900],
        "tags": list(dict.fromkeys(badge_tags + script.hashtags + DEFAULT_TAGS)),
        "stories": [s.title for s in script.stories],  # lets later runs skip covered stories
        "writer": getattr(script, "writer", ""),
        "script": {  # lets the video be re-rendered exactly
            "title": script.title, "badge": script.badge, "hook": script.hook,
            "beats": [vars(b) for b in script.beats], "outro": script.outro,
        },
    }
    if privacy:
        metadata["privacy"] = privacy
    if getattr(script, "plan", None) is not None:  # explainer style: the scene plan is what was rendered
        from .explainer_writer import plan_dict

        metadata["scene_plan"] = plan_dict(script.plan)
    elif getattr(script, "beat_plan", None):  # deep dive: the plan that was rendered
        metadata["scene_plan"] = script.beat_plan
    elif getattr(script, "avx_scenes", None):  # avatar explainer: the scene list that was rendered
        from .avx_writer import plan_dict as avx_plan_dict

        metadata["scene_plan"] = avx_plan_dict(script.avx_scenes)
    # The look this video was rendered with (resolved: defaults plus any
    # per-video overrides), so a preview or re-render can replay it exactly.
    from .look import LookError, is_empty, look_from_env, resolve_look

    try:
        overrides = getattr(script, "look", None)
        resolved = look_from_env() if is_empty(overrides) else resolve_look(overrides)
        metadata["look"] = {"version": 1, **resolved}
    except (LookError, ValueError):
        pass  # an unreadable environment never blocks writing the sidecar
    if getattr(script, "lineup", None):  # experiment tracking: which format this video was (lineup.py)
        metadata["lineup"] = dict(script.lineup)
    if getattr(script, "fact_check", None):  # why this video was accepted (factcheck.record): verdicts, evidence
        metadata["fact_check"] = script.fact_check
    from .thumbnails import thumb_path

    thumb = thumb_path(video_path)
    if thumb.exists():  # the title page as the YouTube thumbnail (set after the upload)
        metadata["thumbnail"] = thumb.name
    path = video_path.with_suffix(".json")
    write_json_atomic(path, metadata)
    return path


# --- auth --------------------------------------------------------------------

def _credentials(interactive: bool):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    creds = None
    if TOKEN.exists():
        # Use the scopes actually granted (the person may untick the optional
        # read-only one on Google's consent screen); refreshing must not ask for more.
        creds = Credentials.from_authorized_user_file(str(TOKEN))
    # --auth re-asks if the saved sign-in predates a newly added permission.
    missing = interactive and creds is not None and not set(SCOPES) <= set(creds.scopes or [])
    if creds and creds.valid and not missing:
        return creds
    if creds and creds.expired and creds.refresh_token and not missing:
        try:
            creds.refresh(Request())
            try:
                TOKEN.write_text(creds.to_json())
            except OSError as exc:  # a read-only secret mount in the cloud: the token is still good in memory
                log.warning("Could not save the refreshed YouTube token (%s)", exc)
            return creds
        except Exception as exc:  # revoked, or expired after 7 days in "Testing" mode
            log.warning("YouTube token refresh failed (%s)", exc)
    if not interactive:
        return None
    if not CLIENT_SECRET.exists():
        raise FileNotFoundError(f"Put your OAuth client file at {CLIENT_SECRET}")
    from google_auth_oauthlib.flow import InstalledAppFlow

    os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")  # accept a partial grant
    flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRET), SCOPES)
    creds = flow.run_local_server(port=0, prompt="consent")
    SECRETS_DIR.mkdir(exist_ok=True)
    TOKEN.write_text(creds.to_json())
    TOKEN.chmod(0o600)
    return creds


# --- upload ------------------------------------------------------------------

ASAP = "asap"
ASAP_DELAY_MINUTES = 5  # publishAt must be in the future; a few minutes after the upload starts is as soon as it gets


def _resolve_publish_time(at: str | None) -> str | None:
    """"asap" becomes now + a few minutes, computed when this video is sent (a long upload day must not leave
    later videos with a time that has already passed). Anything else is returned as it is."""
    if at == ASAP:
        return (datetime.now().astimezone() + timedelta(minutes=ASAP_DELAY_MINUTES)).isoformat()
    return at


def _publish_times(day: date, count: int) -> list[str | None]:
    """YOUTUBE_SCHEDULE="12:00,16:00,20:00" spreads the day's videos across
    those local times (needs privacy "private"; YouTube flips them public).
    YOUTUBE_SCHEDULE=asap publishes each video a few minutes after it is uploaded."""
    slots = [t.strip() for t in os.environ.get("YOUTUBE_SCHEDULE", "").split(",") if t.strip()]
    if [s.lower() for s in slots] in (["asap"], ["now"]):
        return [ASAP] * count  # resolved to "a few minutes from now" at the moment each video is sent
    times: list[str | None] = []
    for i in range(count):
        if i >= len(slots):
            times.append(None)
            continue
        hour, minute = (int(x) for x in slots[i].split(":"))
        local = datetime(day.year, day.month, day.day, hour, minute).astimezone()
        now = datetime.now().astimezone()
        if local < now + timedelta(minutes=5):
            # The slot has already passed (a slow run, or a leftover from an
            # earlier day): publish shortly, not 24 hours late. publishAt has
            # to be in the future, so use a few minutes from now.
            local = now + timedelta(minutes=5)
        times.append(local.isoformat())
    return times


def _youtube_client(creds):
    """A client whose HTTP timeout is its own, not whatever
    socket.setdefaulttimeout() happens to be in this process."""
    import httplib2
    from google_auth_httplib2 import AuthorizedHttp
    from googleapiclient.discovery import build

    base = httplib2.Http(timeout=UPLOAD_HTTP_TIMEOUT_SECONDS)
    # A resumable upload answers every chunk but the last with 308 "Resume Incomplete" and
    # no Location header. Newer httplib2 treats 308 as a redirect and raises
    # RedirectMissingLocation on it, which aborted every file bigger than one chunk and left
    # an empty video behind on the channel. Let the upload library see the 308 itself.
    base.redirect_codes = frozenset(base.redirect_codes) - {308}
    http = AuthorizedHttp(creds, http=base)
    return build("youtube", "v3", http=http, cache_discovery=False)


def _normalize_title(title: str) -> str:
    return " ".join(title.split()).casefold()


def _recent_upload_ids(youtube) -> dict[str, str] | None:
    """{normalized title: video id} for the channel's 50 most recent
    uploads (2 quota units), or None if the sign-in lacks the read scope.
    Used to settle an upload whose result was never recorded."""
    from googleapiclient.errors import HttpError

    try:
        channels = youtube.channels().list(part="contentDetails", mine=True).execute().get("items", [])
        if not channels:
            return {}
        playlist = channels[0]["contentDetails"]["relatedPlaylists"]["uploads"]
        items = youtube.playlistItems().list(part="snippet", playlistId=playlist, maxResults=50).execute()
    except HttpError as exc:
        log.warning("YouTube: cannot list recent uploads to verify an unrecorded upload (%s)", exc.reason)
        return None
    return {_normalize_title(item["snippet"]["title"]): item["snippet"]["resourceId"]["videoId"]
            for item in items.get("items", [])}


def pending_videos(folder: Path) -> list[Path]:
    """Videos in `folder` with no completed upload record: never attempted,
    or attempted without a recorded result (the process died between the
    insert and writing uploads.json) — those must be verified, not re-posted."""
    record = read_json(folder / "uploads.json", default={}) or {}
    return [v for v in sorted(folder.glob("*.mp4")) if not (record.get(v.name) or {}).get("id")]


def upload_day(day: date, dry_run: bool = False) -> list[str]:
    """Uploads every rendered video for `day` not already uploaded. Returns
    the new YouTube video IDs. YouTube-side problems (quota, a network drop
    mid-file) are logged and recorded, not raised — the videos stay on disk
    and the next run (or a manual run) retries. Raises YouTubeAuthError when
    the sign-in itself is unusable, since nothing can upload until it is fixed."""
    folder = OUTPUT_DIR / day.isoformat()
    record_path = folder / "uploads.json"
    record = read_json(record_path, default={}) or {}
    pending = pending_videos(folder)
    if not pending:
        log.info("YouTube: nothing new to upload for %s", day)
        return []

    default_privacy = os.environ.get("YOUTUBE_PRIVACY", "private")
    publish_at = _publish_times(day, len(pending))
    if dry_run:
        for video, at in zip(pending, publish_at):
            meta = read_json(video.with_suffix(".json"))
            if not meta:
                print(f"\n{video.name}: no metadata (rendered before uploads existed) — would skip")
                continue
            privacy = meta.get("privacy") or default_privacy
            print(f"\n{video.name}  [{privacy}{', publish ' + at if at else ''}]\n"
                  f"TITLE: {meta['title']}\nTAGS: {meta['tags']}\n{meta['description']}")
        return []

    creds = _credentials(interactive=False)
    if creds is None:
        raise YouTubeAuthError("YouTube sign-in missing or expired — run `python -m newsletter_video.youtube_upload --auth`")

    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload

    youtube = _youtube_client(creds)
    recent: dict[str, str] | None | bool = False  # fetched lazily, once
    uploaded = []
    for video, at in zip(pending, publish_at):
        meta = read_json(video.with_suffix(".json"))
        if not meta:
            log.warning("YouTube: no metadata for %s, skipping", video.name)
            continue
        privacy = meta.get("privacy") or default_privacy
        at = _resolve_publish_time(at)
        if video.name in record:  # an earlier attempt's outcome is unknown: look before posting again
            if recent is False:
                recent = _recent_upload_ids(youtube)
            if recent is None:
                log.error("YouTube: %s may already be uploaded (no recorded result) and this sign-in can't "
                          "list the channel to check — rerun --auth with the read permission, or fix "
                          "uploads.json by hand", video.name)
                continue
            found = recent.get(_normalize_title(meta["title"]))
            if found:
                record[video.name] = {"id": found, "privacy": record[video.name].get("privacy", privacy),
                                      "publishAt": at, "verified": now_iso()}
                write_json_atomic(record_path, record)
                record_video(folder, video.stem, "uploaded", youtube_id=found)
                log.info("YouTube: %s was already uploaded as %s; recorded, not re-posted", video.name, found)
                continue
        status = {"privacyStatus": privacy, "selfDeclaredMadeForKids": False}
        if at and privacy == "private":
            status["publishAt"] = at
        body = {
            "snippet": {
                "title": meta["title"],
                "description": meta["description"],
                "tags": meta["tags"],
                "categoryId": CATEGORY_SCIENCE_TECH,
            },
            "status": status,
        }
        # Mark the attempt before it starts: if the process dies after YouTube
        # accepted the file but before the id is written, the next run sees
        # an unfinished attempt and verifies instead of posting a duplicate.
        record[video.name] = {"id": None, "privacy": privacy, "publishAt": at, "started": now_iso()}
        write_json_atomic(record_path, record)
        try:
            request = youtube.videos().insert(
                part="snippet,status",
                body=body,
                media_body=MediaFileUpload(str(video), mimetype="video/mp4",
                                           chunksize=UPLOAD_CHUNK_BYTES, resumable=True),
            )
            response = None
            while response is None:
                _, response = request.next_chunk(num_retries=UPLOAD_RETRIES)
        except HttpError as exc:  # YouTube answered with an error: definitely not uploaded
            log.error("YouTube upload of %s failed: %s", video.name, exc)
            record.pop(video.name, None)
            write_json_atomic(record_path, record)
            record_video(folder, video.stem, "upload_failed", error=f"HTTP {exc.resp.status}: {exc.reason}"[:300])
            if exc.resp.status == 401:
                raise YouTubeAuthError("YouTube rejected the sign-in (401) — rerun --auth") from exc
            # Daily API quota, or the channel's own rolling upload limit: further
            # uploads would fail too; leftovers are retried by the next run.
            if exc.resp.status in (403, 429) or "uploadLimitExceeded" in str(exc.content):
                break
            continue
        except Exception as exc:  # network timeout mid-upload: retry on the next run
            log.error("YouTube upload of %s failed: %s", video.name, exc)
            record_video(folder, video.stem, "upload_failed", error=f"{type(exc).__name__}: {exc}"[:300])
            continue
        video_id = response["id"]
        record[video.name] = {"id": video_id, "privacy": privacy, "publishAt": at, "uploaded_at": now_iso(),
                              **_format_record(video)}
        write_json_atomic(record_path, record)
        record_video(folder, video.stem, "uploaded", youtube_id=video_id, privacy=privacy)
        uploaded.append(video_id)
        log.info("YouTube: uploaded %s → https://youtube.com/shorts/%s (%s)", video.name, video_id, privacy)
        # The title page as the thumbnail. The video is already up: whatever happens here never undoes or
        # fails it (an unverified channel, quota, a 403 are logged and recorded, and the next video goes on).
        outcome = set_thumbnail(youtube, video_id, video)
        if outcome is not None:
            record[video.name]["thumbnail"] = outcome
            write_json_atomic(record_path, record)
            record_video(folder, video.stem, "uploaded", thumbnail=outcome)
    return uploaded


def _thumbnail_media(video: Path):
    """What to upload as the thumbnail: the video's full vertical title page (YouTube shows a Short's thumbnail
    9:16 and pads it onto a blurred background in 16:9 places; a 16:9 picture would be centre-cropped into a
    narrow strip), as a JPEG under YouTube's 2 MB limit. Falls back to the 16:9 <video>.thumb.jpg when there is
    no title frame. None when the video has no thumbnail at all."""
    import io

    from googleapiclient.http import MediaFileUpload, MediaIoBaseUpload

    from .thumbnails import thumb_path, title_png_path

    png = title_png_path(video)
    if png.exists():
        from PIL import Image

        buf = io.BytesIO()
        Image.open(png).convert("RGB").save(buf, "JPEG", quality=92)
        if buf.tell() > 1_900_000:  # keep well under the 2 MB limit
            buf = io.BytesIO()
            Image.open(png).convert("RGB").save(buf, "JPEG", quality=80)
        buf.seek(0)
        return MediaIoBaseUpload(buf, mimetype="image/jpeg")
    thumb = thumb_path(video)
    return MediaFileUpload(str(thumb), mimetype="image/jpeg") if thumb.exists() else None


def set_thumbnail(youtube, video_id: str, video: Path) -> str | None:
    """thumbnails.set for an uploaded video from its title page: "ok", "failed:<reason>", or None when the video
    has no thumbnail (rendered before thumbnails existed). Never raises."""
    try:
        media = _thumbnail_media(video)
    except Exception as exc:  # noqa: BLE001 - a broken image must not break the upload
        log.warning("YouTube: thumbnail for %s could not be prepared (%s: %s)", video.name, type(exc).__name__, exc)
        return f"failed:{type(exc).__name__}: {exc}"[:300]
    if media is None:
        return None
    try:
        from googleapiclient.errors import HttpError

        youtube.thumbnails().set(videoId=video_id, media_body=media).execute()
    except HttpError as exc:
        reason = f"HTTP {exc.resp.status} {getattr(exc, 'reason', '')}".strip()
        if exc.resp.status == 403:
            reason += " (custom thumbnails need a verified channel, or the quota is used up)"
        log.warning("YouTube: thumbnail for %s not set: %s; the video itself is uploaded", video.name, reason)
        return f"failed:{reason}"[:300]
    except Exception as exc:  # noqa: BLE001 - network or anything else: the upload stands
        log.warning("YouTube: thumbnail for %s not set (%s: %s); the video itself is uploaded", video.name,
                    type(exc).__name__, exc)
        return f"failed:{type(exc).__name__}: {exc}"[:300]
    log.info("YouTube: thumbnail set for %s", video.name)
    return "ok"


def _stops_thumbnails(outcome: str | None) -> bool:
    """A 403/429 from thumbnails.set (quota used up, or an unverified channel) fails every later call too."""
    return bool(outcome) and outcome.startswith(("failed:HTTP 403", "failed:HTTP 429"))


def set_day_thumbnails(day: date, youtube=None, final: bool = False) -> dict[str, str]:
    """Sets the thumbnail of every video of `day` that uploads.json records as uploaded. Returns {video file
    name: outcome}. Stops at the first 403/429 (the rest would fail too; they stay to do for the next try).

    final=False (the `--thumbnails` backfill): videos whose `thumbnail` is not already "ok".
    final=True (finish_day_thumbnails at the end of the run, else the next day's refresh_thumbnails): videos
    whose `thumbnail_final` is not "ok", whatever
    `thumbnail` says. YouTube ignores a thumbnail set seconds after the upload, while the Short is still
    processing (thumbnails.set says ok, the Shorts tab keeps an auto-picked frame); setting it again once
    processing is done sticks. Only the vertical title page is used here: without it the result is
    "skipped:no title page" (the 16:9 fallback would be worse than what YouTube shows)."""
    from .thumbnails import title_png_path

    field = "thumbnail_final" if final else "thumbnail"
    folder = OUTPUT_DIR / day.isoformat()
    record_path = folder / "uploads.json"
    record = read_json(record_path, default={}) or {}
    todo = [(name, info) for name, info in record.items()
            if isinstance(info, dict) and info.get("id") and info.get(field) != "ok"]
    if not todo:
        log.info("YouTube: no uploaded videos of %s need a %sthumbnail", day, "final " if final else "")
        return {}
    results = {}
    for name, info in todo:
        video = folder / name
        if final and not title_png_path(video).exists():
            outcome = "skipped:no title page"
            log.info("YouTube: %s has no title page left; final thumbnail skipped", name)
        else:
            if youtube is None:  # signed in only when there is something to send
                creds = _credentials(interactive=False)
                if creds is None:
                    raise YouTubeAuthError("YouTube sign-in missing or expired — run "
                                           "`python -m newsletter_video.youtube_upload --auth`")
                youtube = _youtube_client(creds)
            outcome = set_thumbnail(youtube, info["id"], video)
        if outcome is None:
            log.info("YouTube: %s has no thumbnail file; skipped", name)
            continue
        info[field] = outcome
        if final:
            info["thumbnail_final_at"] = now_iso()
        results[name] = outcome
        write_json_atomic(record_path, record)
        record_video(folder, video.stem, "uploaded", **{field: outcome})
        if _stops_thumbnails(outcome):
            log.warning("YouTube: thumbnails stopped for now (%s); the rest are tried again next time", outcome)
            break
    return results


DEFAULT_THUMBNAIL_REFRESH_DAYS = 2


def thumbnail_refresh_days() -> int:
    """THUMBNAIL_REFRESH_DAYS: how many earlier days' uploads the daily run re-sets the thumbnail of (default
    2: yesterday and the day before; 0 or "off" turns the pass off)."""
    raw = os.environ.get("THUMBNAIL_REFRESH_DAYS", "").strip().lower()
    if raw in ("off", "none", "never", "no"):
        return 0
    try:
        return max(0, int(raw)) if raw else DEFAULT_THUMBNAIL_REFRESH_DAYS
    except ValueError:
        return DEFAULT_THUMBNAIL_REFRESH_DAYS


def refresh_thumbnails(today: date, days_back: int | None = None) -> dict:
    """The next-day thumbnail pass of the daily run: set_day_thumbnails(final=True) for each of the
    `days_back` days before `today` (oldest first). By then YouTube has long finished processing those
    Shorts, so the title page sticks on the Shorts tab. Each video is done once (its `thumbnail_final` is
    "ok" afterwards); a failure is tried again by the next run while the day is in range. Costs 50 quota units
    per video. Returns {"days", "set", "failed", "skipped"} (counts) for status.json and the run summary.
    Raises YouTubeAuthError when the sign-in is missing; anything else is per video and never raises."""
    days_back = thumbnail_refresh_days() if days_back is None else days_back
    days = [today - timedelta(days=k) for k in range(days_back, 0, -1)]
    summary = {"days": [d.isoformat() for d in days], "set": 0, "failed": 0, "skipped": 0}
    for day in days:
        done = set_day_thumbnails(day, final=True)
        summary["set"] += sum(1 for o in done.values() if o == "ok")
        summary["failed"] += sum(1 for o in done.values() if o.startswith("failed"))
        summary["skipped"] += sum(1 for o in done.values() if o.startswith("skipped"))
        if any(_stops_thumbnails(o) for o in done.values()):
            break
    if summary["set"] or summary["failed"] or summary["skipped"]:
        log.info("YouTube: final thumbnails for %s: %d set, %d failed, %d skipped", ", ".join(summary["days"]),
                 summary["set"], summary["failed"], summary["skipped"])
    return summary


DEFAULT_THUMBNAIL_SAME_DAY_MINUTES = 15


def thumbnail_same_day_minutes() -> int:
    """THUMBNAIL_SAME_DAY_MINUTES: how long after the day's last upload the run re-sets that day's thumbnails
    (default 15; 0 or "off" leaves them to the next day's run, refresh_thumbnails)."""
    raw = os.environ.get("THUMBNAIL_SAME_DAY_MINUTES", "").strip().lower()
    if raw in ("off", "none", "never", "no"):
        return 0
    try:
        return max(0, int(raw)) if raw else DEFAULT_THUMBNAIL_SAME_DAY_MINUTES
    except ValueError:
        return DEFAULT_THUMBNAIL_SAME_DAY_MINUTES


def same_day_thumbnail_wait(day: date, minutes: int | None = None, now: datetime | None = None) -> float | None:
    """Seconds still to wait before `day`'s thumbnails can be re-set: `minutes` after its newest upload that
    has no final thumbnail yet (0.0 when that time has passed, or when no upload time was recorded). None when
    the pass is off or no video of the day needs it."""
    minutes = thumbnail_same_day_minutes() if minutes is None else minutes
    if minutes <= 0:
        return None
    record = read_json(OUTPUT_DIR / day.isoformat() / "uploads.json", default={}) or {}
    due = [info for info in record.values()
           if isinstance(info, dict) and info.get("id") and info.get("thumbnail_final") != "ok"]
    if not due:
        return None
    now = now or datetime.now().astimezone()
    newest = None
    for info in due:
        try:
            at = datetime.fromisoformat(info.get("uploaded_at") or "")
        except ValueError:
            continue
        at = at if at.tzinfo else at.astimezone()
        newest = at if newest is None or at > newest else newest
    if newest is None:
        return 0.0
    return max(0.0, (newest + timedelta(minutes=minutes) - now).total_seconds())


def finish_day_thumbnails(day: date) -> dict:
    """The same-day thumbnail pass: set_day_thumbnails(final=True) for `day` itself, for the end of the run
    that uploaded it (the caller waits same_day_thumbnail_wait first). Without it the day's Shorts show an
    auto-picked frame until the next day's run. Videos done here are `thumbnail_final` "ok", so
    refresh_thumbnails leaves them alone tomorrow; anything missed is still picked up there. Returns
    {"day", "set", "failed", "skipped"}. Raises YouTubeAuthError when the sign-in is missing."""
    done = set_day_thumbnails(day, final=True)
    summary = {"day": day.isoformat(),
               "set": sum(1 for o in done.values() if o == "ok"),
               "failed": sum(1 for o in done.values() if o.startswith("failed")),
               "skipped": sum(1 for o in done.values() if o.startswith("skipped"))}
    log.info("YouTube: same-day thumbnails for %s: %d set, %d failed, %d skipped", day, summary["set"],
             summary["failed"], summary["skipped"])
    return summary


def days_with_pending_uploads(today: date) -> list[date]:
    """Every dated output folder (up to and including `today`) that still
    holds a video without a completed upload — however old, so a video
    blocked by a limit for a week is still picked up, not forgotten."""
    days = []
    for folder in OUTPUT_DIR.iterdir() if OUTPUT_DIR.is_dir() else []:
        try:
            day = date.fromisoformat(folder.name)
        except ValueError:
            continue
        if folder.is_dir() and day <= today and pending_videos(folder):
            days.append(day)
    return sorted(days)


DEFAULT_UPLOAD_MAX_AGE_DAYS = 2


def _max_age_days() -> int | None:
    """UPLOAD_MAX_AGE_DAYS: how old (in days) a leftover video may be and still
    go up with the daily run. News goes stale, so the default is short; set
    "off" to upload leftovers of any age."""
    raw = os.environ.get("UPLOAD_MAX_AGE_DAYS", "").strip().lower()
    if raw in ("off", "none", "never"):
        return None
    try:
        return int(raw) if raw else DEFAULT_UPLOAD_MAX_AGE_DAYS
    except ValueError:
        return DEFAULT_UPLOAD_MAX_AGE_DAYS


def upload_recent(today: date, days_back: int | None = None) -> list[str]:
    """Uploads anything still pending from the last few days (oldest first),
    then today's videos — so a video blocked by a limit goes up on a later
    run. Videos older than UPLOAD_MAX_AGE_DAYS (default 2) are left on disk
    and reported, not published: a two-week-old news video is worse than none.
    Upload a specific old day by hand with `youtube_upload YYYY-MM-DD`."""
    if days_back is None:
        days_back = _max_age_days()
    uploaded = []
    for day in days_with_pending_uploads(today):
        if days_back is not None and (today - day).days > days_back:
            log.warning("YouTube: %s has videos still pending but is %d days old (limit %d); "
                        "not uploading stale news. Upload by hand if you still want them: "
                        "python -m newsletter_video.youtube_upload %s",
                        day, (today - day).days, days_back, day)
            continue
        uploaded += upload_day(day)
    return uploaded


def publish_day(day: date, privacy: str = "public") -> list[str]:
    """Sets every recorded upload for `day` to `privacy`. Returns the IDs changed."""
    record_path = OUTPUT_DIR / day.isoformat() / "uploads.json"
    if not record_path.exists():
        log.info("YouTube: no uploads recorded for %s", day)
        return []
    record = read_json(record_path, default={}) or {}
    creds = _credentials(interactive=False)
    if creds is None or SCOPES[2] not in set(creds.scopes or []):
        raise YouTubeAuthError("YouTube: not authorized to change visibility — rerun --auth")

    from googleapiclient.errors import HttpError

    youtube = _youtube_client(creds)
    changed = []
    for name, info in record.items():
        if not info.get("id"):
            continue  # an attempt with no recorded result; nothing to publish
        try:
            youtube.videos().update(part="status", body={
                "id": info["id"],
                "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False},
            }).execute()
        except HttpError as exc:
            log.error("YouTube: could not set %s to %s: %s", name, privacy, exc.reason)
            continue
        info["privacy"] = privacy
        changed.append(info["id"])
        log.info("YouTube: %s is now %s", name, privacy)
    write_json_atomic(record_path, record)
    return changed


if __name__ == "__main__":
    from dotenv import load_dotenv

    load_dotenv(PROJECT_ROOT / ".env")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if "--auth" in sys.argv:
        creds = _credentials(interactive=True)
        granted = set(creds.scopes or [])
        if SCOPES[0] not in granted:
            print("Upload permission wasn't granted — rerun --auth and allow \"Manage your YouTube videos\".")
            sys.exit(1)
        if SCOPES[1] not in granted:
            print("Authorized for uploads. (Channel name not shown: the optional "
                  "\"View your YouTube account\" permission was not granted.)")
            sys.exit(0)
        from googleapiclient.discovery import build

        channels = build("youtube", "v3", credentials=creds, cache_discovery=False).channels()
        items = channels.list(part="snippet", mine=True).execute().get("items", [])
        if items:
            print(f"Authorized: uploads will go to the channel \"{items[0]['snippet']['title']}\"")
        else:
            print("Authorized, but this Google account has no YouTube channel yet — create one, then rerun --auth.")
    else:
        try:
            if "--thumbnails" in sys.argv:
                done = set_day_thumbnails(date.fromisoformat(args[0]) if args else date.today(),
                                          final="--final" in sys.argv)
                for name, outcome in done.items():
                    print(f"{name}: {outcome}")
            elif "--publish" in sys.argv:
                publish_day(date.fromisoformat(args[0]) if args else date.today())
            else:
                target = date.fromisoformat(args[0]) if args else date.today()
                upload_day(target, dry_run="--dry-run" in sys.argv)
        except YouTubeAuthError as exc:
            print(exc)
            sys.exit(1)
