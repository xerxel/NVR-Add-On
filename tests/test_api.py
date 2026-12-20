import asyncio
from datetime import datetime, timedelta, timezone
from secrets import token_urlsafe
from types import SimpleNamespace

import app.main as main
import httpx
import pytest
from app.main import app, db, diagnostic_request, event_playback
from app.media import MediaError
from app.models import PlaybackTest
from fastapi.testclient import TestClient


def test_health_and_secret_free_config():
    with TestClient(app) as client:
        health = client.get("/api/health")
        assert health.status_code == 200
        text = client.get("/api/config").text
        assert "fixture-password" not in text and "fixture-user" not in text


def test_api_validation_and_cross_origin():
    with TestClient(app) as client:
        assert client.get("/api/events", params={"date": "bad"}).status_code == 422
        assert client.put("/api/channels", json={}, headers={"sec-fetch-site": "cross-site"}).status_code == 403


def test_snapshot_upload_posts_raw_jpeg_with_configured_token(monkeypatch):
    internal_token = token_urlsafe(32)
    upload_token = token_urlsafe(32)
    endpoint = "https://uploads.example.test/snapshots"
    monkeypatch.setattr(main.settings, "snapshot_api_token", internal_token)
    monkeypatch.setattr(main.settings, "snapshot_upload_url", endpoint)
    monkeypatch.setattr(main.settings, "snapshot_upload_token", upload_token)
    jpeg = b"\xff\xd8test snapshot\xff\xd9"
    requests = []
    status = 201

    def upload(request):
        requests.append(request)
        return httpx.Response(status, headers={"Location": "https://other.example.test/redirect"}, text=upload_token)

    original_client = httpx.AsyncClient
    monkeypatch.setattr(main.httpx, "AsyncClient", lambda **kw: original_client(transport=httpx.MockTransport(upload), **kw))
    client = TestClient(app)
    path = "/api/snapshots/upload"
    content_type = {"Content-Type": "image/jpeg"}
    assert client.post(path, content=jpeg, headers=content_type).status_code == 401
    headers = {**content_type, "Authorization": f"Bearer {internal_token}"}
    assert client.post(path, content=jpeg, headers=headers).status_code == 204
    sent, = requests
    assert (sent.method, str(sent.url), sent.content) == ("POST", endpoint, jpeg)
    assert sent.headers["Content-Type"] == "image/jpeg"
    assert sent.headers["Authorization"] == f"Bearer {upload_token}"

    status = 307
    failure = client.post(path, content=jpeg, headers=headers)
    assert failure.status_code == 502
    assert "307" in failure.text
    assert upload_token not in failure.text
    assert len(requests) == 2


def test_snapshot_upload_checks_configuration_and_jpeg_before_sending(monkeypatch):
    token = token_urlsafe(32)
    monkeypatch.setattr(main.settings, "snapshot_api_token", token)
    jpeg = b"\xff\xd8test snapshot\xff\xd9"
    client = TestClient(app)
    path = "/api/snapshots/upload"
    headers = {"Content-Type": "image/jpeg", "Authorization": f"Bearer {token}"}

    for destination in ("", "http://uploads.example.test/snapshots"):
        monkeypatch.setattr(main.settings, "snapshot_upload_url", destination)
        assert client.post(path, content=jpeg, headers=headers).status_code == 409
    monkeypatch.setattr(main.settings, "snapshot_upload_url", "https://uploads.example.test/snapshots")
    assert client.post(path, content=jpeg, headers={**headers, "Content-Type": "text/plain"}).status_code == 415
    assert client.post(path, content=b"incomplete image", headers=headers).status_code == 422
    monkeypatch.setattr(main, "MAX_SNAPSHOT_BYTES", 8)
    assert client.post(path, content=jpeg, headers=headers).status_code == 413


def test_historical_snapshot_requires_token_and_uses_mapped_track_and_fraction(monkeypatch):
    token = token_urlsafe(32)
    monkeypatch.setattr(main.settings, "snapshot_api_token", token)
    monkeypatch.setattr(main.settings, "timestamp_mode", "manual_offset")
    channel = main.settings.channels()[0].model_copy(update={"main_track": "901", "timestamp_offset_minutes": 60})
    monkeypatch.setattr(main, "channel", lambda channel_id: channel if channel_id == 1 else None)
    jpeg = b"\xff\xd8sample\xff\xd9"

    async def capture(url, fractional_seconds):
        assert "/Streaming/tracks/901?starttime=20260824T123400Z&endtime=20260824T123415Z" in url
        assert fractional_seconds == 0.92
        return jpeg

    monkeypatch.setattr(main.media, "historical_snapshot", capture)
    with TestClient(app) as client:
        body = {"channel_id": 1, "timestamp": "2026-08-24T12:34:00.920+01:00"}
        path = "/api/snapshots/historical"
        assert client.post(path, json=body).status_code == 401
        headers = {"Authorization": f"Bearer {token}"}
        response = client.post(path, json=body, headers=headers)
        assert response.status_code == 200
        assert response.content == jpeg
        assert response.headers["content-type"] == "image/jpeg"
        assert response.headers["cache-control"] == "no-store"
        assert client.post(path, json={**body, "channel_id": 2}, headers=headers).status_code == 404
        assert client.post(path, json={**body, "timestamp": "2026-08-24T12:34:00"}, headers=headers).status_code == 422


