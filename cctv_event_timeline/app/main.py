import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from secrets import compare_digest
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image

from .config import Settings
from .database import Database
from .hikvision import TimestampMode, playback_url, stream_url
from .homeassistant import HomeAssistantClient
from .log_buffer import SanitizedLogBuffer
from .media import MAX_SNAPSHOT_BYTES, MediaError, MediaManager
from .models import ChannelList, ClipGenerationRequest, HistoricalSnapshot, HistoryTest, PlaybackTest, VlcCredentials
from .security import redact, safe_name
from .storage import cpu_report, storage_report
from .task_tracker import TaskTracker
from .vlc_credentials import COOKIE_NAME as VLC_COOKIE_NAME
from .vlc_credentials import VlcCredentialStore

settings = Settings.load()
settings.data_dir.mkdir(parents=True, exist_ok=True)
db = Database(settings.data_dir / "events.db")
ha = HomeAssistantClient()
task_tracker = TaskTracker()
media = MediaManager(settings, db, task_tracker)
log = logging.getLogger("timeline")
logging.basicConfig(level=getattr(logging, settings.log_level.upper(), logging.INFO), format="%(asctime)s %(levelname)s %(message)s")
runtime_logs = SanitizedLogBuffer((settings.nvr_username, settings.nvr_password, settings.snapshot_api_token,
                                   settings.snapshot_upload_url, settings.snapshot_upload_token))
vlc_credentials = VlcCredentialStore(settings.data_dir)
stop_event = asyncio.Event()
reconcile_lock = asyncio.Lock()
thumbnail_recovery_lock = asyncio.Lock()


def install_runtime_log_handler():
    for logger_name in ("", "uvicorn.error", "uvicorn.access"):
        target = logging.getLogger(logger_name)
        if runtime_logs not in target.handlers:
            target.addHandler(runtime_logs)


def channel(channel_id: int):
    return next((c for c in settings.channels() if c.id == channel_id), None)


def public_event(row: dict):
    if row.get("video_status") == "generating" and row.get("id") not in media.jobs:
        detail = "Clip generation stopped without producing a file; retry the clip and check Diagnostics"
        db.update(row["id"], video_status="failed", video_error=detail, last_error=detail)
        log.error("Reconciled orphaned historical clip event=%s to failed", row["id"])
        row = db.event(row["id"]) or row
    keep = ("id", "channel_id", "started_at", "ended_at", "status", "thumbnail_status", "thumbnail_source",
            "video_status", "video_size", "video_duration", "video_codec", "video_error", "last_error", "retry_count",
            "source_codec", "source_codec_label", "pre_roll", "post_roll")
    result = {k: row.get(k) for k in keep}
    try:
        result["generation_details"] = json.loads(row["generation_json"]) if row.get("generation_json") else None
    except (TypeError, json.JSONDecodeError):
        result["generation_details"] = None
    c = channel(row["channel_id"]); result["camera_name"] = c.name if c else f"Camera {row['channel_id']}"
    result["thumbnail_url"] = f"api/events/{row['id']}/thumbnail" if row.get("thumbnail_name") else None
    result["video_url"] = f"api/events/{row['id']}/video" if row.get("video_status") == "ready" else None
    try:
        credential_free_url = event_playback(row, credentials=("", "")).url
        result["credential_free_rtsp_url"] = credential_free_url
        # Retain the old field for clients while making it useful and safe: no
        # user-info is present, rather than replacing it with invalid asterisks.
        result["redacted_rtsp_url"] = credential_free_url
    except ValueError:
        result["credential_free_rtsp_url"] = None
        result["redacted_rtsp_url"] = None
    return result


def event_playback(row: dict, stream="main", mode=None, offset=None, duration=None, pre_roll=None, post_roll=None,
                   credentials: tuple[str, str] | None = None, *, latest_end: datetime | None = None):
    c = channel(row["channel_id"])
    if not c: raise ValueError("Channel mapping no longer exists")
    start = datetime.fromisoformat(row["started_at"])
    end_value = row.get("ended_at")
    end_time = datetime.fromisoformat(end_value) if end_value else start + timedelta(seconds=30)
    if end_time <= start:
        end_time = start + timedelta(seconds=30)
        db.update(row["id"], status="partial", last_error="Invalid stored event end time; using a bounded 30-second playback fallback")
    end = end_time.isoformat()
    if duration: end = (datetime.fromisoformat(row["started_at"]) + timedelta(seconds=duration)).isoformat()
    username, password = credentials if credentials is not None else (settings.nvr_username, settings.nvr_password)
    return playback_url(host=settings.nvr_host, port=settings.rtsp_port, username=username,
                        password=password, track=c.main_track if stream == "main" else c.sub_track,
                        start=row["started_at"], end=end, mode=TimestampMode(mode or row["timestamp_mode"]),
                        nvr_timezone=settings.nvr_timezone, offset_minutes=offset if offset is not None else row["applied_offset"],
                        pre_roll=row["pre_roll"] if pre_roll is None else pre_roll,
                        post_roll=row["post_roll"] if post_roll is None else post_roll,
                        max_seconds=settings.max_clip_seconds, latest_end=latest_end,
                        path_template=settings.playback_rtsp_path_template, channel=c.nvr_channel, stream=stream)


