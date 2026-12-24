import asyncio
import base64
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
import fractions
import hashlib
import hmac
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import struct
import time
from urllib.parse import parse_qs, quote, urlparse

from aiohttp import ClientError, ClientSession, ClientTimeout, web
from aiortc import (
    MediaStreamTrack,
    RTCConfiguration,
    RTCIceServer,
    RTCPeerConnection,
    RTCSessionDescription,
)
from aiortc.mediastreams import MediaStreamError
try:
    from aiortc import RTCRtpSender
    import aiortc.codecs.h264 as _aiortc_h264
except Exception:
    RTCRtpSender = None  # type: ignore[assignment]
    _aiortc_h264 = None
from av import AudioFrame, AudioResampler, CodecContext, Packet, VideoFrame

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("px-bridge")

DEFAULT_CORS_ORIGINS = {"https://pxraid.com"}
MAX_BRIDGE_PACKET_BYTES = 16 * 1024 * 1024
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")

CHIAKI_BUTTON_CROSS = 1 << 0
CHIAKI_BUTTON_SHARE = 1 << 13
CHIAKI_BUTTON_TOUCHPAD = 1 << 14
CHIAKI_BUTTON_PS = 1 << 15

# Standard W3C Gamepad button index -> ChiakiControllerButton bitmask (controller.h)
GAMEPAD_BUTTON_MAP: tuple[tuple[int, int], ...] = (
    (0, CHIAKI_BUTTON_CROSS),     # Cross
    (1, 1 << 1),                  # Circle (Moon)
    (2, 1 << 2),                  # Square (Box)
    (3, 1 << 3),                  # Triangle (Pyramid)
    (4, 1 << 8),                  # L1
    (5, 1 << 9),                  # R1
    (8, CHIAKI_BUTTON_SHARE),     # Share (Create)
    (9, 1 << 12),                 # Options
    (10, 1 << 10),                # L3
    (11, 1 << 11),                # R3
    (12, 1 << 6),                 # D-Pad Up
    (13, 1 << 7),                 # D-Pad Down
    (14, 1 << 4),                 # D-Pad Left
    (15, 1 << 5),                 # D-Pad Right
    (16, CHIAKI_BUTTON_PS),       # PS (Home)
    (17, CHIAKI_BUTTON_TOUCHPAD), # Touchpad Click
)

QUALITY_PRESETS: dict[str, dict] = {
    "balanced": {
        "resolution": "720p",
        "width": 1280,
        "height": 720,
        "fps": 60,
        "chiaki_bitrate_kbps": 8000,
        "webrtc_min_bps": 2_500_000,
        "webrtc_target_bps": 3_800_000,
        "webrtc_max_bps": 4_500_000,
    },
    "high": {
        "resolution": "1080p",
        "width": 1920,
        "height": 1080,
        "fps": 60,
        "chiaki_bitrate_kbps": 12000,
        "webrtc_min_bps": 3_500_000,
        "webrtc_target_bps": 5_000_000,
        "webrtc_max_bps": 6_000_000,
    },
    "saver": {
        "resolution": "720p",
        "width": 1280,
        "height": 720,
        "fps": 30,
        "chiaki_bitrate_kbps": 5000,
        "webrtc_min_bps": 1_500_000,
        "webrtc_target_bps": 2_200_000,
        "webrtc_max_bps": 2_800_000,
    },
}