def test_recent_historical_snapshot_does_not_request_future_playback(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 20, 10, 14, 48, 120_000, tzinfo=tz)

    token = token_urlsafe(32)
    monkeypatch.setattr(main.settings, "snapshot_api_token", token)
    monkeypatch.setattr(main, "datetime", Clock)

    async def capture(url, fractional_seconds):
        assert "starttime=20261220T101447Z&endtime=20261220T101448Z" in url
        assert fractional_seconds == 0.92
        return b"\xff\xd8sample\xff\xd9"

    monkeypatch.setattr(main.media, "historical_snapshot", capture)
    with TestClient(app) as client:
        response = client.post("/api/snapshots/historical",
                               json={"channel_id": 2, "timestamp": "2026-12-20T10:14:47.920Z"},
                               headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200


def test_near_live_snapshot_retries_rtsp_400_without_shifting_the_frame(monkeypatch):
    class Clock(datetime):
        current = datetime.fromisoformat("2026-12-20T11:14:00.200Z")

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz)

    async def sleep(seconds):
        Clock.current += timedelta(seconds=seconds)

    token = token_urlsafe(32)
    monkeypatch.setattr(main.settings, "snapshot_api_token", token)
    monkeypatch.setattr(main, "datetime", Clock)
    monkeypatch.setattr(main, "asyncio", SimpleNamespace(sleep=sleep, timeout=asyncio.timeout))
    windows = []

    async def capture(url, fractional_seconds):
        assert fractional_seconds == 0.2
        windows.append(url.partition("?")[2])
        if len(windows) == 1:
            raise MediaError("Server returned 400 Bad Request")
        return b"\xff\xd8sample\xff\xd9"

    monkeypatch.setattr(main.media, "historical_snapshot", capture)
    client = TestClient(app)
    response = client.post("/api/snapshots/historical",
                           json={"channel_id": 1, "timestamp": "2026-12-20T11:13:55.200Z"},
                           headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    assert windows == [
        "starttime=20261220T111355Z&endtime=20261220T111400Z",
        "starttime=20261220T111355Z&endtime=20261220T111410Z",
    ]


@pytest.mark.asyncio
async def test_automatic_thumbnail_caps_post_roll_at_request_time(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 20, 10, 14, 48, 938_000, tzinfo=tz)

    row = {"id": "recent", "channel_id": 2, "started_at": "2026-12-20T10:14:27Z",
           "ended_at": "2026-12-20T10:14:40Z", "pre_roll": 5, "post_roll": 10,
           "timestamp_mode": "utc", "applied_offset": 0}
    monkeypatch.setattr(main, "datetime", Clock)
    monkeypatch.setattr(main.db, "event", lambda event_id: row)
    updates = {}
    monkeypatch.setattr(main.db, "update", lambda event_id, **fields: updates.update(fields))

    async def thumbnail(event_id, url, **kwargs):
        assert "/Streaming/tracks/201?starttime=20261220T101427Z&endtime=20261220T101448Z" in url
        return "recent.jpg"

    monkeypatch.setattr(main.media, "thumbnail", thumbnail)
    await main.final_thumbnail("recent", delay=0)
    assert updates["thumbnail_source"] == "nvr_historical"


def test_historical_snapshot_reports_missing_recording_without_credentials(monkeypatch):
    token = token_urlsafe(32)
    monkeypatch.setattr(main.settings, "snapshot_api_token", "")

    async def unavailable(url, fractional_seconds):
        raise MediaError(f"No recording for {url}")

    monkeypatch.setattr(main.media, "historical_snapshot", unavailable)
    with TestClient(app) as client:
        path = "/api/snapshots/historical"
        body = {"channel_id": 1, "timestamp": "2026-08-24T12:34:00Z"}
        headers = {"Authorization": f"Bearer {token}"}
        assert client.post(path, json=body, headers=headers).status_code == 404
        monkeypatch.setattr(main.settings, "snapshot_api_token", token)
        response = client.post(path, json=body, headers=headers)
        assert response.status_code == 502
        assert "fixture-password" not in response.text
        assert "rtsp://" not in response.text


def test_event_and_range_serving(tmp_path):
    event_id = db.transition(1, "binary_sensor.motion", "off", "on", datetime.now(timezone.utc).isoformat(), {}, 5, 10, "utc", 0, 5)
    db.transition(1, "binary_sensor.motion", "on", "off", datetime.now(timezone.utc).isoformat(), {}, 5, 10, "utc", 0, 5)
    media_dir = __import__("app.main", fromlist=["media"]).media.videos
    (media_dir / f"{event_id}.mp4").write_bytes(b"0123456789")
    db.update(event_id, video_status="ready", video_name=f"{event_id}.mp4", video_size=10)
    with TestClient(app) as client:
        r = client.get(f"/api/events/{event_id}/video", headers={"range": "bytes=2-5"})
        assert r.status_code == 206 and r.content == b"2345" and r.headers["accept-ranges"] == "bytes"


def test_ingress_relative_assets():
    with TestClient(app) as client:
        html = client.get("/diagnostics").text
        assert 'href="static/app.css"' in html and 'src="static/app.js"' in html
        assert 'id="live-updates"' in html and 'id="truncate-logs"' in html
        assert 'id="video-failure"' in html and 'id="failure-details"' in html
        assert 'id="resource-usage"' in html and 'id="storage-bar"' in html
        assert 'id="addon-cpu"' in html and 'id="system-cpu"' in html
        assert 'id="vlc-settings"' in html and 'id="open-vlc"' in html and 'id="rtsp-url"' in html
        assert 'id="proxy-url"' in html and 'id="copy-proxy"' in html
        assert 'id="clip-pre-roll"' in html and 'id="clip-post-roll"' in html
        assert 'id="pause-thumbnail-refresh"' in html
        script = client.get("/static/app.js").text
        style = client.get("/static/app.css").text
        assert "codec-pill" in script and "stream_url" in script and "generation_details" in script
        assert "api/diagnostics/storage" in script and "api/diagnostics/cpu" in script
        assert "api/vlc-credentials" in script and "credential_free_rtsp_url" in script
        assert "Direct VLC handoff requested" in script and "codec-compare" in html
        assert "cancelCurrentClip" in script and "pagehide" in script
        assert "'H.265':'h265'" in script and ".codec-pill.h265{background:#7b1f2b}" in style
        assert "grid-template-columns:repeat(auto-fill,minmax(250px,1fr))" in style
        assert "aspect-ratio:32/9" in style and "object-fit:cover" in style


def test_runtime_diagnostics_and_log_truncation_are_secret_free():
    with TestClient(app) as client:
        runtime = client.get("/api/diagnostics/runtime")
        assert runtime.status_code == 200
        assert set(runtime.json()) == {"generated_at", "tasks", "logs"}
        assert "fixture-password" not in runtime.text and "fixture-user" not in runtime.text
        truncated = client.delete("/api/diagnostics/runtime/logs")
        assert truncated.status_code == 200
        assert truncated.json() == {"ok": True, "scope": "sanitised_in_memory_log_view"}


def test_thumbnail_refresh_can_be_paused_and_resumed():
    with TestClient(app) as client:
        paused = client.put("/api/diagnostics/thumbnail-refresh?paused=true")
        status = client.get("/api/diagnostics/thumbnail-refresh")
        resumed = client.put("/api/diagnostics/thumbnail-refresh?paused=false")

    assert paused.status_code == 200 and paused.json()["paused"] is True
    assert status.json()["paused"] is True
    assert resumed.status_code == 200 and resumed.json()["paused"] is False


def test_codec_compare_bypasses_cache_and_compares_live_with_historical(monkeypatch):
    async def fake_probe(url):
        codec = "h264" if "/Streaming/channels/" in url else "hevc"
        return {"streams": [{"codec_type": "video", "codec_name": codec, "profile": "Main",
                              "width": 1920, "height": 1080, "r_frame_rate": "25/1"}]}

    monkeypatch.setattr(main.media, "probe", fake_probe)
    body = {"channel_id": 7, "start": "2026-08-24T12:34:00Z", "duration_seconds": 15,
            "mode": "utc", "stream": "main"}
    with TestClient(app) as client:
        response = client.post("/api/diagnostics/codec-compare", json=body)

    result = response.json()
    assert response.status_code == 200
    assert result["live_main"]["codec_label"] == "H.264"
    assert result["historical_main"]["codec_label"] == "H.265"
    assert result["same_codec"] is False


def test_storage_and_cpu_diagnostics_are_bounded_and_path_free():
    with TestClient(app) as client:
        storage = client.get("/api/diagnostics/storage")
        cpu = client.get("/api/diagnostics/cpu")

    assert storage.status_code == 200
    assert set(storage.json()) == {"generated_at", "total_bytes", "cache_limit_bytes", "categories", "filesystem"}
    assert {item["key"] for item in storage.json()["categories"]} == {
        "system", "thumbnails", "videos", "database", "logs", "temporary", "other",
    }
    assert "path" not in storage.text.lower()
    assert cpu.status_code == 200
    assert 0 <= cpu.json()["addon_percent"] <= 100
    if cpu.json()["system_percent"] is not None:
        assert 0 <= cpu.json()["system_percent"] <= 100


def test_timeline_date_uses_london_local_day():
    db.transition(8, "binary_sensor.local_day_test", "off", "on", "2026-08-23T23:30:00Z", {}, 5, 10, "utc", 0, 5)
    db.transition(8, "binary_sensor.local_day_test", "on", "off", "2026-08-23T23:31:00Z", {}, 5, 10, "utc", 0, 5)
    with TestClient(app) as client:
        result = client.get("/api/events", params={"date": "2026-08-24", "channel_id": 8}).json()
    assert "2026-08-23T23:30:00+00:00" in {item["started_at"] for item in result["items"]}


def test_historical_diagnostics_force_main_track_when_sub_requested():
    test = PlaybackTest(channel_id=1, start=datetime(2026, 8, 22, 7, 23, tzinfo=timezone.utc),
                        duration_seconds=15, stream="sub")
    request = diagnostic_request(test)
    assert "/Streaming/tracks/101?" in request.redacted_url
    assert "/Streaming/tracks/102?" not in request.redacted_url

    with TestClient(app) as client:
        result = client.post("/api/diagnostics/playback-url", json=test.model_dump(mode="json")).json()
    assert "/Streaming/tracks/101?" in result["redacted_url"]
    assert result["playback_stream"] == "main"


def test_corrupt_event_range_gets_bounded_playback_fallback():
    request = event_playback({"id": "missing-test-event", "channel_id": 1,
                              "started_at": "2026-08-23T10:00:00+00:00",
                              "ended_at": "2026-08-23T09:59:00+00:00", "timestamp_mode": "utc",
                              "applied_offset": 0, "pre_roll": 5, "post_roll": 10})
    assert (request.end_utc - request.start_utc).total_seconds() == 45


def test_thumbnail_playback_can_omit_event_pre_roll():
    row = {"id": "thumbnail-no-preroll", "channel_id": 1,
           "started_at": "2026-08-23T10:00:00+00:00", "ended_at": "2026-08-23T10:00:20+00:00",
           "timestamp_mode": "utc", "applied_offset": 0, "pre_roll": 5, "post_roll": 10}

    normal = event_playback(row)
    thumbnail = event_playback(row, pre_roll=0)

    assert normal.playback_start == "20260823T095955Z"
    assert thumbnail.playback_start == "20260823T100000Z"


def test_clip_generation_uses_per_request_roll_without_changing_event(monkeypatch):
    started = datetime.now(timezone.utc)
    event_id = db.transition(2, "binary_sensor.clip_roll_test", "off", "on",
                             started.isoformat(), {}, 5, 10, "utc", 0, 5)
    db.transition(2, "binary_sensor.clip_roll_test", "on", "off",
                  (started + timedelta(seconds=20)).isoformat(), {}, 5, 10, "utc", 0, 5)
    captured = {}

    def fake_enqueue(identifier, url, duration, **kwargs):
        captured.update({"event_id": identifier, "url": url, "duration": duration, **kwargs})

    monkeypatch.setattr(main.media, "enqueue", fake_enqueue)
    with TestClient(app) as client:
        response = client.post(f"/api/events/{event_id}/generate", json={
            "pre_roll_seconds": 12, "post_roll_seconds": 45,
        })
        public = client.get(f"/api/events/{event_id}").json()

    result = response.json()
    assert response.status_code == 200
    assert result["pre_roll_seconds"] == 12 and result["post_roll_seconds"] == 45
    assert result["bounded_duration_seconds"] == 77
    assert f"starttime={(started - timedelta(seconds=12)).strftime('%Y%m%dT%H%M%SZ')}" in captured["url"]
    assert f"endtime={(started + timedelta(seconds=65)).strftime('%Y%m%dT%H%M%SZ')}" in captured["url"]
    assert public["pre_roll"] == 5 and public["post_roll"] == 10


def test_clip_generation_rejects_negative_per_request_roll():
    with TestClient(app) as client:
        response = client.post("/api/events/missing/generate", json={"pre_roll_seconds": -1})
    assert response.status_code == 422


async def no_background_work():
    return None


def test_save_mappings_queues_codec_validation(monkeypatch):
    monkeypatch.setattr(main, "reconcile", no_background_work)
    monkeypatch.setattr(main, "refresh_camera_codecs", no_background_work)
    channels = [item.model_dump(mode="json") for item in main.settings.channels()]

    with TestClient(app) as client:
        response = client.put("/api/channels", json={"channels": channels})

    assert response.status_code == 200
    assert response.json()["codec_validation_queued"] is True