async def handle_state(event: dict):
    data = event.get("data", {}); entity = data.get("entity_id")
    c = next((x for x in settings.channels() if x.enabled and x.motion_entity == entity), None)
    if not c: return
    old, new = data.get("old_state") or {}, data.get("new_state") or {}
    if not new: return
    event_id = db.transition(c.id, entity, old.get("state"), new.get("state"), new.get("last_changed") or event.get("time_fired"),
                             {"context_id": new.get("context", {}).get("id")}, settings.pre_roll_seconds,
                             settings.post_roll_seconds, settings.timestamp_mode,
                             c.timestamp_offset_minutes if c.timestamp_offset_minutes is not None else settings.manual_offset_minutes,
                             settings.merge_gap_seconds)
    if event_id and new.get("state") == "on" and c.camera_entity:
        asyncio.create_task(quick_snapshot(event_id, c.camera_entity))
    if event_id and new.get("state") == "off": asyncio.create_task(final_thumbnail(event_id))


async def quick_snapshot(event_id: str, entity: str):
    try:
        content, _ = await ha.snapshot(entity); name = safe_name(event_id) + ".jpg"
        temp = media.tmp / (name + ".tmp"); final = media.thumbs / name
        temp.write_bytes(content)
        with Image.open(temp) as image: image.verify()
        temp.replace(final); db.update(event_id, thumbnail_status="ready", thumbnail_name=name, thumbnail_source="ha_live")
    except Exception as exc:
        db.update(event_id, thumbnail_status="failed", last_error=redact(exc))


async def final_thumbnail(event_id: str, delay: int = 8):
    started = time.monotonic()
    log.info("Historical thumbnail queued event=%s delay_seconds=%s", event_id, delay)
    await asyncio.sleep(delay)
    log.info("Historical thumbnail delay complete event=%s delay_ms=%s", event_id,
             round((time.monotonic() - started) * 1000))
    row = db.event(event_id)
    if not row: return
    try:
        request_started = time.monotonic()
        request = event_playback(row, stream="main", pre_roll=0, latest_end=datetime.now(timezone.utc))
        c = channel(row["channel_id"])
        log.info("Historical thumbnail request built event=%s channel=%s request_ms=%s pre_roll_seconds=0",
                 event_id, row["channel_id"], round((time.monotonic() - request_started) * 1000))
        name = await media.thumbnail(event_id, request.url, channel_id=row["channel_id"], track=c.main_track if c else None)
        db.update(event_id, thumbnail_status="ready", thumbnail_name=name, thumbnail_source="nvr_historical", status="ready")
        log.info("Historical thumbnail persisted event=%s total_ms=%s", event_id,
                 round((time.monotonic() - started) * 1000))
    except Exception as exc:
        db.update(event_id, thumbnail_status="partial" if row.get("thumbnail_name") else "failed", status="partial",
                  last_error=redact(exc, (settings.nvr_username, settings.nvr_password)))
        log.error("Historical thumbnail finalisation failed event=%s total_ms=%s error=%s", event_id,
                  round((time.monotonic() - started) * 1000),
                  redact(exc, (settings.nvr_username, settings.nvr_password)))


async def recover_pending_thumbnails():
    if thumbnail_recovery_lock.locked():
        return
    pending = db.pending_thumbnails()
    async with task_tracker.track("thumbnail_recovery", {"pending_count": len(pending)}) as task_id:
        task_tracker.update(task_id, phase="waiting_for_worker")
        async with thumbnail_recovery_lock:
            for row in pending:
                if stop_event.is_set():
                    return
                task_tracker.update(task_id, phase="processing", details={"event_id": row["id"]})
                await final_thumbnail(row["id"], delay=0)


async def reconcile():
    async with task_tracker.track("history_reconciliation") as task_id:
        task_tracker.update(task_id, phase="waiting_for_lock")
        async with reconcile_lock:
            for c in settings.channels():
                if not c.enabled or not c.motion_entity: continue
                task_tracker.update(task_id, phase="reading_history", details={"channel_id": c.id})
                try:
                    states = await ha.history(c.motion_entity, settings.history_backfill_hours)
                    states = sorted(states, key=lambda state: state.get("last_changed") or state.get("last_updated") or "")
                    previous = None
                    for state in states:
                        value = state.get("state")
                        if value in {"on", "off"}:
                            db.transition(c.id, c.motion_entity, previous, value,
                                          state.get("last_changed") or state.get("last_updated"), {},
                                          settings.pre_roll_seconds, settings.post_roll_seconds, settings.timestamp_mode,
                                          c.timestamp_offset_minutes or settings.manual_offset_minutes,
                                          settings.merge_gap_seconds)
                            previous = value
                except Exception as exc: log.warning("History reconciliation failed for channel %s: %s", c.id, redact(exc))
            asyncio.create_task(recover_pending_thumbnails())