class SessionH264Encoder:
    """Isolated per-session libx264 encoder avoiding global aiortc.codecs.h264 state mutation."""

    def __init__(self, width: int, height: int, fps: int, min_bps: int, target_bps: int, max_bps: int) -> None:
        self.width = int(width)
        self.height = int(height)
        self.fps = max(1, int(fps))
        self.min_bps = max(300_000, int(min_bps))
        self.target_bps = max(self.min_bps, int(target_bps))
        self.max_bps = max(self.target_bps, int(max_bps))
        self._codec = None

    def _open_codec(self, width: int, height: int):
        target_kbps = max(300, int(self.target_bps // 1000))
        max_cap_kbps = max(target_kbps, int(self.max_bps // 1000))
        vbv_maxrate_kbps = min(max_cap_kbps, max(target_kbps, int(target_kbps * 1.1)))
        vbv_bufsize_kbps = max(200, int(vbv_maxrate_kbps * 0.35))

        codec = CodecContext.create("libx264", "w")
        codec.width = width
        codec.height = height
        codec.bit_rate = self.target_bps
        codec.bit_rate_tolerance = max(100_000, int(self.target_bps // 4))
        codec.pix_fmt = "yuv420p"
        codec.framerate = fractions.Fraction(self.fps, 1)
        codec.time_base = fractions.Fraction(1, 90000)
        codec.max_b_frames = 0
        codec.gop_size = self.fps * 2
        codec.thread_type = "SLICE"
        codec.options = {
            "profile": "baseline",
            "level": "42" if (width >= 1920 or self.fps > 30) else "31",
            "preset": os.getenv("WEBRTC_X264_PRESET", "ultrafast"),
            "tune": "zerolatency",
            "x264-params": (
                f"rc-lookahead=0:sync-lookahead=0:bframes=0:sliced-threads=1:"
                f"vbv-maxrate={vbv_maxrate_kbps}:vbv-bufsize={vbv_bufsize_kbps}:scenecut=0"
            ),
        }
        codec.open()
        return codec

    def encode_frame(self, frame: VideoFrame) -> list[Packet]:
        if self._codec is None or frame.width != self._codec.width or frame.height != self._codec.height:
            self._codec = self._open_codec(frame.width, frame.height)
        return list(self._codec.encode(frame))


PEER_CONNECTIONS: set[RTCPeerConnection] = set()
ACTIVE_BY_BOOKING: dict[str, "ActiveSession"] = {}
ACTIVE_BY_CONSOLE: dict[str, "ActiveSession"] = {}
CONSOLE_LOCKS: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
REVOKED_BOOKINGS: dict[str, float] = {}
REVOKED_CONSOLES: dict[str, float] = {}

PSN_CLIENT_ID = "ba495a24-818c-472b-b12d-ff231c1b5745"
PSN_CLIENT_SECRET = "mvaiZkRsAsI1IBkY"
PSN_TOKEN_URL = "https://auth.api.sonyentertainmentnetwork.com/2.0/oauth/token"
PSN_REDIRECT_URI = "https://remoteplay.dl.playstation.net/remoteplay/redirect"
PSN_SCOPE = (
    "psn:clientapp "
    "referenceDataService:countryConfig.read "
    "pushNotification:webSocket.desktop.connect "
    "sessionManager:remotePlaySession.system.update"
)
PSN_TOKEN_STATE_PATH = os.getenv("PSN_TOKEN_STATE_PATH", "/tmp/psn_token_state.json")
_PSN_TOKEN_LOCK = asyncio.Lock()

_SHARED_HTTP_SESSION: ClientSession | None = None


@dataclass
class ConsoleCredentials:
    psn_token: str = ""
    psn_account_id: str = ""
    psn_device_name: str = ""
    psn_device_uid: str = ""
    ps5_host: str = ""
    regist_key: str = ""
    wakeup_key: str = ""
    morning: str = ""
    source: str = "env"


def _resolve_web_dir() -> Path | None:
    here = Path(__file__).resolve().parent
    for candidate in (here / "web", here.parent / "web"):
        if candidate.is_dir() and (candidate / "index.html").is_file():
            return candidate
    return None


def _get_http_session(app: web.Application | None = None) -> tuple[ClientSession, bool]:
    if app is not None and isinstance(app.get("http"), ClientSession) and not app["http"].closed:
        return app["http"], False
    if _SHARED_HTTP_SESSION is not None and not _SHARED_HTTP_SESSION.closed:
        return _SHARED_HTTP_SESSION, False
    return ClientSession(timeout=ClientTimeout(total=15)), True


def _load_psn_token_state() -> dict:
    try:
        with open(PSN_TOKEN_STATE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_psn_token_state(state: dict) -> None:
    tmp_path = f"{PSN_TOKEN_STATE_PATH}.tmp.{os.getpid()}"
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f)
        os.replace(tmp_path, PSN_TOKEN_STATE_PATH)
    except Exception as exc:
        log.warning("failed to save PSN token state: %s", exc)
        try:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass


def _parse_expires_at(raw) -> float:
    if raw is None or raw == "":
        return 0.0
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val / 1000.0 if val > 1e12 else val
    s = str(raw).strip()
    if s.isdigit():
        val = float(s)
        return val / 1000.0 if val > 1e12 else val
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0.0


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _psn_basic_headers() -> dict[str, str]:
    auth_raw = f"{PSN_CLIENT_ID}:{PSN_CLIENT_SECRET}".encode("ascii")
    return {
        "Authorization": "Basic " + base64.b64encode(auth_raw).decode("ascii"),
        "Content-Type": "application/x-www-form-urlencoded",
    }


def _json_error(exc_cls: type[web.HTTPException], message: str) -> web.HTTPException:
    return exc_cls(text=json.dumps({"error": message}), content_type="application/json")


def _encode_psn_account_id(raw_user_id) -> str:
    try:
        uid = int(str(raw_user_id).strip())
    except (TypeError, ValueError) as exc:
        raise _json_error(web.HTTPBadGateway, "Invalid Sony user_id") from exc
    if uid < 0 or uid >= (1 << 64):
        raise _json_error(web.HTTPBadGateway, "Sony user_id out of range")
    return base64.b64encode(uid.to_bytes(8, "little")).decode("ascii")


def _validate_id(raw: str, name: str, *, require_uuid: bool = False) -> str:
    val = str(raw or "").strip()
    if not val:
        raise _json_error(web.HTTPBadRequest, f"Missing {name}")
    pattern = UUID_RE if require_uuid else SAFE_ID_RE
    if not pattern.match(val):
        raise _json_error(web.HTTPBadRequest, f"Invalid {name} format")
    return val


def _parse_bool_flag(raw, default: bool) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    if isinstance(raw, str):
        norm = raw.strip().lower()
        if norm in ("1", "true", "yes", "on"):
            return True
        if norm in ("0", "false", "no", "off"):
            return False
    return default


async def _read_json_dict(request: web.Request) -> dict:
    try:
        payload = await request.json()
    except Exception as exc:
        raise _json_error(web.HTTPBadRequest, "Invalid JSON body") from exc
    if not isinstance(payload, dict):
        raise _json_error(web.HTTPBadRequest, "Invalid JSON body")
    return payload


async def _sony_refresh_token(refresh_token: str, http: ClientSession | None = None) -> dict | None:
    form = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "scope": PSN_SCOPE,
        "redirect_uri": PSN_REDIRECT_URI,
    }
    own_http = http is None
    client = http or ClientSession(timeout=ClientTimeout(total=15))
    try:
        async with client.post(PSN_TOKEN_URL, headers=_psn_basic_headers(), data=form) as resp:
            if resp.status != 200:
                body = await resp.text()
                log.warning("PSN token refresh failed (%s): %s", resp.status, body[:300])
                return None
            return await resp.json()
    except Exception as exc:
        log.warning("PSN token refresh error: %s", exc)
        return None
    finally:
        if own_http:
            await client.close()


async def _sony_exchange_code(code: str, http: ClientSession | None = None) -> tuple[str, str, int, str]:
    headers = _psn_basic_headers()
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "scope": PSN_SCOPE,
        "redirect_uri": PSN_REDIRECT_URI,
    }
    own_http = http is None
    client = http or ClientSession(timeout=ClientTimeout(total=15))
    try:
        try:
            async with client.post(PSN_TOKEN_URL, headers=headers, data=form) as resp:
                if resp.status != 200:
                    body = await resp.text()
                    log.warning("Sony token exchange failed (%s): %s", resp.status, body[:300])
                    raise _json_error(web.HTTPBadRequest, f"Sony token exchange failed ({resp.status})")
                token_data = await resp.json()

            access_token = (token_data.get("access_token") or "").strip()
            refresh_token = (token_data.get("refresh_token") or "").strip()
            expires_in = int(token_data.get("expires_in") or 3600)
            if not access_token or not refresh_token:
                raise _json_error(web.HTTPBadRequest, "Missing access_token or refresh_token from Sony")

            auth_only = {"Authorization": headers["Authorization"]}
            async with client.get(f"{PSN_TOKEN_URL}/{quote(access_token, safe='')}", headers=auth_only) as resp:
                if resp.status != 200:
                    raise _json_error(web.HTTPBadRequest, f"Sony account lookup failed ({resp.status})")
                account_info = await resp.json()
        except web.HTTPException:
            raise
        except (ClientError, asyncio.TimeoutError, ValueError) as exc:
            log.warning("Sony OAuth exchange error: %s", exc)
            raise _json_error(web.HTTPBadGateway, "Sony OAuth request failed") from exc
    finally:
        if own_http:
            await client.close()

    user_id = account_info.get("user_id")
    if user_id is None:
        raise _json_error(web.HTTPBadRequest, "Sony user_id missing")

    psn_account_id = _encode_psn_account_id(user_id)
    return access_token, refresh_token, expires_in, psn_account_id


def _supabase_cfg() -> tuple[str, str]:
    url = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
    key = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    return url, key


def _is_supabase_configured() -> bool:
    sb_url, sb_key = _supabase_cfg()
    return bool(sb_url and sb_key)


def _supabase_headers(service_key: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    h = {
        "apikey": service_key,
        "Authorization": f"Bearer {service_key}",
        "Content-Type": "application/json",
    }
    if extra:
        h.update(extra)
    return h


def _require_supabase_cfg() -> tuple[str, str]:
    sb_url, sb_key = _supabase_cfg()
    if not sb_url or not sb_key:
        raise _json_error(web.HTTPInternalServerError, "Supabase is not configured")
    return sb_url, sb_key


def _extract_bearer_jwt(request: web.Request) -> str:
    auth_hdr = request.headers.get("Authorization", "")
    if not auth_hdr.startswith("Bearer "):
        raise _json_error(web.HTTPUnauthorized, "Missing Bearer token")
    user_jwt = auth_hdr[7:].strip()
    if not user_jwt:
        raise _json_error(web.HTTPUnauthorized, "Empty Bearer token")
    return user_jwt


def _get_stream_bridge_secret() -> str:
    return os.getenv("STREAM_BRIDGE_SECRET", "").strip()


def _b64url_decode(segment: str) -> bytes:
    padded = segment + "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def _reject_json_constant(token: str) -> None:
    raise ValueError(f"Invalid JSON numeric constant: {token}")


def _prune_revoked_maps(now: float) -> None:
    for mapping in (REVOKED_BOOKINGS, REVOKED_CONSOLES):
        expired = [key for key, exp in mapping.items() if exp <= now]
        for key in expired:
            mapping.pop(key, None)


def _is_booking_revoked(booking_id: str, now: float | None = None) -> bool:
    current = time.time() if now is None else now
    _prune_revoked_maps(current)
    exp = REVOKED_BOOKINGS.get(booking_id)
    return exp is not None and exp > current


def _is_console_revoked(console_id: str, now: float | None = None) -> bool:
    current = time.time() if now is None else now
    _prune_revoked_maps(current)
    exp = REVOKED_CONSOLES.get(console_id)
    return exp is not None and exp > current


def verify_stream_token(token: str, secret: str, now: float | None = None) -> dict:
    """Verify an HS256 booking-scoped stream JWT and return its claims."""
    if not secret:
        raise _json_error(web.HTTPUnauthorized, "Stream secret not configured")

    parts = token.split(".")
    if len(parts) != 3:
        raise _json_error(web.HTTPUnauthorized, "Invalid stream token format")
    hdr_b64, payload_b64, sig_b64 = parts

    try:
        signing_input = f"{hdr_b64}.{payload_b64}".encode("ascii")
        expected_sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
        actual_sig = _b64url_decode(sig_b64)
        if not hmac.compare_digest(actual_sig, expected_sig):
            raise _json_error(web.HTTPUnauthorized, "Invalid stream token signature")
        header = json.loads(_b64url_decode(hdr_b64).decode("utf-8"), parse_constant=_reject_json_constant)
        claims = json.loads(_b64url_decode(payload_b64).decode("utf-8"), parse_constant=_reject_json_constant)
    except web.HTTPException:
        raise
    except Exception:
        raise _json_error(web.HTTPUnauthorized, "Malformed stream token")

    if not isinstance(header, dict) or header.get("alg") != "HS256":
        raise _json_error(web.HTTPUnauthorized, "Unsupported stream token algorithm")
    if not isinstance(claims, dict):
        raise _json_error(web.HTTPUnauthorized, "Invalid stream token claims")

    for field_name in ("bookingId", "consoleId", "userId", "jti"):
        val = claims.get(field_name)
        if not isinstance(val, str) or not val.strip():
            raise _json_error(web.HTTPUnauthorized, f"Missing stream token claim: {field_name}")

    exp = claims.get("exp")
    if not isinstance(exp, (int, float)) or isinstance(exp, bool) or not math.isfinite(float(exp)):
        raise _json_error(web.HTTPUnauthorized, "Invalid stream token exp")

    current = time.time() if now is None else now
    if float(exp) <= current:
        raise _json_error(web.HTTPUnauthorized, "Stream token expired")

    if _is_booking_revoked(claims["bookingId"], current) or _is_console_revoked(claims["consoleId"], current):
        raise _json_error(web.HTTPUnauthorized, "Stream token revoked")

    return claims


async def _verify_supabase_user(http: ClientSession, sb_url: str, sb_key: str, user_jwt: str) -> str:
    anon_key = os.getenv("SUPABASE_ANON_KEY", "").strip() or sb_key
    user_headers = {"apikey": anon_key, "Authorization": f"Bearer {user_jwt}"}
    try:
        async with http.get(f"{sb_url}/auth/v1/user", headers=user_headers) as resp:
            if resp.status != 200:
                body = await resp.text()
                log.warning("Supabase /auth/v1/user failed (%s): %s", resp.status, body[:300])
                raise _json_error(
                    web.HTTPUnauthorized,
                    f"Invalid Supabase user token (status={resp.status})",
                )
            user_data = await resp.json()
    except web.HTTPException:
        raise
    except (ClientError, asyncio.TimeoutError, ValueError) as exc:
        log.warning("Supabase /auth/v1/user error: %s", exc)
        raise _json_error(web.HTTPBadGateway, "Supabase user verification failed") from exc
    user_id = str(user_data.get("id") or "").strip()
    if not user_id:
        raise _json_error(web.HTTPUnauthorized, "Supabase user id missing")
    return user_id


def _first_non_empty(*values) -> str:
    for val in values:
        s = str(val or "").strip()
        if s:
            return s
    return ""


async def resolve_console_credentials(
    console_id: str,
    http: ClientSession | None = None,
) -> ConsoleCredentials:
    """Resolve credentials for console_id from Supabase (with .env per-field fallback) or pure .env local fallback."""
    env_device_name = os.getenv("PSN_DEVICE_NAME", "").strip()
    env_device_uid = os.getenv("PSN_DEVICE_UID", "").strip()
    env_ps5_host = os.getenv("PS5_HOST", "").strip()
    env_regist_key = os.getenv("PS5_REGIST_KEY", "").strip()
    env_wakeup_key = os.getenv("PS5_WAKEUP_KEY", "").strip()
    env_morning = os.getenv("PS5_MORNING", "").strip()

    if not _is_supabase_configured():
        psn_account_id = os.getenv("PSN_ACCOUNT_ID", "").strip()
        psn_token = await ensure_psn_access_token(http=http) if psn_account_id else ""
        if psn_token and psn_account_id:
            return ConsoleCredentials(
                psn_token=psn_token,
                psn_account_id=psn_account_id,
                psn_device_name=env_device_name,
                psn_device_uid=env_device_uid,
                ps5_host=env_ps5_host,
                regist_key=env_regist_key,
                wakeup_key=env_wakeup_key,
                morning=env_morning,
                source="env-psn",
            )
        if env_ps5_host and env_regist_key:
            return ConsoleCredentials(
                ps5_host=env_ps5_host,
                regist_key=env_regist_key,
                wakeup_key=env_wakeup_key or env_regist_key,
                morning=env_morning,
                source="env-local",
            )
        raise _json_error(
            web.HTTPInternalServerError,
            "Supabase is not configured and no local .env PS5/PSN credentials are set",
        )

    sb_url, sb_key = _require_supabase_cfg()
    encoded_cid = quote(console_id, safe="")
    own_http = http is None
    client = http or ClientSession(timeout=ClientTimeout(total=15))
    try:
        q = f"{sb_url}/rest/v1/console_psn_tokens?console_id=eq.{encoded_cid}&select=*&limit=1"
        try:
            async with client.get(q, headers=_supabase_headers(sb_key)) as resp:
                if resp.status != 200:
                    raise _json_error(web.HTTPBadGateway, f"Supabase token lookup failed ({resp.status})")
                rows = await resp.json()
        except web.HTTPException:
            raise
        except (ClientError, asyncio.TimeoutError, ValueError) as exc:
            raise _json_error(web.HTTPBadGateway, "Supabase token lookup failed") from exc

        console_row: dict = {}
        try:
            cq = f"{sb_url}/rest/v1/consoles?id=eq.{encoded_cid}&select=*&limit=1"
            async with client.get(cq, headers=_supabase_headers(sb_key)) as cresp:
                if cresp.status == 200:
                    crows = await cresp.json()
                    if isinstance(crows, list) and crows:
                        console_row = crows[0] if isinstance(crows[0], dict) else {}
        except Exception as exc:
            log.debug("Optional consoles metadata lookup skipped: %s", exc)

        if not rows:
            raise _json_error(web.HTTPNotFound, "Console PSN tokens not found")

        row = rows[0] if isinstance(rows[0], dict) else {}
        access_token = (row.get("psn_access_token") or "").strip()
        refresh_token = (row.get("psn_refresh_token") or "").strip()
        account_id = (row.get("psn_account_id") or "").strip()
        expires_at = _parse_expires_at(row.get("expires_at"))

        if not account_id:
            raise _json_error(web.HTTPBadRequest, "Console psn_account_id missing")

        now = time.time()
        is_expired = (not access_token) or (expires_at > 0 and now >= expires_at)
        needs_refresh = (not access_token) or (expires_at == 0.0 and bool(refresh_token)) or (
            expires_at > 0 and now >= (expires_at - 120)
        )

        if needs_refresh:
            if not refresh_token:
                if is_expired:
                    raise _json_error(web.HTTPBadGateway, "PSN access token expired and no refresh token is stored")
            else:
                refreshed = await _sony_refresh_token(refresh_token, http=client)
                if not refreshed or not (refreshed.get("access_token") or "").strip():
                    if is_expired or not access_token:
                        raise _json_error(web.HTTPBadGateway, "Unable to refresh expired PSN access token")
                else:
                    access_token = refreshed["access_token"].strip()
                    new_refresh = (refreshed.get("refresh_token") or refresh_token).strip()
                    expires_in = int(refreshed.get("expires_in") or 3600)
                    patch_body = {
                        "psn_access_token": access_token,
                        "psn_refresh_token": new_refresh,
                        "expires_at": _iso_utc(time.time() + expires_in),
                    }
                    patch_url = f"{sb_url}/rest/v1/console_psn_tokens?console_id=eq.{encoded_cid}"
                    async with client.patch(
                        patch_url,
                        headers=_supabase_headers(sb_key, {"Prefer": "return=minimal"}),
                        json=patch_body,
                    ) as presp:
                        if presp.status >= 400:
                            log.error("Failed to persist refreshed PSN token in Supabase (%s)", presp.status)
                            if new_refresh != refresh_token:
                                raise _json_error(
                                    web.HTTPBadGateway,
                                    "Failed to persist rotated PSN refresh token",
                                )

        if not access_token:
            raise _json_error(web.HTTPBadGateway, "Unable to obtain valid PSN access token")

        return ConsoleCredentials(
            psn_token=access_token,
            psn_account_id=account_id,
            psn_device_name=_first_non_empty(
                row.get("psn_device_name"),
                console_row.get("psn_device_name"),
                env_device_name,
            ),
            psn_device_uid=_first_non_empty(
                row.get("device_uid"),
                row.get("psn_device_uid"),
                console_row.get("device_uid"),
                env_device_uid,
            ),
            ps5_host=_first_non_empty(console_row.get("host"), console_row.get("ps5_host"), env_ps5_host),
            regist_key=_first_non_empty(row.get("regist_key"), console_row.get("regist_key"), env_regist_key),
            wakeup_key=_first_non_empty(row.get("wakeup_key"), env_wakeup_key),
            morning=_first_non_empty(row.get("morning"), console_row.get("morning"), env_morning),
            source="supabase",
        )
    finally:
        if own_http:
            await client.close()


async def resolve_console_psn_credentials(console_id: str) -> tuple[str, str]:
    """Backward-compatible wrapper returning (psn_access_token, psn_account_id)."""
    creds = await resolve_console_credentials(console_id)
    return creds.psn_token, creds.psn_account_id


async def ensure_psn_access_token(http: ClientSession | None = None) -> str:
    """Return a valid PSN OAuth access token from state/.env, refreshing via PSN_REFRESH_TOKEN when needed."""
    async with _PSN_TOKEN_LOCK:
        state = _load_psn_token_state()
        access_token = (state.get("access_token") or os.getenv("PSN_OAUTH_TOKEN", "")).strip()
        refresh_token = (state.get("refresh_token") or os.getenv("PSN_REFRESH_TOKEN", "")).strip()
        expires_at = float(state.get("expires_at") or 0.0)

        now = time.time()
        is_expired = (not access_token) or (expires_at > 0 and now >= expires_at)
        needs_refresh = (not access_token) or (bool(refresh_token) and now >= (expires_at - 120))
        if not needs_refresh:
            return access_token

        if not refresh_token:
            return "" if is_expired else access_token

        data = await _sony_refresh_token(refresh_token, http=http)
        if not data:
            return "" if is_expired else access_token

        new_access = (data.get("access_token") or "").strip()
        if not new_access:
            return "" if is_expired else access_token

        new_refresh = (data.get("refresh_token") or refresh_token).strip()
        expires_in = int(data.get("expires_in") or 3600)
        new_state = {
            "access_token": new_access,
            "refresh_token": new_refresh,
            "expires_at": time.time() + expires_in,
        }
        _save_psn_token_state(new_state)
        log.info("PSN OAuth access token refreshed (expires_in=%ss)", expires_in)
        return new_access


def get_allowed_origins() -> set[str]:
    raw = os.getenv("ALLOWED_ORIGINS", "")
    extra = {o.strip().rstrip("/") for o in raw.split(",") if o.strip()}
    return DEFAULT_CORS_ORIGINS | extra


def build_ice_servers(token_exp: float | None = None, user_id: str = "") -> list[dict]:
    servers: list[dict] = [{"urls": ["stun:stun.l.google.com:19302"]}]
    turn_secret = os.getenv("TURN_SECRET", "").strip()

    if turn_secret:
        now = int(time.time())
        remaining = max(1, int(token_exp - now)) if token_exp is not None else 3600
        ttl = min(3600, remaining)
        expiry = now + ttl
        username = f"{expiry}:{user_id}" if user_id else str(expiry)
        credential = base64.b64encode(
            hmac.new(turn_secret.encode("utf-8"), username.encode("utf-8"), hashlib.sha1).digest()
        ).decode("ascii")
    else:
        username = os.getenv("TURN_USERNAME", "").strip()
        credential = os.getenv("TURN_CREDENTIAL", "").strip()
        if username == "change_me" or credential == "change_me":
            username = ""
            credential = ""

    for key in ("TURN_URL", "TURNS_URL"):
        url = os.getenv(key, "").strip()
        if not url:
            continue
        entry: dict = {"urls": [url]}
        if username:
            entry["username"] = username
        if credential:
            entry["credential"] = credential
        servers.append(entry)

    return servers


def to_rtc_ice_servers(raw_servers: list[dict]) -> list[RTCIceServer]:
    return [
        RTCIceServer(
            urls=s["urls"],
            username=s.get("username"),
            credential=s.get("credential"),
        )
        for s in raw_servers
    ]


def _push_latest(queue: asyncio.Queue, item) -> bool:
    """Enqueue item after dropping oldest entry when full; returns True if an existing item was evicted."""
    evicted = False
    if queue.full():
        try:
            queue.get_nowait()
            evicted = True
        except asyncio.QueueEmpty:
            pass
    try:
        queue.put_nowait(item)
    except asyncio.QueueFull:
        pass
    return evicted


def _finite_float(val, default: float = 0.0) -> float:
    if isinstance(val, bool) or val is None:
        return default
    try:
        f = float(val)
    except (TypeError, ValueError):
        return default
    return f if math.isfinite(f) else default


def _clamp_i16(val: float) -> int:
    f = _finite_float(val, 0.0)
    scaled = int(round(max(-1.0, min(1.0, f)) * 32767))
    return max(-32767, min(32767, scaled))


def _clamp_u8(val: float) -> int:
    f = _finite_float(val, 0.0)
    scaled = int(round(max(0.0, min(1.0, f)) * 255))
    return max(0, min(255, scaled))


def resolve_quality_preset(raw: str | None) -> tuple[str, dict]:
    key = str(raw or "balanced").strip().lower()
    if key not in QUALITY_PRESETS:
        key = "balanced"
    return key, QUALITY_PRESETS[key]


def _prefer_h264_codec(pc: RTCPeerConnection) -> None:
    if RTCRtpSender is None:
        return
    try:
        caps = RTCRtpSender.getCapabilities("video")
        codecs = getattr(caps, "codecs", None) or []
        h264 = [c for c in codecs if getattr(c, "mimeType", "").lower() == "video/h264"]
        if not h264:
            return
        others = [c for c in codecs if getattr(c, "mimeType", "").lower() != "video/h264"]
        for transceiver in pc.getTransceivers():
            if getattr(transceiver, "kind", None) == "video" and hasattr(transceiver, "setCodecPreferences"):
                transceiver.setCodecPreferences(h264 + others)
    except Exception:
        pass


def _h264_pack_supported() -> bool:
    encoder_cls = getattr(_aiortc_h264, "H264Encoder", None) if _aiortc_h264 is not None else None
    return encoder_cls is not None and callable(getattr(encoder_cls, "pack", None))


def _is_h264_passthrough_enabled(chiaki_codec: str) -> bool:
    if chiaki_codec != "h264":
        return False
    raw = os.getenv("H264_PASSTHROUGH", "1").strip().lower()
    if raw in ("0", "false", "no", "off"):
        return False
    return _h264_pack_supported()


def _sdp_negotiated_h264(sdp: str) -> bool:
    in_video = False
    primary_pt: str | None = None
    h264_pts: set[str] = set()
    for line in sdp.splitlines():
        if line.startswith("m=video "):
            in_video = True
            parts = line.split()
            primary_pt = parts[3] if len(parts) > 3 else None
            continue
        if line.startswith("m="):
            if in_video:
                break
            continue
        if in_video:
            m = re.match(r"^a=rtpmap:(\d+)\s+H264/", line, re.IGNORECASE)
            if m:
                h264_pts.add(m.group(1))
    return primary_pt is not None and primary_pt in h264_pts


def _split_annexb_nalus(data: bytes) -> list[bytes]:
    """Split an Annex-B H.264 byte stream into individual NAL units (without start codes)."""
    nalus: list[bytes] = []
    n = len(data)
    i = 0
    start = -1
    while i < n:
        pos = data.find(b"\x00\x00\x01", i)
        if pos == -1:
            break
        sc_start = pos - 1 if (pos > 0 and data[pos - 1] == 0) else pos
        while sc_start > max(0, start) and data[sc_start - 1] == 0:
            sc_start -= 1
        if start != -1 and sc_start > start:
            nalu = data[start:sc_start]
            if nalu:
                nalus.append(nalu)
        start = pos + 3
        i = start
    if start != -1 and start < n:
        nalu = data[start:]
        if nalu:
            nalus.append(nalu)
    return nalus


def _inject_sdp_video_bitrate(sdp: str, min_bps: int, target_bps: int, max_bps: int) -> str:
    """Inject RFC 4566-ordered b=AS: (before a= attributes) and x-google bitrate params on H.264 fmtp."""
    min_kbps = max(100, min_bps // 1000)
    start_kbps = max(min_kbps, target_bps // 1000)
    max_kbps = max(start_kbps, max_bps // 1000)
    lines = sdp.splitlines()

    # Collect H.264 payload types across the m=video section first.
    h264_pts: set[str] = set()
    in_video = False
    for line in lines:
        if line.startswith("m=video "):
            in_video = True
            continue
        if line.startswith("m="):
            if in_video:
                break
            continue
        if in_video:
            m = re.match(r"^a=rtpmap:(\d+)\s+H264/", line, re.IGNORECASE)
            if m:
                h264_pts.add(m.group(1))

    out: list[str] = []
    in_video = False
    b_as_written = False
    bitrate_params = (
        f"x-google-min-bitrate={min_kbps}"
        f";x-google-start-bitrate={start_kbps}"
        f";x-google-max-bitrate={max_kbps}"
    )

    for line in lines:
        if line.startswith("m=video "):
            in_video = True
            b_as_written = False
            out.append(line)
            continue
        if line.startswith("m=") and not line.startswith("m=video "):
            if in_video and not b_as_written:
                out.append(f"b=AS:{max_kbps}")
                b_as_written = True
            in_video = False
        if in_video:
            if line.startswith("b=AS:"):
                b_as_written = True
                out.append(f"b=AS:{max_kbps}")
                continue
            if line.startswith(("k=", "a=")) and not b_as_written:
                out.append(f"b=AS:{max_kbps}")
                b_as_written = True
            if line.startswith("a=fmtp:"):
                parts = line[7:].split(" ", 1)
                pt = parts[0]
                params = parts[1].strip() if len(parts) > 1 else ""
                if pt in h264_pts and "x-google-max-bitrate" not in line:
                    line = f"a=fmtp:{pt} {params};{bitrate_params}" if params else f"a=fmtp:{pt} {bitrate_params}"
        out.append(line)

    if in_video and not b_as_written:
        out.append(f"b=AS:{max_kbps}")
    suffix = "\r\n" if "\r\n" in sdp else "\n"
    return suffix.join(out) + (suffix if sdp.endswith(("\n", "\r\n")) else "")


def translate_chiaki_stderr(line: str) -> dict | None:
    """Map chiaki-bridge stderr lines to structured Arabic status or failure events."""
    low = line.lower()
    if "psn selected console" in low:
        return {
            "type": "STATUS",
            "stage": "console_found",
            "message": "تم العثور على جهاز PlayStation",
            "progress": 35,
        }
    if (
        "websocket_thread_func" in low
        or "session request" in low
        or "holepunch session creation" in low
    ):
        return {
            "type": "STATUS",
            "stage": "waking",
            "message": "جاري إيقاظ الجهاز والتواصل مع سيرفرات سوني",
            "progress": 55,
        }
    if "ctrl connected" in low or "punching hole" in low:
        return {
            "type": "STATUS",
            "stage": "opening_stream",
            "message": "جاري فتح مسار البث المباشر",
            "progress": 80,
        }
    if (
        "failed to punch hole" in low
        or "quit event" in low
        or "holepunch setup failed" in low
        or "list_devices failed" in low
        or "session_start failed" in low
        or "session_init failed" in low
    ):
        reason = "تعذر الاتصال بجهاز PlayStation. تأكد من أن الجهاز في وضع Rest Mode ومتصل بالإنترنت."
        if "rp_in_use" in low or "in use" in low:
            reason = "جهاز PlayStation قيد الاستخدام حاليًا من جلسة Remote Play أخرى."
        elif "list_devices failed" in low:
            reason = "تعذر العثور على جهاز PlayStation مرتبط بالحساب أو انتهت صلاحية الربط."
        elif "failed to punch hole" in low or "holepunch setup failed" in low:
            reason = "تعذر فتح مسار الاتصال المباشر مع الجهاز. تأكد من اتصال الجهاز بالإنترنت ثم أعد المحاولة."
        return {
            "type": "STREAM_FAILED",
            "stage": "failed",
            "message": reason,
            "detail": line.strip()[:300],
        }
    return None


def _parse_telemetry_interval(raw: str | None = None) -> float:
    """Parse TELEMETRY_LOG_INTERVAL (seconds); returns 0.0 when disabled."""
    val = os.getenv("TELEMETRY_LOG_INTERVAL", "5.0") if raw is None else raw
    s = str(val).strip().lower()
    if not s:
        return 5.0
    if s in ("0", "off", "false", "no", "disabled"):
        return 0.0
    try:
        parsed = float(s)
    except ValueError:
        return 5.0
    if not math.isfinite(parsed):
        return 5.0
    return parsed if parsed > 0.0 else 0.0


class VideoTelemetry:
    """Lightweight per-session video pipeline timing and drop telemetry."""

    DROP_REASONS = ("pre_idr", "preserve_idr", "queue_evict", "decode_err")

    def __init__(self, interval_sec: float | None = None, *, clock=time.monotonic, logger=None) -> None:
        self.interval_sec = (
            _parse_telemetry_interval() if interval_sec is None else max(0.0, float(interval_sec))
        )
        self._clock = clock
        self._logger = logger or log
        self._window_start = self._clock()

        self.total_received = 0
        self.total_non_vcl = 0
        self.total_dropped = 0
        self.total_dropped_by_reason: dict[str, int] = {r: 0 for r in self.DROP_REASONS}
        self.total_passthrough = 0
        self.total_transcoded = 0
        self.total_black = 0

        self.max_delta_ms = 0.0
        self.max_queue_ms = 0.0
        self._reset_window(self._window_start)

    def _reset_window(self, now: float) -> None:
        self._window_start = now
        self._win_received = 0
        self._win_non_vcl = 0
        self._win_dropped = 0
        self._win_dropped_by_reason: dict[str, int] = {r: 0 for r in self.DROP_REASONS}
        self._win_passthrough = 0
        self._win_transcoded = 0
        self._win_black = 0
        self._win_delta_count = 0
        self._win_delta_sum_ms = 0.0
        self._win_delta_max_ms = 0.0
        self._win_queue_count = 0
        self._win_queue_sum_ms = 0.0
        self._win_queue_max_ms = 0.0

    def record_received(self, now: float | None = None) -> None:
        self.total_received += 1
        self._win_received += 1
        self.maybe_log(now)

    def record_non_vcl(self, now: float | None = None) -> None:
        self.total_non_vcl += 1
        self._win_non_vcl += 1
        self.maybe_log(now)

    def record_drop(self, reason: str, now: float | None = None) -> None:
        self.total_dropped += 1
        self._win_dropped += 1
        if reason in self.total_dropped_by_reason:
            self.total_dropped_by_reason[reason] += 1
            self._win_dropped_by_reason[reason] += 1
        self.maybe_log(now)

    def record_output(
        self,
        *,
        rx_ts: float | None,
        enq_ts: float | None,
        deq_ts: float | None,
        ready_ts: float | None = None,
        mode: str = "passthrough",
    ) -> tuple[float | None, float | None]:
        now = self._clock() if ready_ts is None else ready_ts
        delta_ms = max(0.0, (now - rx_ts) * 1000.0) if rx_ts is not None else None
        queue_ms = (
            max(0.0, (deq_ts - enq_ts) * 1000.0)
            if (enq_ts is not None and deq_ts is not None)
            else None
        )

        if mode == "passthrough":
            self.total_passthrough += 1
            self._win_passthrough += 1
        elif mode == "black":
            self.total_black += 1
            self._win_black += 1
        else:
            self.total_transcoded += 1
            self._win_transcoded += 1

        if delta_ms is not None:
            self._win_delta_count += 1
            self._win_delta_sum_ms += delta_ms
            if delta_ms > self._win_delta_max_ms:
                self._win_delta_max_ms = delta_ms
            if delta_ms > self.max_delta_ms:
                self.max_delta_ms = delta_ms

        if queue_ms is not None:
            self._win_queue_count += 1
            self._win_queue_sum_ms += queue_ms
            if queue_ms > self._win_queue_max_ms:
                self._win_queue_max_ms = queue_ms
            if queue_ms > self.max_queue_ms:
                self.max_queue_ms = queue_ms

        self.maybe_log(now)
        return delta_ms, queue_ms

    def snapshot(self, *, reset_window: bool = False, now: float | None = None) -> dict:
        ts = self._clock() if now is None else now
        elapsed = max(0.0, ts - self._window_start)
        avg_delta = (
            self._win_delta_sum_ms / self._win_delta_count
            if self._win_delta_count > 0
            else 0.0
        )
        avg_queue = (
            self._win_queue_sum_ms / self._win_queue_count
            if self._win_queue_count > 0
            else 0.0
        )
        snap = {
            "elapsed_sec": elapsed,
            "received": self._win_received,
            "non_vcl": self._win_non_vcl,
            "dropped": self._win_dropped,
            "dropped_by_reason": dict(self._win_dropped_by_reason),
            "passthrough": self._win_passthrough,
            "transcoded": self._win_transcoded,
            "black": self._win_black,
            "delta_samples": self._win_delta_count,
            "delta_avg_ms": avg_delta,
            "delta_max_ms": self._win_delta_max_ms,
            "queue_samples": self._win_queue_count,
            "queue_avg_ms": avg_queue,
            "queue_max_ms": self._win_queue_max_ms,
            "total_received": self.total_received,
            "total_non_vcl": self.total_non_vcl,
            "total_dropped": self.total_dropped,
            "total_dropped_by_reason": dict(self.total_dropped_by_reason),
            "total_passthrough": self.total_passthrough,
            "total_transcoded": self.total_transcoded,
            "total_black": self.total_black,
            "total_max_delta_ms": self.max_delta_ms,
            "total_max_queue_ms": self.max_queue_ms,
        }
        if reset_window:
            self._reset_window(ts)
        return snap

    def maybe_log(self, now: float | None = None, *, force: bool = False) -> bool:
        if self.interval_sec <= 0.0:
            return False
        ts = self._clock() if now is None else now
        if not force and (ts - self._window_start) < self.interval_sec:
            return False
        has_activity = (
            self._win_received
            or self._win_dropped
            or self._win_passthrough
            or self._win_transcoded
            or self._win_black
        )
        if not has_activity:
            self._window_start = ts
            return False
        snap = self.snapshot(reset_window=True, now=ts)
        reasons = snap["dropped_by_reason"]
        self._logger.info(
            "video_telemetry interval=%.2fs rx=%d dropped=%d (pre_idr=%d preserve_idr=%d queue_evict=%d decode_err=%d) "
            "out_passthrough=%d out_transcoded=%d out_black=%d "
            "delta_ms(avg=%.2f max=%.2f) queue_ms(avg=%.2f max=%.2f) "
            "totals(rx=%d dropped=%d passthrough=%d transcoded=%d)",
            snap["elapsed_sec"],
            snap["received"],
            snap["dropped"],
            reasons["pre_idr"],
            reasons["preserve_idr"],
            reasons["queue_evict"],
            reasons["decode_err"],
            snap["passthrough"],
            snap["transcoded"],
            snap["black"],
            snap["delta_avg_ms"],
            snap["delta_max_ms"],
            snap["queue_avg_ms"],
            snap["queue_max_ms"],
            snap["total_received"],
            snap["total_dropped"],
            snap["total_passthrough"],
            snap["total_transcoded"],
        )
        return True


class ChiakiSession:
    """Manages chiaki-bridge (libchiaki) subprocess, A/V decoding/passthrough, status events, and gamepad input."""

    def __init__(
        self,
        psn_token: str = "",
        psn_account_id: str = "",
        quality: str = "balanced",
        allow_ps_button: bool = False,
        auto_open_game: bool = True,
        *,
        psn_device_name: str = "",
        psn_device_uid: str = "",
        ps5_host: str = "",
        regist_key: str = "",
        wakeup_key: str = "",
        morning: str = "",
        on_fatal=None,
    ) -> None:
        self.proc: asyncio.subprocess.Process | None = None
        self.psn_token = psn_token.strip() or os.getenv("PSN_OAUTH_TOKEN", "").strip()
        self.psn_refresh_token = "" if psn_token else os.getenv("PSN_REFRESH_TOKEN", "").strip()
        self.psn_account_id = psn_account_id.strip() or os.getenv("PSN_ACCOUNT_ID", "").strip()
        self.psn_device_name = psn_device_name.strip() or os.getenv("PSN_DEVICE_NAME", "").strip()
        self.psn_device_uid = psn_device_uid.strip() or os.getenv("PSN_DEVICE_UID", "").strip()
        self._explicit_psn = bool(psn_token.strip() and psn_account_id.strip())
        self.ps5_host = ps5_host.strip() or os.getenv("PS5_HOST", "").strip()
        self.regist_key = regist_key.strip() or os.getenv("PS5_REGIST_KEY", "").strip()
        self.wakeup_key = wakeup_key.strip() or os.getenv("PS5_WAKEUP_KEY", "").strip()
        self.morning = morning.strip() or os.getenv("PS5_MORNING", "").strip()
        self._on_fatal = on_fatal

        self.quality_name, self.quality_cfg = resolve_quality_preset(quality)
        self.allow_ps_button = bool(allow_ps_button)
        self.auto_open_game = bool(auto_open_game) and not self.allow_ps_button

        raw_codec = os.getenv("CHIAKI_CODEC", "h264").strip().lower()
        self.chiaki_codec = "h265" if raw_codec in ("h265", "hevc") else "h264"
        self._decoder_name = "hevc" if self.chiaki_codec == "h265" else "h264"
        self.h264_passthrough = _is_h264_passthrough_enabled(self.chiaki_codec)
        self.effective_chiaki_bitrate_kbps = self._resolve_chiaki_bitrate_kbps()

        self.video_queue: asyncio.Queue[VideoFrame | Packet] = asyncio.Queue(maxsize=1)
        self.audio_queue: asyncio.Queue[AudioFrame] = asyncio.Queue(maxsize=4)
        self._clock = time.monotonic
        self.clock_start = self._clock()
        self.telemetry = VideoTelemetry(clock=self._clock)

        self._tasks: list[asyncio.Task] = []
        self._startup_timeout_task: asyncio.Task | None = None
        self._auto_open_task: asyncio.Task | None = None
        self._status_channels: list = []
        self._status_history: list[dict] = []
        self._stream_ready = False
        self._stream_failed = False
        self._stopping = False
        self._saw_manual_input = False

        self._cached_sps: bytes | None = None
        self._cached_pps: bytes | None = None
        self._emitted_first_au = False
        self._queued_is_keyframe = False
        self._queued_rx_ts: float | None = None
        self._queued_enq_ts: float | None = None
        self._last_au_skip_reason: str | None = None
        self._last_idr_req_ts = 0.0

        self._video_decoder = None
        if not self.h264_passthrough:
            self._ensure_video_decoder()
        self._audio_decoder = CodecContext.create("opus", "r")
        self._audio_decoder.sample_rate = 48000
        self._audio_decoder.layout = "stereo"
        self._resampler = AudioResampler(format="s16", layout="stereo", rate=48000)

    def _resolve_chiaki_bitrate_kbps(self) -> int:
        override = os.getenv("CHIAKI_BITRATE", "").strip()
        if override.isdigit() and int(override) > 0:
            return int(override)
        if self.h264_passthrough:
            return max(500, int(self.quality_cfg["webrtc_target_bps"] // 1000))
        return int(self.quality_cfg["chiaki_bitrate_kbps"])

    def _ensure_video_decoder(self) -> None:
        if self._video_decoder is not None:
            return
        self._video_decoder = CodecContext.create(self._decoder_name, "r")
        try:
            self._video_decoder.thread_type = "SLICE"
        except Exception:
            pass
        try:
            # AV_CODEC_FLAG_LOW_DELAY = 0x00080000
            self._video_decoder.flags = int(getattr(self._video_decoder, "flags", 0)) | 0x00080000
        except Exception:
            pass

    def _drain_video_queue(self) -> None:
        while not self.video_queue.empty():
            try:
                self.video_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        self._queued_is_keyframe = False
        self._queued_rx_ts = None
        self._queued_enq_ts = None

    def set_h264_passthrough(self, enabled: bool) -> None:
        want = bool(enabled) and _is_h264_passthrough_enabled(self.chiaki_codec)
        if want != self.h264_passthrough:
            self._drain_video_queue()
        if not want:
            self._ensure_video_decoder()
        self.h264_passthrough = want
        self.effective_chiaki_bitrate_kbps = self._resolve_chiaki_bitrate_kbps()

    def request_keyframe(self, min_interval_sec: float = 1.0) -> None:
        now = time.monotonic()
        if (now - self._last_idr_req_ts) < min_interval_sec:
            return
        if not self.proc or not self.proc.stdin or self.proc.stdin.is_closing():
            return
        self._last_idr_req_ts = now
        try:
            self.proc.stdin.write(b"K\n")
        except Exception:
            pass

    def _emit_status(self, event: dict) -> None:
        if event.get("type") == "STREAM_READY":
            if self._stream_ready or self._stream_failed:
                return
            self._stream_ready = True
        elif event.get("type") == "STREAM_FAILED":
            if self._stream_failed or self._stopping:
                return
            self._stream_failed = True

        self._status_history.append(event)
        payload = json.dumps(event, ensure_ascii=False)
        for ch in list(self._status_channels):
            if getattr(ch, "readyState", None) == "open":
                try:
                    ch.send(payload)
                except Exception:
                    pass

        if event.get("type") == "STREAM_FAILED" and callable(self._on_fatal):
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(self._on_fatal(event.get("stage", "failed")))
            except RuntimeError:
                pass

    def attach_status_channel(self, channel) -> None:
        def _flush_and_register() -> None:
            for ev in list(self._status_history):
                try:
                    channel.send(json.dumps(ev, ensure_ascii=False))
                except Exception:
                    return
            if channel not in self._status_channels:
                self._status_channels.append(channel)

        if hasattr(channel, "on"):
            @channel.on("close")
            def _on_close() -> None:
                if channel in self._status_channels:
                    self._status_channels.remove(channel)

        if getattr(channel, "readyState", None) == "open":
            _flush_and_register()
        elif hasattr(channel, "on"):
            @channel.on("open")
            def _on_open() -> None:
                _flush_and_register()

    async def _startup_watchdog(self) -> None:
        timeout_sec = float(os.getenv("STREAM_CONNECT_TIMEOUT_SEC", "45"))
        try:
            await asyncio.sleep(timeout_sec)
            if not self._stopping and not self._stream_ready and not self._stream_failed:
                self._emit_status({
                    "type": "STREAM_FAILED",
                    "stage": "timeout",
                    "message": "انتهت مهلة الاتصال بجهاز PlayStation. تأكد من أن الجهاز متصل بالإنترنت وفي وضع Rest Mode.",
                })
        except asyncio.CancelledError:
            pass

    async def _auto_open_game_after_ready(self) -> None:
        try:
            delay = float(os.getenv("AUTO_OPEN_GAME_DELAY_SEC", "2.0"))
            await asyncio.sleep(delay)
            if self._stopping or self._stream_failed or not self._stream_ready or self._saw_manual_input:
                return
            self.send_gamepad({"btns": [1]}, mark_manual=False)
            await asyncio.sleep(0.12)
            if not self._stopping and not self._saw_manual_input:
                self.send_gamepad({"btns": [0]}, mark_manual=False)
        except asyncio.CancelledError:
            pass

    def _build_child_env(self, has_psn: bool, fresh_token: str) -> dict[str, str]:
        env: dict[str, str] = {}
        for key in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR"):
            val = os.getenv(key)
            if val:
                env[key] = val
        env["CHIAKI_RESOLUTION"] = str(self.quality_cfg["resolution"])
        env["CHIAKI_FPS"] = str(self.quality_cfg["fps"])
        env["CHIAKI_BITRATE"] = str(self.effective_chiaki_bitrate_kbps)
        env["CHIAKI_CODEC"] = self.chiaki_codec
        env["CHIAKI_AUDIO_BUFFER_SIZE"] = os.getenv("CHIAKI_AUDIO_BUFFER_SIZE", "19200")

        if has_psn:
            env["PSN_OAUTH_TOKEN"] = fresh_token
            env["PSN_ACCOUNT_ID"] = self.psn_account_id
            if self.psn_device_name:
                env["PSN_DEVICE_NAME"] = self.psn_device_name
            if self.psn_device_uid:
                env["PSN_DEVICE_UID"] = self.psn_device_uid
        else:
            env["PS5_HOST"] = self.ps5_host
            env["PS5_REGIST_KEY"] = self.regist_key
            if self.morning:
                env["PS5_MORNING"] = self.morning
        return env

    async def start(self) -> None:
        configured_bin = os.getenv("CHIAKI_BRIDGE_BIN", "").strip()
        bridge_bin = configured_bin or shutil.which("chiaki-bridge")
        is_custom_bin = bool(configured_bin)
        has_psn = bool((self.psn_token or self.psn_refresh_token) and self.psn_account_id)
        has_local = bool(self.ps5_host and self.regist_key)
        if not bridge_bin or (not is_custom_bin and not has_psn and not has_local):
            msg = (
                "محرك chiaki-bridge غير مثبت على الخادم."
                if not bridge_bin
                else "بيانات ربط الجهاز غير مكتملة لبدء البث."
            )
            log.warning("chiaki-bridge cannot start (bin=%s, has_psn=%s, has_local=%s)", bool(bridge_bin), has_psn, has_local)
            self._emit_status({
                "type": "STREAM_FAILED",
                "stage": "config_error",
                "message": msg,
            })
            return

        self._emit_status({
            "type": "STATUS",
            "stage": "starting",
            "message": "جاري البحث عن جهاز PlayStation",
            "progress": 15,
        })

        fresh_token = ""
        if has_psn:
            fresh_token = self.psn_token if self._explicit_psn else await ensure_psn_access_token()
            if not fresh_token:
                log.warning("PSN access token unavailable after refresh")
                self._emit_status({
                    "type": "STREAM_FAILED",
                    "stage": "auth_error",
                    "message": "تعذر تجديد رمز ربط PSN الخاص بالجهاز. يرجى إعادة ربط الحساب من لوحة المؤجّر.",
                })
                return

        child_env = self._build_child_env(has_psn, fresh_token)

        if not has_psn and has_local:
            chiaki_cli = shutil.which("chiaki") or shutil.which("chiaki-cli")
            wake_key = self.wakeup_key or self.regist_key
            if chiaki_cli and wake_key:
                wake = None
                try:
                    wake = await asyncio.create_subprocess_exec(
                        chiaki_cli,
                        "wakeup",
                        "-5",
                        "-r",
                        wake_key[:8],
                        "-h",
                        self.ps5_host,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    await asyncio.wait_for(wake.wait(), timeout=3.0)
                except asyncio.TimeoutError:
                    if wake and wake.returncode is None:
                        try:
                            wake.kill()
                            await wake.wait()
                        except ProcessLookupError:
                            pass
                except Exception as exc:
                    log.warning("chiaki wakeup skipped: %s", exc)

        try:
            self.proc = await asyncio.create_subprocess_exec(
                bridge_bin,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=child_env,
                limit=4 * 1024 * 1024,
            )
            log.info(
                "chiaki-bridge started (pid=%s, quality=%s, codec=%s, passthrough=%s, bitrate=%skbps)",
                self.proc.pid,
                self.quality_name,
                self.chiaki_codec,
                self.h264_passthrough,
                self.effective_chiaki_bitrate_kbps,
            )
            self._tasks.append(asyncio.create_task(self._read_stdout()))
            self._tasks.append(asyncio.create_task(self._read_stderr()))
            self._startup_timeout_task = asyncio.create_task(self._startup_watchdog())
            self._tasks.append(self._startup_timeout_task)
        except Exception as exc:
            log.warning("failed to start chiaki-bridge: %s", exc)
            self.proc = None
            self._emit_status({
                "type": "STREAM_FAILED",
                "stage": "spawn_error",
                "message": "تعذر تشغيل محرك البث على الخادم.",
            })

    def _handle_stderr_line(self, decoded: str) -> None:
        log.info("%s", decoded)
        ev = translate_chiaki_stderr(decoded)
        if ev:
            self._emit_status(ev)

    async def _read_stderr(self) -> None:
        assert self.proc and self.proc.stderr
        try:
            while True:
                line = await self.proc.stderr.readline()
                if not line:
                    break
                decoded = line.decode("utf-8", errors="replace").rstrip()
                self._handle_stderr_line(decoded)
            if not self._stopping and not self._stream_failed:
                msg = (
                    "انقطع البث المباشر من جهاز PlayStation."
                    if self._stream_ready
                    else "توقفت جلسة الاتصال بجهاز PlayStation قبل بدء البث. اضغط إعادة المحاولة."
                )
                self._emit_status({
                    "type": "STREAM_FAILED",
                    "stage": "process_exited",
                    "message": msg,
                })
        except (asyncio.CancelledError, ValueError, OSError):
            pass

    async def _read_stdout(self) -> None:
        assert self.proc and self.proc.stdout
        try:
            while True:
                header = await self.proc.stdout.readexactly(5)
                pkt_type = chr(header[0])
                (length,) = struct.unpack("<I", header[1:5])
                if length > MAX_BRIDGE_PACKET_BYTES:
                    log.error("chiaki-bridge oversized packet (%s bytes); aborting stream", length)
                    self._emit_status({
                        "type": "STREAM_FAILED",
                        "stage": "stream_corrupt",
                        "message": "حدث خطأ في قراءة بيانات البث من الخادم.",
                    })
                    break
                payload = await self.proc.stdout.readexactly(length) if length else b""

                if pkt_type == "V":
                    rx_ts = self._clock()
                    if self.h264_passthrough:
                        self._passthrough_video(payload, rx_ts=rx_ts)
                    else:
                        self._decode_video(payload, rx_ts=rx_ts)
                    await asyncio.sleep(0)
                elif pkt_type == "A":
                    self._decode_audio(payload)
                elif pkt_type == "H" and len(payload) >= 10:
                    channels = payload[0] or 2
                    rate = struct.unpack("<I", payload[2:6])[0] or 48000
                    try:
                        self._audio_decoder.layout = "mono" if channels == 1 else "stereo"
                        self._audio_decoder.sample_rate = rate
                    except Exception:
                        pass
        except (asyncio.IncompleteReadError, asyncio.CancelledError):
            pass
        except Exception as exc:
            log.warning("chiaki-bridge stream reader stopped: %s", exc)

    def _mark_stream_ready(self) -> None:
        if self._stream_ready:
            return
        if self._startup_timeout_task and not self._startup_timeout_task.done():
            self._startup_timeout_task.cancel()
        self._emit_status({
            "type": "STREAM_READY",
            "stage": "ready",
            "message": "تم الاتصال بالبث المباشر",
            "progress": 100,
        })
        if self.auto_open_game and not self.allow_ps_button and self._auto_open_task is None:
            try:
                loop = asyncio.get_running_loop()
                self._auto_open_task = loop.create_task(self._auto_open_game_after_ready())
                self._tasks.append(self._auto_open_task)
            except RuntimeError:
                pass

    def _prepare_h264_passthrough_au(self, payload: bytes) -> tuple[bytes | None, bool]:
        self._last_au_skip_reason = None
        nalus = _split_annexb_nalus(payload)
        if not nalus:
            self._last_au_skip_reason = "empty"
            return None, False

        has_sps = False
        has_pps = False
        has_idr = False
        has_vcl = False
        starts_with_aud = (nalus[0][0] & 0x1F) == 9
        for nalu in nalus:
            nal_type = nalu[0] & 0x1F
            if nal_type == 7:
                has_sps = True
                self._cached_sps = nalu
            elif nal_type == 8:
                has_pps = True
                self._cached_pps = nalu
            elif nal_type == 5:
                has_idr = True
                has_vcl = True
            elif nal_type in (1, 2, 3, 4):
                has_vcl = True

        if not has_vcl:
            self._last_au_skip_reason = "non_vcl"
            return None, False

        # Never emit leading P/B frames before an IDR keyframe has arrived.
        if not self._emitted_first_au and not has_idr:
            self._last_au_skip_reason = "pre_idr"
            return None, False

        au_bytes = payload
        if has_idr:
            prefix = bytearray()
            if not has_sps and self._cached_sps is not None:
                prefix += b"\x00\x00\x00\x01" + self._cached_sps
            if not has_pps and self._cached_pps is not None:
                prefix += b"\x00\x00\x00\x01" + self._cached_pps
            if prefix:
                if starts_with_aud:
                    rebuilt = bytearray(b"\x00\x00\x00\x01" + nalus[0])
                    rebuilt += prefix
                    for rem in nalus[1:]:
                        rebuilt += b"\x00\x00\x00\x01" + rem
                    au_bytes = bytes(rebuilt)
                else:
                    au_bytes = bytes(prefix) + payload

        self._emitted_first_au = True
        return au_bytes, has_idr

    def _passthrough_video(self, payload: bytes, *, rx_ts: float | None = None) -> None:
        now = self._clock() if rx_ts is None else rx_ts
        self.telemetry.record_received(now)
        au_bytes, is_keyframe = self._prepare_h264_passthrough_au(payload)
        if au_bytes is None:
            if self._last_au_skip_reason == "pre_idr":
                self.telemetry.record_drop("pre_idr", now)
            elif self._last_au_skip_reason == "non_vcl":
                self.telemetry.record_non_vcl(now)
            return
        if self.video_queue.full() and self._queued_is_keyframe and not is_keyframe:
            # Preserve an unconsumed IDR keyframe rather than dropping it for a P-frame.
            self.telemetry.record_drop("preserve_idr", now)
            self.request_keyframe()
            return
        was_keyframe = self._queued_is_keyframe
        enq_ts = self._clock()
        evicted = _push_latest(self.video_queue, Packet(au_bytes))
        if evicted:
            self.telemetry.record_drop("queue_evict", enq_ts)
            if not was_keyframe and not is_keyframe:
                self.request_keyframe()
        self._queued_is_keyframe = is_keyframe
        self._queued_rx_ts = now
        self._queued_enq_ts = enq_ts
        self._mark_stream_ready()

    def _decode_video(self, payload: bytes, *, rx_ts: float | None = None) -> None:
        now = self._clock() if rx_ts is None else rx_ts
        self.telemetry.record_received(now)
        self._ensure_video_decoder()
        assert self._video_decoder is not None
        try:
            for frame in self._video_decoder.decode(Packet(payload)):
                enq_ts = self._clock()
                evicted = _push_latest(self.video_queue, frame)
                if evicted:
                    self.telemetry.record_drop("queue_evict", enq_ts)
                self._queued_is_keyframe = False
                self._queued_rx_ts = now
                self._queued_enq_ts = enq_ts
                self._mark_stream_ready()
        except Exception as exc:
            self.telemetry.record_drop("decode_err", self._clock())
            log.debug("video decode skipped frame: %s", exc)

    def _decode_audio(self, payload: bytes) -> None:
        try:
            for frame in self._audio_decoder.decode(Packet(payload)):
                for resampled in self._resampler.resample(frame):
                    _push_latest(self.audio_queue, resampled)
        except Exception as exc:
            log.debug("audio decode skipped frame: %s", exc)

    def build_gamepad_mask(self, state: dict) -> int:
        raw_btns = state.get("btns")
        btns_arr = raw_btns if isinstance(raw_btns, list) else []
        mask = 0
        for idx, bit in GAMEPAD_BUTTON_MAP:
            if idx < len(btns_arr) and btns_arr[idx]:
                mask |= bit
        if state.get("touchpad"):
            mask |= CHIAKI_BUTTON_TOUCHPAD
        if not self.allow_ps_button:
            mask &= ~(CHIAKI_BUTTON_PS | CHIAKI_BUTTON_SHARE)
        else:
            mask &= ~CHIAKI_BUTTON_SHARE
        return mask

    def send_gamepad(self, state: dict, *, mark_manual: bool = True) -> None:
        if mark_manual:
            self._saw_manual_input = True
        if not self.proc or not self.proc.stdin or self.proc.stdin.is_closing():
            return
        if not isinstance(state, dict):
            return

        mask = self.build_gamepad_mask(state)
        l2 = _clamp_u8(state.get("l2", 0.0))
        r2 = _clamp_u8(state.get("r2", 0.0))
        lx = _clamp_i16(state.get("lx", 0.0))
        ly = _clamp_i16(state.get("ly", 0.0))
        rx = _clamp_i16(state.get("rx", 0.0))
        ry = _clamp_i16(state.get("ry", 0.0))

        cmd = f"C {mask} {l2} {r2} {lx} {ly} {rx} {ry}\n".encode("ascii")
        try:
            self.proc.stdin.write(cmd)
        except Exception:
            pass

    async def stop(self) -> None:
        self._stopping = True
        self.telemetry.maybe_log(force=True)
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

        if self.proc and self.proc.returncode is None:
            if self.proc.stdin and not self.proc.stdin.is_closing():
                self.proc.stdin.close()
            try:
                self.proc.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(self.proc.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                if self.proc.returncode is None:
                    try:
                        self.proc.kill()
                    except ProcessLookupError:
                        pass
                    try:
                        await asyncio.wait_for(self.proc.wait(), timeout=1.0)
                    except (asyncio.TimeoutError, ProcessLookupError):
                        pass
        self.proc = None


class BridgeVideoTrack(MediaStreamTrack):
    kind = "video"

    def __init__(
        self,
        session: ChiakiSession,
        width: int = 1280,
        height: int = 720,
        fps: int = 60,
        h264_encoder: SessionH264Encoder | None = None,
    ) -> None:
        super().__init__()
        self.session = session
        self.width = width
        self.height = height
        self.fps = fps
        self._h264_encoder = h264_encoder
        self._negotiated_h264 = True
        self._start: float = session.clock_start
        self._pts = 0
        self._time_base = fractions.Fraction(1, 90000)

    def set_negotiated_h264(self, is_h264: bool) -> None:
        self._negotiated_h264 = bool(is_h264)

    def _make_black_frame(self) -> VideoFrame:
        frame = VideoFrame(width=self.width, height=self.height, format="yuv420p")
        for idx, plane in enumerate(frame.planes):
            fill_byte = b"\x00" if idx == 0 else b"\x80"
            plane.update(fill_byte * plane.buffer_size)
        return frame

    def _next_pts(self) -> int:
        now = self.session._clock()
        pts = int((now - self._start) * 90000)
        if pts <= self._pts:
            pts = self._pts + 1
        self._pts = pts
        return pts

    async def recv(self) -> VideoFrame | Packet:
        is_black_frame = False
        deq_ts: float | None = None
        rx_ts: float | None = None
        enq_ts: float | None = None
        while True:
            if self.readyState != "live" or self.session._stopping or self.session._stream_failed:
                raise MediaStreamError
            try:
                item = await asyncio.wait_for(self.session.video_queue.get(), timeout=0.25)
                deq_ts = self.session._clock()
                rx_ts = self.session._queued_rx_ts
                enq_ts = self.session._queued_enq_ts
                self.session._queued_is_keyframe = False
                self.session._queued_rx_ts = None
                self.session._queued_enq_ts = None
                break
            except asyncio.TimeoutError:
                if self.readyState != "live" or self.session._stopping or self.session._stream_failed:
                    raise MediaStreamError
                if self.session.h264_passthrough:
                    continue
                item = self._make_black_frame()
                is_black_frame = True
                break

        pts = self._next_pts()
        if (
            isinstance(item, VideoFrame)
            and not self.session.h264_passthrough
            and self._negotiated_h264
            and self._h264_encoder is not None
        ):
            item.pts = pts
            item.time_base = self._time_base
            packets = self._h264_encoder.encode_frame(item)
            if packets:
                pkt = packets[0] if len(packets) == 1 else Packet(b"".join(bytes(p) for p in packets))
                pkt.pts = pts
                pkt.dts = pts
                pkt.time_base = self._time_base
                ready_ts = self.session._clock()
                self.session.telemetry.record_output(
                    rx_ts=rx_ts,
                    enq_ts=enq_ts,
                    deq_ts=deq_ts,
                    ready_ts=ready_ts,
                    mode="black" if is_black_frame else "transcoded",
                )
                return pkt

        item.pts = pts
        if isinstance(item, Packet):
            item.dts = pts
        item.time_base = self._time_base
        ready_ts = self.session._clock()
        if is_black_frame:
            mode = "black"
        elif isinstance(item, Packet) and self.session.h264_passthrough:
            mode = "passthrough"
        else:
            mode = "transcoded"
        self.session.telemetry.record_output(
            rx_ts=rx_ts,
            enq_ts=enq_ts,
            deq_ts=deq_ts,
            ready_ts=ready_ts,
            mode=mode,
        )
        return item


class BridgeAudioTrack(MediaStreamTrack):
    kind = "audio"

    def __init__(self, session: ChiakiSession, sample_rate: int = 48000, samples: int = 960) -> None:
        super().__init__()
        self.session = session
        self.sample_rate = sample_rate
        self.samples = samples
        self._frame_sec = samples / float(sample_rate)
        self._start: float = session.clock_start
        self._tick = 0
        self._pts = 0
        self._time_base = fractions.Fraction(1, sample_rate)

    async def recv(self) -> AudioFrame:
        if self.readyState != "live" or self.session._stopping or self.session._stream_failed:
            raise MediaStreamError

        deadline = self._start + ((self._tick + 1) * self._frame_sec)
        wait_sec = max(0.001, deadline - time.monotonic())
        try:
            frame = await asyncio.wait_for(self.session.audio_queue.get(), timeout=wait_sec)
            frame.pts = self._pts
            frame.time_base = self._time_base
            self._pts += frame.samples
            self._tick += 1
            return frame
        except asyncio.TimeoutError:
            if self.readyState != "live" or self.session._stopping or self.session._stream_failed:
                raise MediaStreamError
            frame = AudioFrame(format="s16", layout="stereo", samples=self.samples)
            frame.sample_rate = self.sample_rate
            frame.pts = self._pts
            frame.time_base = self._time_base
            for plane in frame.planes:
                plane.update(bytes(plane.buffer_size))
            self._pts += self.samples
            self._tick += 1
            return frame


@web.middleware
async def cors_middleware(request: web.Request, handler) -> web.StreamResponse:
    origin = request.headers.get("Origin", "").rstrip("/")
    allowed = origin in get_allowed_origins()

    if request.method == "OPTIONS":
        resp: web.StreamResponse = web.Response(status=204 if allowed else 403)
    else:
        try:
            resp = await handler(request)
        except web.HTTPException as exc:
            resp = exc
        except Exception as exc:
            log.exception("Unhandled error on %s %s: %s", request.method, request.path, exc)
            resp = web.json_response({"error": "Internal server error"}, status=500)

    if allowed:
        resp.headers["Access-Control-Allow-Origin"] = origin
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    resp.headers["Vary"] = "Origin"
    return resp


def _is_production() -> bool:
    return os.getenv("ENV", "production").strip().lower() not in ("dev", "development", "test", "local")


def _is_fake_bridge_mode() -> bool:
    if _is_production():
        return False
    return os.getenv("CHIAKI_BRIDGE_BIN", "").strip() == "/usr/local/bin/fake-bridge"


@web.middleware
async def stream_auth_middleware(request: web.Request, handler) -> web.StreamResponse:
    if request.path in ("/offer", "/native/offer", "/ice-config"):
        if _is_fake_bridge_mode() and request.path in ("/offer", "/native/offer"):
            request["stream_claims"] = {
                "userId": "fake-bridge-test",
                "exp": time.time() + 3600,
                "isHostTest": True,
                "fakeBridge": True,
            }
        else:
            token = _extract_bearer_jwt(request)
            request["stream_claims"] = verify_stream_token(token, _get_stream_bridge_secret())
    return await handler(request)


@dataclass(eq=False)
class ActiveSession:
    booking_id: str
    console_id: str
    exp: float
    pc: RTCPeerConnection
    session: ChiakiSession
    channels: list = field(default_factory=list)
    expiry_task: asyncio.Task | None = None
    closed: bool = False
    _closing_task: asyncio.Task | None = None

    async def _close_inner(self, reason: str) -> None:
        if self.closed:
            return
        self.closed = True
        PEER_CONNECTIONS.discard(self.pc)

        current = asyncio.current_task()
        if self.expiry_task and self.expiry_task is not current and not self.expiry_task.done():
            self.expiry_task.cancel()

        log.info("Closing session booking=%s console=%s (%s)", self.booking_id, self.console_id, reason)
        for ch in list(self.channels):
            try:
                ch.close()
            except Exception:
                pass
        await self.session.stop()
        await self.pc.close()
        if ACTIVE_BY_BOOKING.get(self.booking_id) is self:
            ACTIVE_BY_BOOKING.pop(self.booking_id, None)
        if ACTIVE_BY_CONSOLE.get(self.console_id) is self:
            ACTIVE_BY_CONSOLE.pop(self.console_id, None)

    async def close(self, reason: str = "closed", *, lock_held: bool = False) -> None:
        if self.closed:
            return
        if lock_held:
            await self._close_inner(reason)
            return
        async with CONSOLE_LOCKS[self.console_id]:
            await self._close_inner(reason)


async def wait_ice_gathering(pc: RTCPeerConnection, timeout: float = 2.0) -> None:
    if pc.iceGatheringState == "complete":
        return
    done = asyncio.Event()

    @pc.on("icegatheringstatechange")
    def _on_ice() -> None:
        if pc.iceGatheringState == "complete":
            done.set()

    try:
        await asyncio.wait_for(done.wait(), timeout=timeout)
    except asyncio.TimeoutError:
        pass
    finally:
        if hasattr(pc, "remove_listener"):
            try:
                pc.remove_listener("icegatheringstatechange", _on_ice)
            except Exception:
                pass


async def handle_health(_: web.Request) -> web.Response:
    return web.json_response({"status": "ok", "activePeers": len(ACTIVE_BY_BOOKING)})


async def handle_ice_config(request: web.Request) -> web.Response:
    claims = request["stream_claims"]
    servers = build_ice_servers(token_exp=float(claims["exp"]), user_id=claims["userId"])
    return web.json_response({"iceServers": servers})


async def handle_psn_link(request: web.Request) -> web.Response:
    sb_url, sb_key = _require_supabase_cfg()
    user_jwt = _extract_bearer_jwt(request)
    payload = await _read_json_dict(request)

    console_id = _validate_id(payload.get("console_id"), "console_id")
    redirect_url = str(payload.get("redirect_url") or "").strip()
    if not redirect_url:
        return web.json_response({"error": "Missing redirect_url"}, status=400)

    code = (parse_qs(urlparse(redirect_url).query).get("code") or [""])[0].strip()
    if not code:
        return web.json_response({"error": "Missing code in redirect_url"}, status=400)

    psn_device_name = str(payload.get("psn_device_name") or "").strip()
    device_uid = str(payload.get("device_uid") or "").strip()

    http, should_close = _get_http_session(getattr(request, "app", None))
    encoded_cid = quote(console_id, safe="")
    try:
        user_id = await _verify_supabase_user(http, sb_url, sb_key, user_jwt)

        console_q = f"{sb_url}/rest/v1/consoles?id=eq.{encoded_cid}&select=id,host_user_id&limit=1"
        try:
            async with http.get(console_q, headers=_supabase_headers(sb_key)) as resp:
                if resp.status != 200:
                    return web.json_response({"error": "Failed to query consoles"}, status=502)
                rows = await resp.json()
        except (ClientError, asyncio.TimeoutError, ValueError):
            return web.json_response({"error": "Failed to query consoles"}, status=502)
        if not rows:
            return web.json_response({"error": "Console not found"}, status=404)
        if str(rows[0].get("host_user_id") or "") != user_id:
            return web.json_response({"error": "Forbidden: not console owner"}, status=403)

        async with CONSOLE_LOCKS[console_id]:
            access_token, refresh_token, expires_in, psn_account_id = await _sony_exchange_code(code, http=http)

            upsert_url = f"{sb_url}/rest/v1/console_psn_tokens?on_conflict=console_id"
            upsert_body: dict = {
                "console_id": console_id,
                "psn_access_token": access_token,
                "psn_refresh_token": refresh_token,
                "psn_account_id": psn_account_id,
                "expires_at": _iso_utc(time.time() + expires_in),
            }
            if psn_device_name:
                upsert_body["psn_device_name"] = psn_device_name
            if device_uid:
                upsert_body["device_uid"] = device_uid

            async with http.post(
                upsert_url,
                headers=_supabase_headers(sb_key, {"Prefer": "resolution=merge-duplicates,return=minimal"}),
                json=upsert_body,
            ) as resp:
                if resp.status >= 400:
                    return web.json_response({"error": f"Failed to store PSN tokens ({resp.status})"}, status=502)

            patch_url = f"{sb_url}/rest/v1/consoles?id=eq.{encoded_cid}"
            async with http.patch(
                patch_url,
                headers=_supabase_headers(sb_key, {"Prefer": "return=minimal"}),
                json={"psn_linked": True},
            ) as resp:
                if resp.status >= 400:
                    return web.json_response({"error": f"Failed to update console status ({resp.status})"}, status=502)
    finally:
        if should_close:
            await http.close()

    return web.json_response({"ok": True})


async def handle_offer(request: web.Request) -> web.Response:
    claims = request["stream_claims"]
    payload = await _read_json_dict(request)

    sdp = payload.get("sdp")
    sdp_type = payload.get("type")
    if not isinstance(sdp, str) or sdp_type != "offer":
        return web.json_response({"error": "Missing sdp or type='offer'"}, status=400)

    is_host_test = bool(claims.get("isHostTest") is True)
    raw_booking_id = str(payload.get("booking_id") or "").strip()
    if is_host_test and not raw_booking_id:
        raw_booking_id = str(claims["bookingId"])
    raw_console_id = str(payload.get("console_id") or "").strip()
    if not raw_booking_id or not raw_console_id:
        return web.json_response({"error": "Missing booking_id or console_id"}, status=400)

    booking_id = _validate_id(raw_booking_id, "booking_id")
    console_id = _validate_id(raw_console_id, "console_id")

    is_fake_bridge = bool(claims.get("fakeBridge") is True)
    if not is_fake_bridge and (claims["bookingId"] != booking_id or claims["consoleId"] != console_id):
        return web.json_response({"error": "Token scope does not match booking_id/console_id"}, status=403)

    quality_name, quality_cfg = resolve_quality_preset(payload.get("quality"))
    auto_open_default = os.getenv("AUTO_OPEN_GAME", "1").strip().lower() not in ("0", "false", "no")
    auto_open_game = (
        _parse_bool_flag(payload.get("auto_open_game"), auto_open_default)
        and not is_host_test
    )

    token_exp = float(claims["exp"])
    http, should_close = _get_http_session(getattr(request, "app", None))

    try:
        async with CONSOLE_LOCKS[console_id]:
            existing_console = ACTIVE_BY_CONSOLE.get(console_id)
            if existing_console is not None and existing_console.booking_id != booking_id:
                return web.json_response({"error": "Console already has an active session"}, status=409)

            existing_booking = ACTIVE_BY_BOOKING.get(booking_id)
            if existing_booking is not None:
                await existing_booking.close(reason="reconnected", lock_held=True)

            if is_fake_bridge:
                creds = ConsoleCredentials(source="fake-bridge")
            elif resolve_console_psn_credentials is not _ORIG_RESOLVE_PSN:
                psn_token, psn_account_id = await resolve_console_psn_credentials(console_id)
                creds = ConsoleCredentials(psn_token=psn_token, psn_account_id=psn_account_id, source="supabase")
            else:
                creds = await resolve_console_credentials(console_id, http=http)

            now = time.time()
            if token_exp <= now or _is_booking_revoked(booking_id, now) or _is_console_revoked(console_id, now):
                return web.json_response({"error": "Stream token expired or revoked"}, status=401)

            ice_servers = to_rtc_ice_servers(build_ice_servers(token_exp=token_exp, user_id=claims["userId"]))
            pc = RTCPeerConnection(configuration=RTCConfiguration(iceServers=ice_servers))
            active: ActiveSession | None = None

            async def _on_fatal_session(stage: str) -> None:
                if active is not None:
                    await active.close(reason=f"fatal:{stage}")

            session = ChiakiSession(
                psn_token=creds.psn_token,
                psn_account_id=creds.psn_account_id,
                quality=quality_name,
                allow_ps_button=is_host_test,
                auto_open_game=auto_open_game,
                psn_device_name=creds.psn_device_name,
                psn_device_uid=creds.psn_device_uid,
                ps5_host=creds.ps5_host,
                regist_key=creds.regist_key,
                wakeup_key=creds.wakeup_key,
                morning=creds.morning,
                on_fatal=_on_fatal_session,
            )

            active = ActiveSession(
                booking_id=booking_id,
                console_id=console_id,
                exp=token_exp,
                pc=pc,
                session=session,
            )
            PEER_CONNECTIONS.add(pc)
            ACTIVE_BY_BOOKING[booking_id] = active
            ACTIVE_BY_CONSOLE[console_id] = active

            try:
                async def _expire_at_deadline() -> None:
                    await asyncio.sleep(max(0.0, active.exp - time.time()))
                    session._emit_status({
                        "type": "STREAM_FAILED",
                        "stage": "expired",
                        "message": "انتهى وقت الجلسة.",
                    })
                    await active.close(reason="token expired")

                active.expiry_task = asyncio.create_task(_expire_at_deadline())

                disconnect_grace_task: asyncio.Task | None = None

                @pc.on("connectionstatechange")
                async def on_connectionstatechange() -> None:
                    nonlocal disconnect_grace_task
                    state = pc.connectionState
                    log.info("Peer connection state: %s", state)
                    if state == "connected":
                        if disconnect_grace_task and not disconnect_grace_task.done():
                            disconnect_grace_task.cancel()
                            disconnect_grace_task = None
                    elif state == "disconnected":
                        if disconnect_grace_task is None or disconnect_grace_task.done():
                            async def _grace_close() -> None:
                                await asyncio.sleep(5.0)
                                if pc.connectionState == "disconnected":
                                    await active.close(reason="pc disconnected timeout")
                            disconnect_grace_task = asyncio.create_task(_grace_close())
                    elif state in ("failed", "closed"):
                        if disconnect_grace_task and not disconnect_grace_task.done():
                            disconnect_grace_task.cancel()
                        await active.close(reason=f"pc {state}")

                @pc.on("datachannel")
                def on_datachannel(channel) -> None:
                    active.channels.append(channel)
                    if channel.label == "status":
                        session.attach_status_channel(channel)
                        return
                    if channel.label != "gamepad":
                        return

                    @channel.on("message")
                    def on_message(message) -> None:
                        if not isinstance(message, str):
                            return
                        try:
                            state = json.loads(message)
                        except Exception:
                            return
                        if isinstance(state, dict):
                            session.send_gamepad(state)

                try:
                    await pc.setRemoteDescription(RTCSessionDescription(sdp=sdp, type=sdp_type))
                except Exception as exc:
                    raise _json_error(web.HTTPBadRequest, "Invalid SDP offer") from exc

                session_encoder = (
                    SessionH264Encoder(
                        width=quality_cfg["width"],
                        height=quality_cfg["height"],
                        fps=quality_cfg["fps"],
                        min_bps=quality_cfg["webrtc_min_bps"],
                        target_bps=quality_cfg["webrtc_target_bps"],
                        max_bps=quality_cfg["webrtc_max_bps"],
                    )
                    if _h264_pack_supported()
                    else None
                )
                video_track = BridgeVideoTrack(
                    session,
                    width=quality_cfg["width"],
                    height=quality_cfg["height"],
                    fps=quality_cfg["fps"],
                    h264_encoder=session_encoder,
                )
                pc.addTrack(video_track)
                pc.addTrack(BridgeAudioTrack(session))
                _prefer_h264_codec(pc)

                # Negotiate codec capabilities BEFORE starting chiaki-bridge so bitrate & passthrough never race.
                answer = await pc.createAnswer()
                negotiated_h264 = _sdp_negotiated_h264(answer.sdp)
                video_track.set_negotiated_h264(negotiated_h264)
                if session.h264_passthrough and not negotiated_h264:
                    log.warning("Peer did not negotiate H.264; using decode+reencode")
                    session.set_h264_passthrough(False)

                max_bps = max(
                    quality_cfg["webrtc_max_bps"],
                    session.effective_chiaki_bitrate_kbps * 1000 if session.h264_passthrough else 0,
                )
                answer_sdp = _inject_sdp_video_bitrate(
                    answer.sdp,
                    quality_cfg["webrtc_min_bps"],
                    quality_cfg["webrtc_target_bps"],
                    max_bps,
                )
                await pc.setLocalDescription(RTCSessionDescription(sdp=answer_sdp, type=answer.type))

                await session.start()
                if session._stream_failed:
                    last_err = session._status_history[-1].get("message") if session._status_history else "تعذر بدء البث"
                    raise _json_error(web.HTTPBadGateway, str(last_err))

                await wait_ice_gathering(pc)
                return web.json_response(
                    {"sdp": pc.localDescription.sdp, "type": pc.localDescription.type}
                )
            except BaseException:
                await active.close(reason="offer setup aborted", lock_held=True)
                raise
    finally:
        if should_close:
            await http.close()


_ORIG_RESOLVE_PSN = resolve_console_psn_credentials


def _get_native_webrtc_url() -> str:
    return os.getenv("NATIVE_WEBRTC_URL", "http://127.0.0.1:8081").rstrip("/")


async def handle_native_health(request: web.Request) -> web.Response:
    http, should_close = _get_http_session(getattr(request, "app", None))
    url = f"{_get_native_webrtc_url()}/health"
    try:
        async with http.get(url, timeout=ClientTimeout(total=3)) as resp:
            body = await resp.text()
            return web.Response(
                text=body,
                status=resp.status,
                content_type=resp.content_type or "application/json",
            )
    except Exception as exc:
        log.warning("native-webrtc health check failed: %s", exc)
        return web.json_response({"ok": False, "error": "native-webrtc unavailable"}, status=502)
    finally:
        if should_close:
            await http.close()


async def handle_native_offer(request: web.Request) -> web.Response:
    claims = request["stream_claims"]
    payload = await _read_json_dict(request)

    sdp = payload.get("sdp")
    sdp_type = payload.get("type")
    if not isinstance(sdp, str) or sdp_type != "offer":
        return web.json_response({"error": "Missing sdp or type='offer'"}, status=400)

    is_host_test = bool(claims.get("isHostTest") is True)
    raw_booking_id = str(payload.get("booking_id") or "").strip()
    if is_host_test and not raw_booking_id:
        raw_booking_id = str(claims["bookingId"])
    raw_console_id = str(payload.get("console_id") or "").strip()
    if not raw_booking_id or not raw_console_id:
        return web.json_response({"error": "Missing booking_id or console_id"}, status=400)

    booking_id = _validate_id(raw_booking_id, "booking_id")
    console_id = _validate_id(raw_console_id, "console_id")

    is_fake_bridge = bool(claims.get("fakeBridge") is True)
    if not is_fake_bridge and (claims["bookingId"] != booking_id or claims["consoleId"] != console_id):
        return web.json_response({"error": "Token scope does not match booking_id/console_id"}, status=403)

    _, quality_cfg = resolve_quality_preset(payload.get("quality"))
    auto_open_default = os.getenv("AUTO_OPEN_GAME", "1").strip().lower() not in ("0", "false", "no")
    auto_open_game = (
        _parse_bool_flag(payload.get("auto_open_game"), auto_open_default)
        and not is_host_test
    )

    token_exp = float(claims["exp"])
    http, should_close = _get_http_session(getattr(request, "app", None))
    url = f"{_get_native_webrtc_url()}/offer"

    try:
        async with CONSOLE_LOCKS[console_id]:
            existing_console = ACTIVE_BY_CONSOLE.get(console_id)
            if existing_console is not None and existing_console.booking_id != booking_id:
                return web.json_response({"error": "Console already has an active session"}, status=409)

            existing_booking = ACTIVE_BY_BOOKING.get(booking_id)
            if existing_booking is not None:
                await existing_booking.close(reason="switched to native engine", lock_held=True)

            if is_fake_bridge:
                creds = ConsoleCredentials(source="fake-bridge")
            elif resolve_console_psn_credentials is not _ORIG_RESOLVE_PSN:
                psn_token, psn_account_id = await resolve_console_psn_credentials(console_id)
                creds = ConsoleCredentials(psn_token=psn_token, psn_account_id=psn_account_id, source="supabase")
            else:
                creds = await resolve_console_credentials(console_id, http=http)

            now = time.time()
            if token_exp <= now or _is_booking_revoked(booking_id, now) or _is_console_revoked(console_id, now):
                return web.json_response({"error": "Stream token expired or revoked"}, status=401)

            ice_servers = build_ice_servers(token_exp=token_exp, user_id=claims["userId"])
            native_payload = {
                "sdp": sdp,
                "type": sdp_type,
                "booking_id": booking_id,
                "console_id": console_id,
                "exp": token_exp,
                "allow_ps_button": is_host_test,
                "auto_open_game": auto_open_game,
                "ice_servers": ice_servers,
                "quality": {
                    "resolution": quality_cfg["resolution"],
                    "width": quality_cfg["width"],
                    "height": quality_cfg["height"],
                    "fps": quality_cfg["fps"],
                    "chiaki_bitrate_kbps": quality_cfg["chiaki_bitrate_kbps"],
                    "codec": os.getenv("CHIAKI_CODEC", "h264"),
                },
                "credentials": {
                    "psn_token": creds.psn_token,
                    "psn_account_id": creds.psn_account_id,
                    "psn_device_name": creds.psn_device_name,
                    "psn_device_uid": creds.psn_device_uid,
                    "ps5_host": creds.ps5_host,
                    "regist_key": creds.regist_key,
                    "morning": creds.morning,
                },
            }

            try:
                async with http.post(url, json=native_payload, timeout=ClientTimeout(total=15)) as resp:
                    body = await resp.text()
                    return web.Response(
                        text=body,
                        status=resp.status,
                        content_type=resp.content_type or "application/json",
                    )
            except Exception as exc:
                log.warning("native-webrtc offer proxy failed: %s", exc)
                return web.json_response({"error": "native-webrtc unavailable"}, status=502)
    finally:
        if should_close:
            await http.close()


async def handle_native_revoke(request: web.Request) -> web.Response:
    secret = _get_stream_bridge_secret()
    token = _extract_bearer_jwt(request)
    if not secret or not hmac.compare_digest(token.encode("utf-8"), secret.encode("utf-8")):
        raise _json_error(web.HTTPUnauthorized, "Invalid internal secret")

    payload = await _read_json_dict(request)
    booking_id = str(payload.get("bookingId") or payload.get("booking_id") or "").strip()
    console_id = str(payload.get("consoleId") or payload.get("console_id") or "").strip()
    if not booking_id and not console_id:
        return web.json_response({"error": "Missing bookingId or consoleId"}, status=400)

    http, should_close = _get_http_session(getattr(request, "app", None))
    url = f"{_get_native_webrtc_url()}/revoke"
    try:
        async with http.post(
            url,
            json={"booking_id": booking_id, "console_id": console_id},
            timeout=ClientTimeout(total=5),
        ) as resp:
            body = await resp.text()
            return web.Response(
                text=body,
                status=resp.status,
                content_type=resp.content_type or "application/json",
            )
    except Exception as exc:
        log.warning("native-webrtc revoke proxy failed: %s", exc)
        return web.json_response({"ok": False, "error": "native-webrtc unavailable"}, status=502)
    finally:
        if should_close:
            await http.close()


async def handle_internal_revoke(request: web.Request) -> web.Response:
    secret = _get_stream_bridge_secret()
    token = _extract_bearer_jwt(request)
    if not secret or not hmac.compare_digest(token.encode("utf-8"), secret.encode("utf-8")):
        raise _json_error(web.HTTPUnauthorized, "Invalid internal secret")

    payload = await _read_json_dict(request)
    booking_id = str(payload.get("bookingId") or payload.get("booking_id") or "").strip()
    console_id = str(payload.get("consoleId") or payload.get("console_id") or "").strip()
    if not booking_id and not console_id:
        return web.json_response({"error": "Missing bookingId or consoleId"}, status=400)

    raw_exp = payload.get("exp")
    explicit_exp = (
        float(raw_exp)
        if isinstance(raw_exp, (int, float)) and not isinstance(raw_exp, bool) and math.isfinite(float(raw_exp))
        else None
    )

    closed_count = 0
    matched_exp: float | None = None
    revoked_ids: set[str] = set()
    if booking_id:
        revoked_ids.add(booking_id)

    lock_key = console_id or booking_id
    async with CONSOLE_LOCKS[lock_key]:
        targets: dict[int, ActiveSession] = {}
        if booking_id and booking_id in ACTIVE_BY_BOOKING:
            s = ACTIVE_BY_BOOKING[booking_id]
            targets[id(s)] = s
        if console_id and console_id in ACTIVE_BY_CONSOLE:
            s = ACTIVE_BY_CONSOLE[console_id]
            targets[id(s)] = s

        for active in targets.values():
            revoked_ids.add(active.booking_id)
            matched_exp = active.exp if matched_exp is None else max(matched_exp, active.exp)
            await active.close(reason="revoked", lock_held=active.console_id == lock_key)
            closed_count += 1

    now = time.time()
    revoke_exp = explicit_exp if explicit_exp is not None else (matched_exp if matched_exp is not None else now + 86400)
    _prune_revoked_maps(now)
    for bid in revoked_ids:
        REVOKED_BOOKINGS[bid] = max(REVOKED_BOOKINGS.get(bid, 0.0), revoke_exp)
    if console_id and not booking_id:
        REVOKED_CONSOLES[console_id] = max(REVOKED_CONSOLES.get(console_id, 0.0), min(revoke_exp, now + 60.0))

    # Best-effort revoke on native-webrtc sidecar so Go sessions honor backend revocations too.
    http, should_close = _get_http_session(getattr(request, "app", None))
    try:
        async with http.post(
            f"{_get_native_webrtc_url()}/revoke",
            json={"booking_id": booking_id, "console_id": console_id},
            timeout=ClientTimeout(total=3),
        ) as resp:
            if resp.status < 400:
                data = await resp.json()
                closed_count += int(data.get("closed", 0))
    except Exception:
        pass
    finally:
        if should_close:
            await http.close()

    return web.json_response({"ok": True, "closed": closed_count})


async def on_startup(app: web.Application) -> None:
    global _SHARED_HTTP_SESSION
    if _SHARED_HTTP_SESSION is None or _SHARED_HTTP_SESSION.closed:
        _SHARED_HTTP_SESSION = ClientSession(timeout=ClientTimeout(total=15))
    app["http"] = _SHARED_HTTP_SESSION


async def on_shutdown(app: web.Application) -> None:
    global _SHARED_HTTP_SESSION
    sessions = list({id(s): s for s in list(ACTIVE_BY_BOOKING.values()) + list(ACTIVE_BY_CONSOLE.values())}.values())
    if sessions:
        await asyncio.gather(*(s.close(reason="shutdown") for s in sessions), return_exceptions=True)
    coros = [pc.close() for pc in list(PEER_CONNECTIONS)]
    PEER_CONNECTIONS.clear()
    if coros:
        await asyncio.gather(*coros, return_exceptions=True)
    http = app.get("http") if hasattr(app, "get") else None
    if isinstance(http, ClientSession) and not http.closed:
        await http.close()
    if _SHARED_HTTP_SESSION is not None and not _SHARED_HTTP_SESSION.closed:
        await _SHARED_HTTP_SESSION.close()
    _SHARED_HTTP_SESSION = None


def _make_static_handler(file_path: Path, content_type: str):
    async def _serve(_: web.Request) -> web.Response:
        return web.Response(body=file_path.read_bytes(), content_type=content_type)
    return _serve


def create_app() -> web.Application:
    if _is_production() and not _get_stream_bridge_secret():
        raise RuntimeError("STREAM_BRIDGE_SECRET is required in production")

    app = web.Application(middlewares=[cors_middleware, stream_auth_middleware])
    app.router.add_get("/health", handle_health)
    app.router.add_get("/ice-config", handle_ice_config)
    app.router.add_post("/psn/link", handle_psn_link)
    app.router.add_post("/offer", handle_offer)
    app.router.add_post("/internal/revoke", handle_internal_revoke)
    app.router.add_get("/native/health", handle_native_health)
    app.router.add_post("/native/offer", handle_native_offer)
    app.router.add_post("/native/revoke", handle_native_revoke)

    web_dir = _resolve_web_dir()
    if web_dir is not None:
        static_routes = (
            ("/", "index.html", "text/html"),
            ("/index.html", "index.html", "text/html"),
            ("/compare", "compare.html", "text/html"),
            ("/compare.html", "compare.html", "text/html"),
            ("/styles.css", "styles.css", "text/css"),
            ("/config.js", "config.js", "application/javascript"),
            ("/gamepad.js", "gamepad.js", "application/javascript"),
            ("/webrtc.js", "webrtc.js", "application/javascript"),
        )
        for route_path, filename, ctype in static_routes:
            fpath = web_dir / filename
            if fpath.is_file():
                app.router.add_get(route_path, _make_static_handler(fpath, ctype))

    if hasattr(app, "on_startup"):
        app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    return app


if __name__ == "__main__":
    web.run_app(create_app(), host="0.0.0.0", port=8080)
