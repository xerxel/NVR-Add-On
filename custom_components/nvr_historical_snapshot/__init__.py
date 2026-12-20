"""Home Assistant action for saving a recorded frame from CCTV Event Timeline."""

from datetime import datetime, timedelta, timezone
from math import isfinite
from pathlib import Path
from re import fullmatch
from tempfile import NamedTemporaryFile
from zoneinfo import ZoneInfo

import voluptuous as vol
from aiohttp import ClientError, ClientTimeout
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession

DOMAIN = "nvr_historical_snapshot"
ACTION = "take_snapshot"
OFFSET_FIELDS = ("hours", "minutes", "seconds", "frames")
MAX_JPEG_BYTES = 10_000_000

CONFIG_SCHEMA = vol.Schema(
    {DOMAIN: {vol.Required("url"): cv.url, vol.Required("token"): vol.Match(r"^[A-Za-z0-9_-]{32,}$")}},
    extra=vol.ALLOW_EXTRA,
)


def _whole_number(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0 and value % 1 == 0:
        return int(value)
    raise vol.Invalid("Expected a non-negative whole number")


ACTION_SCHEMA = vol.Schema({
    vol.Required("channel"): vol.All(_whole_number, vol.Range(min=1, max=8)),
    vol.Required("filename"): cv.string,
    vol.Optional("timestamp"): cv.string,
    **{vol.Optional(field): _whole_number for field in OFFSET_FIELDS},
    vol.Optional("frame_rate"): vol.Coerce(float),
    vol.Optional("upload", default=False): cv.boolean,
})


def _timestamp(data, time_zone: ZoneInfo, now: datetime) -> datetime:
    if "timestamp" in data:
        if any(field in data for field in (*OFFSET_FIELDS, "frame_rate")):
            raise HomeAssistantError("Use either a timestamp or a time offset")
        try:
            value = data["timestamp"]
            if len(value) < 16 or value[10] not in "T ":
                raise ValueError("Date and time are both required")
            requested = datetime.fromisoformat(value)
        except ValueError as exc:
            raise HomeAssistantError("Enter an ISO date and time") from exc
        if requested.tzinfo is not None:
            return requested.astimezone(timezone.utc)
        candidates = set()
        for fold in (0, 1):
            utc = requested.replace(tzinfo=time_zone, fold=fold).astimezone(timezone.utc)
            if utc.astimezone(time_zone).replace(tzinfo=None) == requested:
                candidates.add(utc)
        if len(candidates) != 1:
            raise HomeAssistantError("For this local time, include an explicit UTC offset in the timestamp")
        return candidates.pop()

    if not any(field in data for field in OFFSET_FIELDS):
        raise HomeAssistantError("Enter a timestamp or at least one time offset field")
    hours, minutes, seconds, frames = (data.get(field, 0) for field in OFFSET_FIELDS)
    rate = data.get("frame_rate", 0)
    if frames and (not isfinite(rate) or rate <= 0):
        raise HomeAssistantError("Enter the recording's frame rate when using a frame offset")
    try:
        return now - timedelta(hours=hours, minutes=minutes, seconds=seconds + (frames / rate if frames else 0))
    except OverflowError as exc:
        raise HomeAssistantError("The time offset is too large") from exc


def _snapshot_path(www: Path, filename: str) -> Path:
    path = Path(filename)
    if (path.parent not in {Path("."), www}
            or not fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*\.(?i:jpe?g)", path.name)):
        raise HomeAssistantError("Enter a JPG or JPEG filename directly inside /config/www")
    return www / path.name


def _save_snapshot(path: Path, jpeg: bytes) -> None:
    path.parent.mkdir(exist_ok=True)
    if path.parent.is_symlink():
        raise OSError("The www directory must not be a symlink")
    temp_path = None
    try:
        with NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as temporary:
            temp_path = Path(temporary.name)
            temporary.write(jpeg)
        temp_path.replace(path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register the action in Home Assistant's automation editor."""
    settings = config[DOMAIN]
    snapshots_url = f"{settings['url'].rstrip('/')}/api/snapshots"
    headers = {"Authorization": f"Bearer {settings['token']}"}
    session = async_get_clientsession(hass)
    www = Path(hass.config.path("www"))

    async def take_snapshot(call: ServiceCall) -> None:
        now = datetime.now(timezone.utc)
        target = _timestamp(call.data, ZoneInfo(hass.config.time_zone), now)
        if target > now:
            raise HomeAssistantError("The snapshot time must be in the past")
        path = _snapshot_path(www, call.data["filename"])

        try:
            async with session.post(
                f"{snapshots_url}/historical", headers=headers, allow_redirects=False, timeout=ClientTimeout(total=45),
                json={"channel_id": call.data["channel"], "timestamp": target.isoformat()},
            ) as response:
                if response.status == 401:
                    raise HomeAssistantError("The snapshot API token does not match the add-on settings")
                if response.status == 404:
                    raise HomeAssistantError("Enable the snapshot API and check the channel mapping")
                if response.status == 502:
                    raise HomeAssistantError("The NVR could not supply that recorded frame. Try a known recorded time or a longer offset")
                if response.status == 504:
                    raise HomeAssistantError("The NVR snapshot did not finish in time")
                if response.status != 200 or response.content_type != "image/jpeg":
                    raise HomeAssistantError(f"The add-on could not supply a JPEG for that time (HTTP {response.status})")
                jpeg = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    jpeg.extend(chunk)
                    if len(jpeg) > MAX_JPEG_BYTES:
                        raise HomeAssistantError("The historical snapshot is too large")
        except (ClientError, TimeoutError) as exc:
            raise HomeAssistantError("Could not reach the add-on or retrieve the historical snapshot in time") from exc

        if not (4 < len(jpeg) and jpeg.startswith(b"\xff\xd8") and jpeg.endswith(b"\xff\xd9")):
            raise HomeAssistantError("The add-on returned an incomplete JPEG")
        image = bytes(jpeg)
        try:
            await hass.async_add_executor_job(_save_snapshot, path, image)
        except OSError as exc:
            raise HomeAssistantError(f"Could not save the historical snapshot to {path.name}") from exc

        if call.data["upload"]:
            try:
                async with session.post(
                    f"{snapshots_url}/upload", headers={**headers, "Content-Type": "image/jpeg"}, data=image,
                    allow_redirects=False, timeout=ClientTimeout(total=20),
                ) as response:
                    if response.status == 409:
                        raise HomeAssistantError("Snapshot saved. Set a valid HTTPS snapshot upload URL in the add-on settings")
                    if response.status != 204:
                        raise HomeAssistantError(f"Snapshot saved, but the upload failed (HTTP {response.status}). Check the add-on log")
            except (ClientError, TimeoutError) as exc:
                raise HomeAssistantError("Snapshot saved, but the upload request could not complete") from exc

    hass.services.async_register(DOMAIN, ACTION, take_snapshot, schema=ACTION_SCHEMA)
    return True