async def refresh_camera_codecs():
    channels = [item for item in settings.channels() if item.enabled]
    async with task_tracker.track("codec_validation", {"camera_count": len(channels)}) as task_id:
        for item in channels:
            task_tracker.update(task_id, phase="probing_camera", details={
                "channel_id": item.id, "camera_name": item.name, "track": item.main_track,
            })
            try:
                request = stream_url(
                    host=settings.nvr_host, port=settings.rtsp_port, username=settings.nvr_username,
                    password=settings.nvr_password, track=item.main_track,
                    path_template=settings.live_rtsp_path_template, channel=item.nvr_channel, stream="main",
                )
                detected = await media.codec_for(item.id, item.main_track, request.url)
                log.info("Codec validation channel=%s track=%s codec=%s", item.id, item.main_track,
                         detected.get("codec_label") or detected.get("codec"))
            except Exception as exc:
                log.warning("Codec validation failed for channel %s: %s", item.id,
                            redact(exc, (settings.nvr_username, settings.nvr_password)))
        task_tracker.update(task_id, phase="complete")


async def home_assistant_subscription():
    async with task_tracker.track("home_assistant_subscription") as task_id:
        task_tracker.update(task_id, phase="connected_or_reconnecting")
        await ha.subscribe(handle_state, stop_event)


@asynccontextmanager
async def lifespan(app):
    install_runtime_log_handler()
    stop_event.clear(); media.cleanup()
    tasks = [asyncio.create_task(home_assistant_subscription()), asyncio.create_task(reconcile())]
    yield
    stop_event.set()
    for task in tasks: task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    for task in list(media.jobs.values()): task.cancel()


app = FastAPI(title="CCTV Event Timeline", version="0.1.25", lifespan=lifespan, docs_url=None, redoc_url=None)
static = Path(__file__).parent / "static"
index_html = (static / "index.html").read_text(encoding="utf-8")
app.mount("/static", StaticFiles(directory=static), name="static")


@app.middleware("http")
async def secure(request: Request, call_next):
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        fetch_site = request.headers.get("sec-fetch-site")
        if fetch_site == "cross-site": return JSONResponse({"error": {"code": "cross_origin", "message": "Cross-origin request rejected"}}, 403)
    response = await call_next(request)
    response.headers.update({"X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
                             "Content-Security-Policy": "default-src 'self'; img-src 'self' blob:; media-src 'self' blob:; style-src 'self'; script-src 'self'; frame-ancestors 'self'"})
    return response


@app.exception_handler(Exception)
async def errors(request, exc):
    log.error("Request failed: %s", redact(exc, (settings.nvr_username, settings.nvr_password)))
    return JSONResponse({"error": {"code": "internal_error", "message": redact(exc, (settings.nvr_username, settings.nvr_password))}}, 500)


@app.get("/", response_class=HTMLResponse)
@app.get("/settings", response_class=HTMLResponse)
@app.get("/diagnostics", response_class=HTMLResponse)
async def index(): return index_html


@app.get("/api/health")
async def health():
    return {"status": "ok", "database": str(db.path.exists()), "home_assistant_last_connected": ha.last_connected,
            "media": media.health(), "enabled_channels": sum(c.enabled for c in settings.channels())}


@app.get("/api/config")
async def config(): return {"settings": settings.safe_summary(), "channels": [c.model_dump() for c in settings.channels()]}


@app.put("/api/channels")
async def save_channels(body: ChannelList):
    settings.save_channels(body)
    db.clear_camera_codecs()
    asyncio.create_task(reconcile())
    asyncio.create_task(refresh_camera_codecs())
    return {"ok": True, "history_backfill_queued": True, "codec_validation_queued": True,
            "channels": [c.model_dump() for c in body.channels]}


def vlc_cookie_secure(request: Request) -> bool:
    forwarded = request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
    return request.url.scheme == "https" or forwarded == "https"


@app.get("/api/vlc-credentials")
async def vlc_credential_status(request: Request):
    configured = vlc_credentials.decrypt(request.cookies.get(VLC_COOKIE_NAME)) is not None
    return JSONResponse({"configured": configured}, headers={"Cache-Control": "no-store"})


@app.post("/api/vlc-credentials")
async def save_vlc_credentials(body: VlcCredentials, request: Request):
    response = JSONResponse({"configured": True}, headers={"Cache-Control": "no-store"})
    response.set_cookie(
        VLC_COOKIE_NAME, vlc_credentials.encrypt(body.username, body.password), max_age=180 * 86400,
        httponly=True, secure=vlc_cookie_secure(request), samesite="strict", path="/",
    )
    return response


@app.delete("/api/vlc-credentials")
async def clear_vlc_credentials(request: Request):
    response = JSONResponse({"configured": False}, headers={"Cache-Control": "no-store"})
    response.delete_cookie(VLC_COOKIE_NAME, path="/", secure=vlc_cookie_secure(request), samesite="strict")
    return response


@app.get("/api/entities")
async def entities(): return await ha.entities()


@app.get("/api/events")
async def events(date: str, channel_id: int | None = Query(None, ge=1, le=8), status: str | None = None,
                 limit: int = Query(100, ge=1, le=200), offset: int = Query(0, ge=0)):
    try:
        local_day = datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=ZoneInfo(settings.nvr_timezone))
    except ValueError:
        raise HTTPException(422, "Date must use YYYY-MM-DD") from None
    start_utc = local_day.astimezone(timezone.utc)
    end_utc = (local_day + timedelta(days=1)).astimezone(timezone.utc)
    return {"items": [public_event(x) for x in db.list_events(start_utc.isoformat(), end_utc.isoformat(), channel_id, status, limit, offset)]}


@app.get("/api/events/{event_id}")
async def event(event_id: str):
    row = db.event(event_id)
    if not row: raise HTTPException(404, "Event not found")
    return public_event(row)


@app.get("/api/events/{event_id}/vlc")
async def open_in_vlc(event_id: str, request: Request):
    row = db.event(event_id)
    if not row:
        raise HTTPException(404, "Event not found")
    credentials = vlc_credentials.decrypt(request.cookies.get(VLC_COOKIE_NAME)) or ("", "")
    try:
        playback = event_playback(row, credentials=credentials)
    except ValueError as exc:
        raise HTTPException(422, redact(exc, credentials)) from None
    return RedirectResponse(playback.url, status_code=302, headers={"Cache-Control": "no-store"})


@app.get("/api/events/{event_id}/thumbnail")
async def thumbnail(event_id: str):
    row = db.event(event_id)
    if not row or not row.get("thumbnail_name"): raise HTTPException(404, "Thumbnail unavailable")
    path = media.thumbs / (safe_name(Path(row["thumbnail_name"]).stem) + ".jpg")
    if not path.is_file(): raise HTTPException(404, "Thumbnail unavailable")
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})


def require_snapshot_token(request: Request) -> None:
    token = settings.snapshot_api_token
    if len(token) < 32:
        raise HTTPException(404, "Historical snapshot API is disabled")
    scheme, _, supplied = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not compare_digest(supplied.encode(), token.encode()):
        raise HTTPException(401, "Invalid snapshot API token", headers={"WWW-Authenticate": "Bearer"})


@app.post("/api/snapshots/historical")
async def historical_snapshot(snapshot: HistoricalSnapshot, request: Request):
    require_snapshot_token(request)
    c = channel(snapshot.channel_id)
    if not c:
        raise HTTPException(404, "No camera mapping for that channel")
    target = snapshot.timestamp.astimezone(timezone.utc)
    now = datetime.now(timezone.utc)
    if target > now:
        raise HTTPException(422, "Snapshot timestamp must be in the past")
    start = target.replace(microsecond=0)
    end = start + timedelta(seconds=15)

    async def capture(available_until: datetime) -> bytes:
        playback = playback_url(
            host=settings.nvr_host, port=settings.rtsp_port,
            username=settings.nvr_username, password=settings.nvr_password, track=c.main_track,
            start=start, end=end, mode=TimestampMode(settings.timestamp_mode), latest_end=available_until,
            nvr_timezone=settings.nvr_timezone,
            offset_minutes=c.timestamp_offset_minutes if c.timestamp_offset_minutes is not None else settings.manual_offset_minutes,
            path_template=settings.playback_rtsp_path_template, channel=c.nvr_channel, stream="main",
        )
        return await media.historical_snapshot(playback.url, (target - start).total_seconds())

    try:
        # Leave time for FFmpeg cancellation and the response before Core's 45-second deadline.
        async with asyncio.timeout(40):
            # Hikvision RTSP timestamps use whole seconds. Let the requested second finish.
            until_next_second = (start + timedelta(seconds=1) - now).total_seconds()
            if until_next_second > 0:
                await asyncio.sleep(until_next_second)
            attempted_at = datetime.now(timezone.utc)
            try:
                jpeg = await capture(attempted_at)
            except MediaError as exc:
                if attempted_at >= end or "400 Bad Request" not in str(exc):
                    raise
                # Keep the same start and fractional seek. Only give the NVR more recorded time.
                log.info("Retrying historical snapshot on channel %s after the playback window has elapsed", c.id)
                remaining = (end - datetime.now(timezone.utc)).total_seconds()
                if remaining > 0:
                    await asyncio.sleep(remaining)
                jpeg = await capture(datetime.now(timezone.utc))
    except TimeoutError:
        log.warning("Historical snapshot timed out for channel %s", c.id)
        raise HTTPException(504, "The historical snapshot did not finish in time") from None
    except (MediaError, OSError, ValueError, OverflowError) as exc:
        log.warning("Historical snapshot failed for channel %s: %s", c.id,
                    redact(exc, (settings.nvr_username, settings.nvr_password)))
        raise HTTPException(502, "The NVR did not supply a frame for that time") from None
    return Response(jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.post("/api/snapshots/upload", status_code=204)
async def upload_snapshot(request: Request):
    require_snapshot_token(request)
    try:
        destination = httpx.URL(settings.snapshot_upload_url)
    except httpx.InvalidURL:
        raise HTTPException(409, "Configure a valid HTTPS snapshot upload URL") from None
    if destination.scheme != "https" or not destination.host or destination.userinfo:
        raise HTTPException(409, "Configure a valid HTTPS snapshot upload URL without embedded credentials")
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "image/jpeg":
        raise HTTPException(415, "Expected an image/jpeg request")

    jpeg = bytearray()
    async for chunk in request.stream():
        if len(jpeg) + len(chunk) > MAX_SNAPSHOT_BYTES:
            raise HTTPException(413, "Snapshot is too large")
        jpeg.extend(chunk)
    if not (4 < len(jpeg) and jpeg.startswith(b"\xff\xd8") and jpeg.endswith(b"\xff\xd9")):
        raise HTTPException(422, "Expected a complete JPEG")

    headers = {"Content-Type": "image/jpeg"}
    if settings.snapshot_upload_token:
        headers["Authorization"] = f"Bearer {settings.snapshot_upload_token}"
    try:
        async with asyncio.timeout(15), httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
            async with client.stream("POST", destination, headers=headers, content=bytes(jpeg)) as uploaded:
                if not uploaded.is_success:
                    log.warning("Snapshot upload endpoint returned HTTP %s", uploaded.status_code)
                    raise HTTPException(502, f"Upload endpoint returned HTTP {uploaded.status_code}")
    except (TimeoutError, httpx.TimeoutException):
        log.warning("Snapshot upload timed out")
        raise HTTPException(504, "Snapshot upload timed out") from None
    except (httpx.RequestError, UnicodeError):
        log.warning("Could not send snapshot to the upload endpoint")
        raise HTTPException(502, "Could not send snapshot to the upload endpoint") from None
    return Response(status_code=204)


@app.post("/api/events/{event_id}/generate")
async def generate(event_id: str, body: ClipGenerationRequest | None = None):
    row = db.event(event_id)
    if not row: raise HTTPException(404, "Event not found")
    if not settings.nvr_username or not settings.nvr_password: raise HTTPException(409, "NVR credentials are not configured")
    selected_pre_roll = body.pre_roll_seconds if body and body.pre_roll_seconds is not None else row["pre_roll"]
    selected_post_roll = body.post_roll_seconds if body and body.post_roll_seconds is not None else row["post_roll"]
    try:
        request = event_playback(row, pre_roll=selected_pre_roll, post_roll=selected_post_roll)
    except ValueError as exc:
        raise HTTPException(422, redact(exc, (settings.nvr_username, settings.nvr_password))) from None
    duration = (request.end_utc - request.start_utc).total_seconds()
    c = channel(row["channel_id"])
    details = {
        "event_id": event_id, "channel_id": row["channel_id"], "camera_name": c.name if c else None,
        "track": c.main_track if c else None, "playback_start": request.playback_start,
        "playback_end": request.playback_end, "redacted_playback_url": request.redacted_url,
        "pre_roll_seconds": selected_pre_roll, "post_roll_seconds": selected_post_roll,
        "rtsp_transport": settings.rtsp_transport,
    }
    media.enqueue(event_id, request.url, duration, channel_id=row["channel_id"],
                  track=c.main_track if c else None, request_details=details)
    log.info("Historical clip requested event=%s channel=%s duration=%.3fs pre_roll=%ss post_roll=%ss",
             event_id, row["channel_id"], duration, selected_pre_roll, selected_post_roll)
    return {"status": db.event(event_id)["video_status"] if event_id not in media.jobs else "generating",
            "stream_url": f"api/events/{event_id}/stream", "pre_roll_seconds": selected_pre_roll,
            "post_roll_seconds": selected_post_roll, "bounded_duration_seconds": duration}


@app.post("/api/events/{event_id}/cancel")
async def cancel_generation(event_id: str):
    if not db.event(event_id):
        raise HTTPException(404, "Event not found")
    cancelled = await media.cancel_clip(event_id, "Playback closed because no viewer remains")
    return {"cancelled": cancelled, "video_status": db.event(event_id)["video_status"]}


@app.get("/api/events/{event_id}/stream")
async def progressive_video(event_id: str):
    row = db.event(event_id)
    if not row:
        raise HTTPException(404, "Event not found")
    if row.get("video_status") == "ready" and row.get("video_name"):
        path = media.videos / (safe_name(Path(row["video_name"]).stem) + ".mp4")
        if path.is_file():
            return FileResponse(path, media_type="video/mp4", headers={"Cache-Control": "private, no-store"})
    if row.get("video_status") != "generating" and event_id not in media.jobs:
        raise HTTPException(409, row.get("video_error") or "Video is not being generated")
    return StreamingResponse(media.progressive_clip(event_id), media_type="video/mp4",
                             headers={"Cache-Control": "private, no-store, no-transform",
                                      "X-Content-Type-Options": "nosniff", "X-Accel-Buffering": "no",
                                      "Content-Encoding": "identity"})


@app.delete("/api/events/{event_id}/video")
async def delete_video(event_id: str):
    row = db.event(event_id)
    if not row: raise HTTPException(404, "Event not found")
    await media.cancel_clip(event_id, "Cached clip deleted by user")
    media.delete_clip(row); return {"ok": True}


@app.get("/api/events/{event_id}/video")
async def video(event_id: str, request: Request):
    row = db.event(event_id)
    if not row or row.get("video_status") != "ready" or not row.get("video_name"): raise HTTPException(404, "Video unavailable")
    path = media.videos / (safe_name(Path(row["video_name"]).stem) + ".mp4")
    if not path.is_file(): raise HTTPException(404, "Video unavailable")
    size = path.stat().st_size; range_header = request.headers.get("range")
    if not range_header: return FileResponse(path, media_type="video/mp4", headers={"Accept-Ranges": "bytes"})
    try:
        spec = range_header.removeprefix("bytes=").split(",")[0]; first, last = spec.split("-")
        start = int(first) if first else max(0, size - int(last)); end = min(int(last) if last else size - 1, size - 1)
        if start > end: raise ValueError
    except ValueError: return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
    def chunks():
        with path.open("rb") as fh:
            fh.seek(start); remaining = end - start + 1
            while remaining:
                chunk = fh.read(min(65536, remaining))
                if not chunk: break
                remaining -= len(chunk); yield chunk
    return StreamingResponse(chunks(), 206, media_type="video/mp4", headers={"Content-Range": f"bytes {start}-{end}/{size}", "Accept-Ranges": "bytes", "Content-Length": str(end-start+1)})


@app.post("/api/diagnostics/health")
async def diag_health():
    started = time.monotonic(); test = settings.data_dir / ".write-test"; test.write_text("ok"); test.unlink()
    result = {"status": "pass", "duration_ms": round((time.monotonic()-started)*1000), "database_writable": True, **media.health()}
    db.store_diagnostic("health", result); return result


@app.post("/api/diagnostics/home-assistant")
async def diag_ha():
    started = time.monotonic(); info = await ha.info(); result = {"status": "pass", "duration_ms": round((time.monotonic()-started)*1000), **info}
    db.store_diagnostic("home_assistant", result); return result


@app.post("/api/diagnostics/entities")
async def diag_entities():
    found = await ha.entities(); ids = {x["entity_id"] for x in found["motion"] + found["cameras"]}
    mappings = [{"channel": c.id, "motion_exists": c.motion_entity in ids, "camera_exists": c.camera_entity in ids} for c in settings.channels()]
    result = {"status": "pass", "entities": found, "mappings": mappings}; db.store_diagnostic("entities", result); return result


@app.post("/api/diagnostics/network")
async def diag_network():
    started = time.monotonic()
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(settings.nvr_host, settings.rtsp_port), 5); writer.close(); await writer.wait_closed(); status, detail = "pass", "TCP connection succeeded"
    except Exception as exc: status, detail = "fail", redact(exc)
    result = {"status": status, "detail": detail, "host": settings.nvr_host, "port": settings.rtsp_port, "duration_ms": round((time.monotonic()-started)*1000)}
    db.store_diagnostic("network", result); return result


@app.post("/api/diagnostics/playback-url")
async def diag_url(test: PlaybackTest):
    c = channel(test.channel_id)
    if not c: raise HTTPException(404, "Channel not found")
    end = test.start + timedelta(seconds=test.duration_seconds)
    request = playback_url(host=settings.nvr_host, port=settings.rtsp_port, username=settings.nvr_username, password=settings.nvr_password,
                           track=c.main_track, start=test.start, end=end,
                           mode=TimestampMode(test.mode or settings.timestamp_mode), nvr_timezone=settings.nvr_timezone,
                           offset_minutes=test.offset_minutes if test.offset_minutes is not None else settings.manual_offset_minutes,
                           max_seconds=30, path_template=settings.playback_rtsp_path_template,
                           channel=c.nvr_channel, stream="main")
    return {"status": "pass", "redacted_url": request.redacted_url, "start_utc": request.start_utc,
            "end_utc": request.end_utc, "playback_start": request.playback_start,
            "playback_end": request.playback_end, "playback_stream": "main"}


@app.post("/api/diagnostics/live-probe")
async def diag_probe(test: PlaybackTest):
    c = channel(test.channel_id)
    if not c:
        raise HTTPException(404, "Channel not found")
    req = stream_url(host=settings.nvr_host, port=settings.rtsp_port,
                     username=settings.nvr_username, password=settings.nvr_password,
                     track=c.main_track if test.stream == "main" else c.sub_track,
                     path_template=settings.live_rtsp_path_template,
                     channel=c.nvr_channel, stream=test.stream)
    result = {"status": "pass", "probe": await media.probe(req.url), "url": req.redacted_url}; db.store_diagnostic("probe", result); return result


async def codec_probe_result(url: str) -> dict:
    started = time.monotonic()
    try:
        probe = await media.probe(url)
        stream = next((item for item in probe.get("streams", []) if item.get("codec_type") == "video"), {})
        return {
            "status": "pass", "codec": (stream.get("codec_name") or "unknown").lower(),
            "codec_label": media._codec_label(stream), "profile": stream.get("profile"),
            "width": stream.get("width"), "height": stream.get("height"),
            "frame_rate": stream.get("r_frame_rate"),
            "duration_ms": round((time.monotonic() - started) * 1000),
        }
    except Exception as exc:
        return {"status": "fail", "error": redact(exc, (settings.nvr_username, settings.nvr_password)),
                "duration_ms": round((time.monotonic() - started) * 1000)}


@app.post("/api/diagnostics/codec-compare")
async def diag_codec_compare(test: PlaybackTest):
    """Probe live main and a historical main-track window without using the codec cache."""
    c = channel(test.channel_id)
    if not c:
        raise HTTPException(404, "Channel not found")
    live = stream_url(host=settings.nvr_host, port=settings.rtsp_port,
                      username=settings.nvr_username, password=settings.nvr_password,
                      track=c.main_track, path_template=settings.live_rtsp_path_template,
                      channel=c.nvr_channel, stream="main")
    historical = diagnostic_request(test)
    live_result = await codec_probe_result(live.url)
    historical_result = await codec_probe_result(historical.url)
    if live_result["status"] == "pass":
        db.store_camera_codec(c.id, c.main_track, live_result["codec"], live_result["codec_label"], live_result)
    result = {
        "status": "pass" if live_result["status"] == historical_result["status"] == "pass" else "fail",
        "camera": c.name, "channel_id": c.id, "nvr_channel": c.nvr_channel, "main_track": c.main_track,
        "live_main": live_result, "historical_main": historical_result,
        "same_codec": live_result.get("codec") == historical_result.get("codec")
                      if live_result["status"] == historical_result["status"] == "pass" else None,
        "note": "Live and historical recordings can legitimately differ after an NVR codec setting changes.",
    }
    db.store_diagnostic(f"codec_compare_channel_{c.id}", result)
    log.info("Codec comparison channel=%s live=%s historical=%s", c.id,
             live_result.get("codec_label", live_result["status"]),
             historical_result.get("codec_label", historical_result["status"]))
    return result


@app.post("/api/diagnostics/motion-history")
async def diag_history(test: HistoryTest):
    c = channel(test.channel_id)
    if not c or not c.motion_entity:
        raise HTTPException(409, "The selected channel has no motion entity mapping")
    states = await ha.history(c.motion_entity, test.hours)
    transitions = [{"state": x.get("state"), "time": x.get("last_changed") or x.get("last_updated")}
                   for x in states if x.get("state") in {"on", "off"}]
    pairs, opened = [], None
    for item in transitions:
        if item["state"] == "on" and opened is None:
            opened = item["time"]
        elif item["state"] == "off" and opened:
            pairs.append({"start": opened, "end": item["time"]})
            if test.import_events:
                db.transition(c.id, c.motion_entity, "off", "on", opened, {}, settings.pre_roll_seconds,
                              settings.post_roll_seconds, settings.timestamp_mode,
                              c.timestamp_offset_minutes or settings.manual_offset_minutes, settings.merge_gap_seconds)
                db.transition(c.id, c.motion_entity, "on", "off", item["time"], {}, settings.pre_roll_seconds,
                              settings.post_roll_seconds, settings.timestamp_mode,
                              c.timestamp_offset_minutes or settings.manual_offset_minutes, settings.merge_gap_seconds)
            opened = None
    result = {"status": "pass", "dry_run": not test.import_events, "transitions": transitions, "pairs": pairs}
    db.store_diagnostic("motion_history", result)
    return result


@app.post("/api/diagnostics/ha-thumbnail")
async def diag_ha_thumbnail(test: PlaybackTest):
    c = channel(test.channel_id)
    if not c or not c.camera_entity:
        raise HTTPException(409, "The selected channel has no camera entity mapping")
    started = time.monotonic(); content, mime = await ha.snapshot(c.camera_entity)
    name = f"diag_ha_{c.id}.jpg"; temp = media.tmp / f"{name}.tmp"; final = media.thumbs / name
    temp.write_bytes(content)
    with Image.open(temp) as image:
        width, height = image.size
        image.verify()
    temp.replace(final)
    return {"status": "pass", "mime_type": mime, "bytes": len(content), "width": width, "height": height,
            "duration_ms": round((time.monotonic()-started)*1000), "image_url": f"api/diagnostics/media/{name}"}


def diagnostic_request(test: PlaybackTest, mode: str | None = None):
    c = channel(test.channel_id)
    if not c:
        raise HTTPException(404, "Channel not found")
    return playback_url(host=settings.nvr_host, port=settings.rtsp_port, username=settings.nvr_username,
                        password=settings.nvr_password, track=c.main_track,
                        start=test.start, end=test.start + timedelta(seconds=test.duration_seconds),
                        mode=TimestampMode(mode or test.mode or settings.timestamp_mode), nvr_timezone=settings.nvr_timezone,
                        offset_minutes=test.offset_minutes if test.offset_minutes is not None else settings.manual_offset_minutes,
                        max_seconds=30, path_template=settings.playback_rtsp_path_template,
                        channel=c.nvr_channel, stream="main")


@app.post("/api/diagnostics/historical-thumbnail")
async def diag_historical_thumbnail(test: PlaybackTest):
    req = diagnostic_request(test)
    started = time.monotonic()
    try:
        c = channel(test.channel_id)
        name = await media.thumbnail(f"diag_nvr_{test.channel_id}", req.url, diagnostic=True,
                                     channel_id=test.channel_id, track=c.main_track if c else None)
        result = {"status": "pass", "duration_ms": round((time.monotonic()-started)*1000),
                  "redacted_url": req.redacted_url, "playback_stream": "main",
                  "image_url": f"api/diagnostics/media/{name}"}
    except Exception as exc:
        detail = redact(exc, (settings.nvr_username, settings.nvr_password))
        result = {"status": "fail", "duration_ms": round((time.monotonic()-started)*1000),
                  "redacted_url": req.redacted_url, "playback_stream": "main", "detail": detail}
        db.store_diagnostic("historical_thumbnail", result)
        raise HTTPException(502, detail) from None
    db.store_diagnostic("historical_thumbnail", result)
    return result


@app.post("/api/diagnostics/historical-video")
async def diag_historical_video(test: PlaybackTest):
    req = diagnostic_request(test); diagnostic_id = f"diag_video_{test.channel_id}"
    c = channel(test.channel_id)
    try:
        await media.clip(diagnostic_id, req.url, test.duration_seconds, channel_id=test.channel_id,
                         track=c.main_track if c else None, raise_errors=True)
    except Exception as exc:
        raise HTTPException(502, redact(exc, (settings.nvr_username, settings.nvr_password))) from None
    path = media.videos / f"{diagnostic_id}.mp4"
    if not path.exists():
        raise HTTPException(502, "Historical video generation failed; inspect sanitised add-on logs")
    return {"status": "pass", "redacted_url": req.redacted_url, "bytes": path.stat().st_size,
            "video_url": f"api/diagnostics/media/{path.name}"}


@app.post("/api/diagnostics/calibration")
async def diag_calibration(test: PlaybackTest):
    attempts = []
    for mode in ("utc", "nvr_local", "manual_offset"):
        req = diagnostic_request(test, mode)
        try:
            probe = await media.probe(req.url)
            attempts.append({"mode": mode, "status": "pass", "redacted_url": req.redacted_url,
                             "playback_start": req.playback_start, "playback_end": req.playback_end, "probe": probe})
        except Exception as exc:
            attempts.append({"mode": mode, "status": "fail", "redacted_url": req.redacted_url,
                             "playback_start": req.playback_start, "playback_end": req.playback_end,
                             "detail": redact(exc, (settings.nvr_username, settings.nvr_password))})
    result = {"status": "pass" if any(x["status"] == "pass" for x in attempts) else "fail", "attempts": attempts}
    db.store_diagnostic("calibration", result)
    return result


@app.get("/api/diagnostics/media/{name}")
async def diag_media(name: str):
    safe_name(Path(name).stem)
    suffix = Path(name).suffix.lower()
    if suffix == ".jpg":
        path, mime = media.thumbs / name, "image/jpeg"
    elif suffix == ".mp4":
        path, mime = media.videos / name, "video/mp4"
    else:
        raise HTTPException(404, "Diagnostic media not found")
    if not path.is_file() or not path.name.startswith("diag_"):
        raise HTTPException(404, "Diagnostic media not found")
    return FileResponse(path, media_type=mime, headers={"Cache-Control": "no-store", "Accept-Ranges": "bytes"})


@app.get("/api/diagnostics/runtime")
async def diagnostic_runtime():
    return {"generated_at": datetime.now(timezone.utc), "tasks": task_tracker.snapshot(),
            "logs": runtime_logs.snapshot()}


@app.get("/api/diagnostics/thumbnail-refresh")
async def thumbnail_refresh_status():
    state = media.health()
    return {"paused": state["background_thumbnail_user_paused"],
            "active": state["background_thumbnail_busy"]}


@app.put("/api/diagnostics/thumbnail-refresh")
async def set_thumbnail_refresh(paused: bool = Query(...)):
    media.set_background_thumbnail_paused(paused)
    return {"paused": paused, "active": media.health()["background_thumbnail_busy"],
            "note": "The manual pause lasts until resumed or the add-on restarts."}


@app.delete("/api/diagnostics/runtime/logs")
async def truncate_runtime_logs():
    runtime_logs.truncate()
    return {"ok": True, "scope": "sanitised_in_memory_log_view"}


async def current_storage():
    report = await asyncio.to_thread(
        storage_report, system_root=Path(__file__).resolve().parents[1], data_root=settings.data_dir,
        thumbnails=media.thumbs, videos=media.videos, temporary=media.tmp, database=db.path,
        cache_limit_mb=settings.max_cache_mb,
    )
    return {"generated_at": datetime.now(timezone.utc), **report}


@app.get("/api/diagnostics/storage")
async def diagnostic_storage():
    return await current_storage()


@app.get("/api/diagnostics/cpu")
async def diagnostic_cpu():
    return {"generated_at": datetime.now(timezone.utc), **await asyncio.to_thread(cpu_report)}


@app.get("/api/diagnostics/report")
async def report():
    return {"version": "0.1.25", "generated_at": datetime.now(timezone.utc), "configuration": settings.safe_summary(),
            "channels": [{**c.model_dump(), "motion_entity": c.motion_entity, "camera_entity": c.camera_entity} for c in settings.channels()],
            "health": media.health(), "home_assistant_last_connected": ha.last_connected,
            "runtime": {"tasks": task_tracker.snapshot(), "logs": runtime_logs.snapshot()},
            "storage": await current_storage(), "cpu": await diagnostic_cpu(), "test_results": db.diagnostics()}
