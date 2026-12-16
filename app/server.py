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
import os
import re
import shutil
import struct
import time
from urllib.parse import parse_qs, quote, urlparse

from aiohttp import ClientSession, ClientTimeout, web
from aiortc import (
    MediaStreamTrack,
    RTCConfiguration,
    RTCIceServer,
    RTCPeerConnection,
    RTCSessionDescription,
)
try:
    from aiortc import RTCRtpSender
    import aiortc.codecs.h264 as _aiortc_h264
except Exception:
    RTCRtpSender = None  # type: ignore[assignment]
    _aiortc_h264 = None
from av import AudioFrame, AudioResampler, CodecContext, Packet, VideoFrame

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("px-bridge")

if _aiortc_h264 is not None:
    _aiortc_h264.MIN_BITRATE = 2_500_000
    _aiortc_h264.DEFAULT_BITRATE = 3_800_000
    _aiortc_h264.MAX_BITRATE = 4_500_000

DEFAULT_CORS_ORIGINS = {"https://pxraid.com"}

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


def _configure_low_latency_h264_encoder() -> None:
    """Tune aiortc's H.264 software encoder (libx264) for zero-latency streaming."""
    if _aiortc_h264 is None or not hasattr(_aiortc_h264, "create_encoder_context"):
        return
    orig_create = _aiortc_h264.create_encoder_context
    if getattr(orig_create, "_px_low_latency_patched", False):
        return

    def _low_latency_create_encoder_context(codec_name: str, width: int, height: int, bitrate: int):
        if codec_name != "libx264":
            return orig_create(codec_name, width, height, bitrate)
        try:
            fps = max(1, int(getattr(_aiortc_h264, "MAX_FRAME_RATE", 60)))
            target_kbps = max(300, int(bitrate // 1000))
            max_cap_kbps = max(target_kbps, int(getattr(_aiortc_h264, "MAX_BITRATE", bitrate) // 1000))
            vbv_maxrate_kbps = min(max_cap_kbps, max(target_kbps, int(target_kbps * 1.1)))
            vbv_bufsize_kbps = max(200, int(vbv_maxrate_kbps * 0.35))

            codec = CodecContext.create(codec_name, "w")
            codec.width = width
            codec.height = height
            codec.bit_rate = bitrate
            codec.bit_rate_tolerance = max(100_000, int(bitrate // 4))
            codec.pix_fmt = "yuv420p"
            codec.framerate = fractions.Fraction(fps, 1)
            codec.time_base = fractions.Fraction(1, 90000)
            codec.max_b_frames = 0
            codec.gop_size = fps * 2
            codec.thread_type = "SLICE"
            codec.options = {
                "profile": "baseline",
                "level": "42" if (width >= 1920 or fps > 30) else "31",
                "preset": os.getenv("WEBRTC_X264_PRESET", "ultrafast"),
                "tune": "zerolatency",
                "x264-params": (
                    f"rc-lookahead=0:sync-lookahead=0:bframes=0:sliced-threads=1:"
                    f"vbv-maxrate={vbv_maxrate_kbps}:vbv-bufsize={vbv_bufsize_kbps}:scenecut=0"
                ),
            }
            codec.open()
            return codec, False
        except Exception as exc:
            log.warning("low-latency h264 encoder config failed, falling back: %s", exc)
            return orig_create(codec_name, width, height, bitrate)

    _low_latency_create_encoder_context._px_low_latency_patched = True  # type: ignore[attr-defined]
    _aiortc_h264.create_encoder_context = _low_latency_create_encoder_context


_configure_low_latency_h264_encoder()


def apply_webrtc_bitrate(min_bps: int, target_bps: int, max_bps: int, fps: int = 60) -> None:
    """Update aiortc H.264 encoder bitrate and framerate bounds for the active quality preset."""
    if _aiortc_h264 is None:
        return
    _configure_low_latency_h264_encoder()
    _aiortc_h264.MIN_BITRATE = int(min_bps)
    _aiortc_h264.DEFAULT_BITRATE = int(target_bps)
    _aiortc_h264.MAX_BITRATE = int(max_bps)
    if hasattr(_aiortc_h264, "MAX_FRAME_RATE"):
        _aiortc_h264.MAX_FRAME_RATE = max(1, int(fps))

PEER_CONNECTIONS: set[RTCPeerConnection] = set()
ACTIVE_BY_BOOKING: dict[str, "ActiveSession"] = {}
ACTIVE_BY_CONSOLE: dict[str, "ActiveSession"] = {}
CONSOLE_LOCKS: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
REVOKED_BOOKINGS: dict[str, float] = {}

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


def _load_psn_token_state() -> dict:
    try:
        with open(PSN_TOKEN_STATE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_psn_token_state(state: dict) -> None:
    try:
        with open(PSN_TOKEN_STATE_PATH, "w", encoding="utf-8") as f:
            json.dump(state, f)
    except Exception as exc:
        log.warning("failed to save PSN token state: %s", exc)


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


async def _sony_refresh_token(refresh_token: str) -> dict | None:
    form = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "scope": PSN_SCOPE,
        "redirect_uri": PSN_REDIRECT_URI,
    }
    try:
        async with ClientSession(timeout=ClientTimeout(total=15)) as http:
            async with http.post(PSN_TOKEN_URL, headers=_psn_basic_headers(), data=form) as resp:
                if resp.status != 200:
                    body = await resp.text()
                    log.warning("PSN token refresh failed (%s): %s", resp.status, body)
                    return None
                return await resp.json()
    except Exception as exc:
        log.warning("PSN token refresh error: %s", exc)
        return None


async def _sony_exchange_code(code: str) -> tuple[str, str, int, str]:
    headers = _psn_basic_headers()
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "scope": PSN_SCOPE,
        "redirect_uri": PSN_REDIRECT_URI,
    }
    async with ClientSession(timeout=ClientTimeout(total=15)) as http:
        async with http.post(PSN_TOKEN_URL, headers=headers, data=form) as resp:
            if resp.status != 200:
                body = await resp.text()
                raise web.HTTPBadRequest(text=json.dumps({"error": f"Sony token exchange failed ({resp.status})", "detail": body}), content_type="application/json")
            token_data = await resp.json()

        access_token = (token_data.get("access_token") or "").strip()
        refresh_token = (token_data.get("refresh_token") or "").strip()
        expires_in = int(token_data.get("expires_in") or 3600)
        if not access_token or not refresh_token:
            raise web.HTTPBadRequest(text=json.dumps({"error": "Missing access_token or refresh_token from Sony"}), content_type="application/json")

        auth_only = {"Authorization": headers["Authorization"]}
        async with http.get(f"{PSN_TOKEN_URL}/{quote(access_token)}", headers=auth_only) as resp:
            if resp.status != 200:
                raise web.HTTPBadRequest(text=json.dumps({"error": f"Sony account lookup failed ({resp.status})"}), content_type="application/json")
            account_info = await resp.json()

    user_id = account_info.get("user_id")
    if user_id is None:
        raise web.HTTPBadRequest(text=json.dumps({"error": "Sony user_id missing"}), content_type="application/json")

    psn_account_id = base64.b64encode(int(user_id).to_bytes(8, "little")).decode("ascii")
    return access_token, refresh_token, expires_in, psn_account_id


def _supabase_cfg() -> tuple[str, str]:
    url = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
    key = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    return url, key


def _supabase_headers(service_key: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    h = {
        "apikey": service_key,
        "Authorization": f"Bearer {service_key}",
        "Content-Type": "application/json",
    }
    if extra:
        h.update(extra)
    return h


def _json_error(exc_cls: type[web.HTTPException], message: str) -> web.HTTPException:
    return exc_cls(text=json.dumps({"error": message}), content_type="application/json")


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


def _prune_revoked_bookings(now: float) -> None:
    expired = [bid for bid, exp in REVOKED_BOOKINGS.items() if exp <= now]
    for bid in expired:
        REVOKED_BOOKINGS.pop(bid, None)


def _is_booking_revoked(booking_id: str, now: float | None = None) -> bool:
    current = time.time() if now is None else now
    _prune_revoked_bookings(current)
    exp = REVOKED_BOOKINGS.get(booking_id)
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
        header = json.loads(_b64url_decode(hdr_b64).decode("utf-8"))
        claims = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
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
    if not isinstance(exp, (int, float)) or isinstance(exp, bool):
        raise _json_error(web.HTTPUnauthorized, "Invalid stream token exp")

    current = time.time() if now is None else now
    if float(exp) <= current:
        raise _json_error(web.HTTPUnauthorized, "Stream token expired")

    if _is_booking_revoked(claims["bookingId"], current):
        raise _json_error(web.HTTPUnauthorized, "Stream token revoked")

    return claims


async def _verify_supabase_user(http: ClientSession, sb_url: str, sb_key: str, user_jwt: str) -> str:
    anon_key = os.getenv("SUPABASE_ANON_KEY", "").strip() or sb_key
    user_headers = {"apikey": anon_key, "Authorization": f"Bearer {user_jwt}"}
    async with http.get(f"{sb_url}/auth/v1/user", headers=user_headers) as resp:
        if resp.status != 200:
            body = await resp.text()
            log.warning("Supabase /auth/v1/user failed (%s): %s", resp.status, body[:300])
            raise _json_error(
                web.HTTPUnauthorized,
                f"Invalid Supabase user token (status={resp.status})",
            )
        user_data = await resp.json()
    user_id = str(user_data.get("id") or "").strip()
    if not user_id:
        raise _json_error(web.HTTPUnauthorized, "Supabase user id missing")
    return user_id


async def resolve_console_psn_credentials(console_id: str) -> tuple[str, str]:
    """Fetch & refresh PSN credentials for a specific console_id from Supabase."""
    sb_url, sb_key = _supabase_cfg()
    if not sb_url or not sb_key:
        raise web.HTTPInternalServerError(text=json.dumps({"error": "Supabase is not configured"}), content_type="application/json")

    async with ClientSession(timeout=ClientTimeout(total=15)) as http:
        q = f"{sb_url}/rest/v1/console_psn_tokens?console_id=eq.{quote(console_id)}&select=psn_access_token,psn_refresh_token,psn_account_id,expires_at"
        async with http.get(q, headers=_supabase_headers(sb_key)) as resp:
            if resp.status != 200:
                raise web.HTTPBadGateway(text=json.dumps({"error": f"Supabase token lookup failed ({resp.status})"}), content_type="application/json")
            rows = await resp.json()

        if not rows:
            raise web.HTTPNotFound(text=json.dumps({"error": "Console PSN tokens not found"}), content_type="application/json")

        row = rows[0]
        access_token = (row.get("psn_access_token") or "").strip()
        refresh_token = (row.get("psn_refresh_token") or "").strip()
        account_id = (row.get("psn_account_id") or "").strip()
        expires_at = _parse_expires_at(row.get("expires_at"))

        if not account_id:
            raise web.HTTPBadRequest(text=json.dumps({"error": "Console psn_account_id missing"}), content_type="application/json")

        now = time.time()
        if (not access_token or now >= (expires_at - 120)) and refresh_token:
            refreshed = await _sony_refresh_token(refresh_token)
            if refreshed and refreshed.get("access_token"):
                access_token = refreshed["access_token"].strip()
                refresh_token = (refreshed.get("refresh_token") or refresh_token).strip()
                expires_in = int(refreshed.get("expires_in") or 3600)
                patch_body = {
                    "psn_access_token": access_token,
                    "psn_refresh_token": refresh_token,
                    "expires_at": _iso_utc(time.time() + expires_in),
                }
                patch_url = f"{sb_url}/rest/v1/console_psn_tokens?console_id=eq.{quote(console_id)}"
                async with http.patch(patch_url, headers=_supabase_headers(sb_key, {"Prefer": "return=minimal"}), json=patch_body) as presp:
                    if presp.status >= 400:
                        log.warning("Failed to update refreshed token in Supabase (%s)", presp.status)

        if not access_token:
            raise web.HTTPBadGateway(text=json.dumps({"error": "Unable to obtain valid PSN access token"}), content_type="application/json")

        return access_token, account_id


async def ensure_psn_access_token() -> str:
    """Return a valid PSN OAuth access token, refreshing via PSN_REFRESH_TOKEN when needed."""
    async with _PSN_TOKEN_LOCK:
        state = _load_psn_token_state()
        access_token = state.get("access_token") or os.getenv("PSN_OAUTH_TOKEN", "").strip()
        refresh_token = state.get("refresh_token") or os.getenv("PSN_REFRESH_TOKEN", "").strip()
        expires_at = float(state.get("expires_at") or 0.0)

        now = time.time()
        # Refresh if missing access token, or if refresh_token is available and token is untracked/expiring
        needs_refresh = (not access_token) or (bool(refresh_token) and now >= (expires_at - 120))
        if not needs_refresh:
            return access_token

        if not refresh_token:
            return access_token

        data = await _sony_refresh_token(refresh_token)
        if not data:
            return access_token

        new_access = (data.get("access_token") or "").strip()
        if not new_access:
            return access_token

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


def _push_latest(queue: asyncio.Queue, item) -> None:
    if queue.full():
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
    try:
        queue.put_nowait(item)
    except asyncio.QueueFull:
        pass


def _clamp_i16(val: float) -> int:
    scaled = int(round(max(-1.0, min(1.0, float(val))) * 32767))
    return max(-32767, min(32767, scaled))


def _clamp_u8(val: float) -> int:
    scaled = int(round(max(0.0, min(1.0, float(val))) * 255))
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
    min_kbps = max(100, min_bps // 1000)
    start_kbps = max(min_kbps, target_bps // 1000)
    max_kbps = max(start_kbps, max_bps // 1000)
    lines = sdp.splitlines()
    out: list[str] = []
    in_video = False
    has_b_as = False
    h264_pts: set[str] = set()

    for line in lines:
        if line.startswith("m=video "):
            in_video = True
            has_b_as = False
            out.append(line)
            continue
        if line.startswith("m=") and not line.startswith("m=video "):
            if in_video and not has_b_as:
                out.append(f"b=AS:{max_kbps}")
            in_video = False
        if in_video:
            if line.startswith("b=AS:"):
                has_b_as = True
                out.append(f"b=AS:{max_kbps}")
                continue
            m = re.match(r"^a=rtpmap:(\d+)\s+H264/", line, re.IGNORECASE)
            if m:
                h264_pts.add(m.group(1))
            if line.startswith("a=fmtp:"):
                pt = line[7:].split(" ", 1)[0]
                if pt in h264_pts and "x-google-max-bitrate" not in line:
                    line = (
                        f"{line};x-google-min-bitrate={min_kbps}"
                        f";x-google-start-bitrate={start_kbps}"
                        f";x-google-max-bitrate={max_kbps}"
                    )
        out.append(line)

    if in_video and not has_b_as:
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
            "message": "تم العثور على جهاز PlayStation...",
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
            "message": "جاري إيقاظ الجهاز والتواصل مع سيرفرات سوني...",
            "progress": 55,
        }
    if "ctrl connected" in low or "punching hole" in low:
        return {
            "type": "STATUS",
            "stage": "opening_stream",
            "message": "جاري فتح مسار البث المباشر...",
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


class ChiakiSession:
    """Manages chiaki-bridge (libchiaki) subprocess, A/V decoding, status events, and gamepad input."""

    def __init__(
        self,
        psn_token: str = "",
        psn_account_id: str = "",
        quality: str = "balanced",
        allow_ps_button: bool = False,
        auto_open_game: bool = True,
    ) -> None:
        self.proc: asyncio.subprocess.Process | None = None
        self.psn_token = psn_token.strip() or os.getenv("PSN_OAUTH_TOKEN", "").strip()
        self.psn_refresh_token = "" if psn_token else os.getenv("PSN_REFRESH_TOKEN", "").strip()
        self.psn_account_id = psn_account_id.strip() or os.getenv("PSN_ACCOUNT_ID", "").strip()
        self._explicit_psn = bool(psn_token.strip() and psn_account_id.strip())
        self.ps5_host = os.getenv("PS5_HOST", "").strip()
        self.regist_key = os.getenv("PS5_REGIST_KEY", "").strip()
        self.wakeup_key = os.getenv("PS5_WAKEUP_KEY", "").strip()

        self.quality_name, self.quality_cfg = resolve_quality_preset(quality)
        self.allow_ps_button = bool(allow_ps_button)
        self.auto_open_game = bool(auto_open_game) and not self.allow_ps_button

        raw_codec = os.getenv("CHIAKI_CODEC", "h264").strip().lower()
        self.chiaki_codec = "h265" if raw_codec in ("h265", "hevc") else "h264"
        self._decoder_name = "hevc" if self.chiaki_codec == "h265" else "h264"
        self.h264_passthrough = _is_h264_passthrough_enabled(self.chiaki_codec)
        self.effective_chiaki_bitrate_kbps = self._resolve_chiaki_bitrate_kbps()

        self.video_queue: asyncio.Queue[VideoFrame | Packet] = asyncio.Queue(maxsize=1)
        self.audio_queue: asyncio.Queue[AudioFrame] = asyncio.Queue(maxsize=20)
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

    def set_h264_passthrough(self, enabled: bool) -> None:
        want = bool(enabled) and _is_h264_passthrough_enabled(self.chiaki_codec)
        if not want:
            self._ensure_video_decoder()
        self.h264_passthrough = want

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

    def attach_status_channel(self, channel) -> None:
        self._status_channels.append(channel)

        def _flush() -> None:
            for ev in list(self._status_history):
                try:
                    channel.send(json.dumps(ev, ensure_ascii=False))
                except Exception:
                    break

        if getattr(channel, "readyState", None) == "open":
            _flush()
        elif hasattr(channel, "on"):
            @channel.on("open")
            def _on_open() -> None:
                _flush()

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
            # Send a single short Cross (X) press so a highlighted game on PS5 home launches automatically
            self.send_gamepad({"btns": [1]}, mark_manual=False)
            await asyncio.sleep(0.12)
            if not self._stopping and not self._saw_manual_input:
                self.send_gamepad({"btns": [0]}, mark_manual=False)
        except asyncio.CancelledError:
            pass

    async def start(self) -> None:
        bridge_bin = shutil.which("chiaki-bridge")
        has_psn = bool((self.psn_token or self.psn_refresh_token) and self.psn_account_id)
        has_local = bool(self.ps5_host and self.regist_key)
        if not bridge_bin or (not has_psn and not has_local):
            log.info("chiaki-bridge standby (set PSN_OAUTH_TOKEN/PSN_REFRESH_TOKEN+PSN_ACCOUNT_ID or PS5_HOST+PS5_REGIST_KEY)")
            return

        self._emit_status({
            "type": "STATUS",
            "stage": "starting",
            "message": "جاري البحث عن جهاز PlayStation...",
            "progress": 15,
        })

        child_env = os.environ.copy()
        child_env["CHIAKI_RESOLUTION"] = str(self.quality_cfg["resolution"])
        child_env["CHIAKI_FPS"] = str(self.quality_cfg["fps"])
        child_env["CHIAKI_BITRATE"] = str(self.effective_chiaki_bitrate_kbps)
        child_env["CHIAKI_CODEC"] = self.chiaki_codec
        child_env["CHIAKI_AUDIO_BUFFER_SIZE"] = os.getenv("CHIAKI_AUDIO_BUFFER_SIZE", "19200")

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
            child_env["PSN_OAUTH_TOKEN"] = fresh_token
            child_env["PSN_ACCOUNT_ID"] = self.psn_account_id

        if not has_psn and has_local:
            chiaki_cli = shutil.which("chiaki") or shutil.which("chiaki-cli")
            wake_key = self.wakeup_key or self.regist_key
            if chiaki_cli and wake_key:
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
            if not self._stopping and not self._stream_ready and not self._stream_failed:
                self._emit_status({
                    "type": "STREAM_FAILED",
                    "stage": "process_exited",
                    "message": "توقفت جلسة الاتصال بجهاز PlayStation قبل بدء البث. اضغط إعادة المحاولة.",
                })
        except asyncio.CancelledError:
            pass

    async def _read_stdout(self) -> None:
        assert self.proc and self.proc.stdout
        try:
            while True:
                header = await self.proc.stdout.readexactly(5)
                pkt_type = chr(header[0])
                (length,) = struct.unpack("<I", header[1:5])
                payload = await self.proc.stdout.readexactly(length) if length else b""

                if pkt_type == "V":
                    if self.h264_passthrough:
                        self._passthrough_video(payload)
                    else:
                        self._decode_video(payload)
                    # Yield so BridgeVideoTrack.recv() / RTP sender can consume the latest frame immediately.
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
        nalus = _split_annexb_nalus(payload)
        if not nalus:
            return None, False

        has_sps = False
        has_pps = False
        has_idr = False
        has_vcl = False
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
            return None, False

        au_bytes = payload
        if has_idr or not self._emitted_first_au:
            prefix = bytearray()
            if not has_sps and self._cached_sps is not None:
                prefix += b"\x00\x00\x00\x01" + self._cached_sps
            if not has_pps and self._cached_pps is not None:
                prefix += b"\x00\x00\x00\x01" + self._cached_pps
            if prefix:
                au_bytes = bytes(prefix) + payload

        self._emitted_first_au = True
        return au_bytes, has_idr

    def _passthrough_video(self, payload: bytes) -> None:
        au_bytes, is_keyframe = self._prepare_h264_passthrough_au(payload)
        if au_bytes is None:
            return
        if self.video_queue.full() and self._queued_is_keyframe and not is_keyframe:
            # Preserve an unconsumed IDR keyframe rather than dropping it for a P-frame.
            return
        _push_latest(self.video_queue, Packet(au_bytes))
        self._queued_is_keyframe = is_keyframe
        self._mark_stream_ready()

    def _decode_video(self, payload: bytes) -> None:
        self._ensure_video_decoder()
        assert self._video_decoder is not None
        try:
            for frame in self._video_decoder.decode(Packet(payload)):
                _push_latest(self.video_queue, frame)
                self._queued_is_keyframe = False
                self._mark_stream_ready()
        except Exception:
            pass

    def _decode_audio(self, payload: bytes) -> None:
        try:
            for frame in self._audio_decoder.decode(Packet(payload)):
                for resampled in self._resampler.resample(frame):
                    _push_latest(self.audio_queue, resampled)
        except Exception:
            pass

    def build_gamepad_mask(self, state: dict) -> int:
        btns_arr = state.get("btns") or []
        mask = 0
        for idx, bit in GAMEPAD_BUTTON_MAP:
            if idx < len(btns_arr) and btns_arr[idx]:
                mask |= bit
        if state.get("touchpad"):
            mask |= CHIAKI_BUTTON_TOUCHPAD
        if not self.allow_ps_button:
            # Mandatory backend block on PS (Home) and Share (Create) for renters
            mask &= ~(CHIAKI_BUTTON_PS | CHIAKI_BUTTON_SHARE)
        else:
            # Even in Host Test Mode, block Share while permitting PS so host can launch games
            mask &= ~CHIAKI_BUTTON_SHARE
        return mask

    def send_gamepad(self, state: dict, *, mark_manual: bool = True) -> None:
        if mark_manual:
            self._saw_manual_input = True
        if not self.proc or not self.proc.stdin or self.proc.stdin.is_closing():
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
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

        if self.proc and self.proc.returncode is None:
            if self.proc.stdin and not self.proc.stdin.is_closing():
                self.proc.stdin.close()
            self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                self.proc.kill()
        self.proc = None


class BridgeVideoTrack(MediaStreamTrack):
    kind = "video"

    def __init__(self, session: ChiakiSession, width: int = 1280, height: int = 720, fps: int = 60) -> None:
        super().__init__()
        self.session = session
        self.width = width
        self.height = height
        self.fps = fps
        self._start: float | None = None
        self._pts = 0
        self._time_base = fractions.Fraction(1, 90000)

    def _make_black_frame(self) -> VideoFrame:
        frame = VideoFrame(width=self.width, height=self.height, format="yuv420p")
        # Y=0, U=128, V=128 produces pure black in YUV420p (all-zero YUV renders bright green)
        for idx, plane in enumerate(frame.planes):
            fill_byte = b"\x00" if idx == 0 else b"\x80"
            plane.update(fill_byte * plane.buffer_size)
        return frame

    def _next_pts(self) -> int:
        now = time.monotonic()
        if self._start is None:
            self._start = now
        pts = int((now - self._start) * 90000)
        if pts <= self._pts:
            pts = self._pts + 1
        self._pts = pts
        return pts

    async def recv(self) -> VideoFrame | Packet:
        while True:
            try:
                item = await asyncio.wait_for(self.session.video_queue.get(), timeout=0.5)
                self.session._queued_is_keyframe = False
                break
            except asyncio.TimeoutError:
                if (
                    self.session.h264_passthrough
                    and not self.session._stopping
                    and getattr(self, "readyState", "live") == "live"
                ):
                    # Avoid triggering libx264 encoder initialization while waiting for H.264 packets.
                    continue
                item = self._make_black_frame()
                break
        pts = self._next_pts()
        item.pts = pts
        if isinstance(item, Packet):
            item.dts = pts
        item.time_base = self._time_base
        return item


class BridgeAudioTrack(MediaStreamTrack):
    kind = "audio"

    def __init__(self, session: ChiakiSession, sample_rate: int = 48000, samples: int = 960) -> None:
        super().__init__()
        self.session = session
        self.sample_rate = sample_rate
        self.samples = samples
        self._start: float | None = None
        self._pts = 0
        self._time_base = fractions.Fraction(1, sample_rate)

    async def recv(self) -> AudioFrame:
        try:
            frame = await asyncio.wait_for(self.session.audio_queue.get(), timeout=0.025)
            if self._start is None:
                self._start = time.monotonic()
            self._pts += frame.samples
            frame.pts = self._pts
            frame.time_base = self._time_base
            return frame
        except asyncio.TimeoutError:
            if self._start is None:
                self._start = time.monotonic()
            self._pts += self.samples
            frame = AudioFrame(format="s16", layout="stereo", samples=self.samples)
            frame.sample_rate = self.sample_rate
            frame.pts = self._pts
            frame.time_base = self._time_base
            for plane in frame.planes:
                plane.update(bytes(plane.buffer_size))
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

    if allowed:
        resp.headers["Access-Control-Allow-Origin"] = origin
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    resp.headers["Vary"] = "Origin"
    return resp


@web.middleware
async def stream_auth_middleware(request: web.Request, handler) -> web.StreamResponse:
    if request.path in ("/offer", "/ice-config"):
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

    async def close(self, reason: str = "closed") -> None:
        if self.closed:
            return
        self.closed = True
        if ACTIVE_BY_BOOKING.get(self.booking_id) is self:
            ACTIVE_BY_BOOKING.pop(self.booking_id, None)
        if ACTIVE_BY_CONSOLE.get(self.console_id) is self:
            ACTIVE_BY_CONSOLE.pop(self.console_id, None)
        PEER_CONNECTIONS.discard(self.pc)

        current = asyncio.current_task()
        if self.expiry_task and self.expiry_task is not current and not self.expiry_task.done():
            self.expiry_task.cancel()

        log.info("Closing session booking=%s console=%s (%s)", self.booking_id, self.console_id, reason)
        for ch in self.channels:
            try:
                ch.close()
            except Exception:
                pass
        await self.session.stop()
        await self.pc.close()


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


async def handle_health(_: web.Request) -> web.Response:
    return web.json_response({"status": "ok", "activePeers": len(PEER_CONNECTIONS)})


async def handle_ice_config(request: web.Request) -> web.Response:
    claims = request["stream_claims"]
    servers = build_ice_servers(token_exp=float(claims["exp"]), user_id=claims["userId"])
    return web.json_response({"iceServers": servers})


async def handle_psn_link(request: web.Request) -> web.Response:
    sb_url, sb_key = _require_supabase_cfg()
    user_jwt = _extract_bearer_jwt(request)

    try:
        payload = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON body"}, status=400)
    if not isinstance(payload, dict):
        return web.json_response({"error": "Invalid JSON body"}, status=400)

    console_id = str(payload.get("console_id") or "").strip()
    redirect_url = str(payload.get("redirect_url") or "").strip()
    if not console_id or not redirect_url:
        return web.json_response({"error": "Missing console_id or redirect_url"}, status=400)

    code = (parse_qs(urlparse(redirect_url).query).get("code") or [""])[0].strip()
    if not code:
        return web.json_response({"error": "Missing code in redirect_url"}, status=400)

    async with ClientSession(timeout=ClientTimeout(total=15)) as http:
        # 1. Verify Supabase user JWT
        user_id = await _verify_supabase_user(http, sb_url, sb_key, user_jwt)

        # 2. Verify console ownership
        console_q = f"{sb_url}/rest/v1/consoles?id=eq.{quote(console_id, safe='')}&select=id,host_user_id"
        async with http.get(console_q, headers=_supabase_headers(sb_key)) as resp:
            if resp.status != 200:
                return web.json_response({"error": "Failed to query consoles"}, status=502)
            rows = await resp.json()
        if not rows:
            return web.json_response({"error": "Console not found"}, status=404)
        if str(rows[0].get("host_user_id") or "") != user_id:
            return web.json_response({"error": "Forbidden: not console owner"}, status=403)

    # 3. Exchange Sony OAuth code for tokens & account_id
    access_token, refresh_token, expires_in, psn_account_id = await _sony_exchange_code(code)

    # 4. Upsert into public.console_psn_tokens & mark console psn_linked = true
    async with ClientSession(timeout=ClientTimeout(total=15)) as http:
        upsert_url = f"{sb_url}/rest/v1/console_psn_tokens?on_conflict=console_id"
        upsert_body = {
            "console_id": console_id,
            "psn_access_token": access_token,
            "psn_refresh_token": refresh_token,
            "psn_account_id": psn_account_id,
            "expires_at": _iso_utc(time.time() + expires_in),
        }
        async with http.post(
            upsert_url,
            headers=_supabase_headers(sb_key, {"Prefer": "resolution=merge-duplicates,return=minimal"}),
            json=upsert_body,
        ) as resp:
            if resp.status >= 400:
                return web.json_response({"error": f"Failed to store PSN tokens ({resp.status})"}, status=502)

        patch_url = f"{sb_url}/rest/v1/consoles?id=eq.{quote(console_id)}"
        async with http.patch(
            patch_url,
            headers=_supabase_headers(sb_key, {"Prefer": "return=minimal"}),
            json={"psn_linked": True},
        ) as resp:
            if resp.status >= 400:
                return web.json_response({"error": f"Failed to update console status ({resp.status})"}, status=502)

    return web.json_response({"ok": True})


async def handle_offer(request: web.Request) -> web.Response:
    claims = request["stream_claims"]

    try:
        payload = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON body"}, status=400)
    if not isinstance(payload, dict):
        return web.json_response({"error": "Invalid JSON body"}, status=400)

    sdp = payload.get("sdp")
    sdp_type = payload.get("type")
    if not isinstance(sdp, str) or sdp_type != "offer":
        return web.json_response({"error": "Missing sdp or type='offer'"}, status=400)

    is_host_test = bool(claims.get("isHostTest") is True)
    booking_id = str(payload.get("booking_id") or "").strip()
    if is_host_test and not booking_id:
        booking_id = str(claims["bookingId"])
    console_id = str(payload.get("console_id") or "").strip()
    if not booking_id or not console_id:
        return web.json_response({"error": "Missing booking_id or console_id"}, status=400)

    if claims["bookingId"] != booking_id or claims["consoleId"] != console_id:
        return web.json_response({"error": "Token scope does not match booking_id/console_id"}, status=403)

    quality_name, quality_cfg = resolve_quality_preset(payload.get("quality"))
    auto_open_default = os.getenv("AUTO_OPEN_GAME", "1").strip().lower() not in ("0", "false", "no")
    auto_open_game = (
        bool(payload.get("auto_open_game", auto_open_default))
        and not is_host_test
    )

    token_exp = float(claims["exp"])

    async with CONSOLE_LOCKS[console_id]:
        existing_console = ACTIVE_BY_CONSOLE.get(console_id)
        if existing_console is not None and existing_console.booking_id != booking_id:
            return web.json_response({"error": "Console already has an active session"}, status=409)

        existing_booking = ACTIVE_BY_BOOKING.get(booking_id)
        if existing_booking is not None:
            await existing_booking.close(reason="reconnected")

        psn_token, psn_account_id = await resolve_console_psn_credentials(console_id)

        apply_webrtc_bitrate(
            quality_cfg["webrtc_min_bps"],
            quality_cfg["webrtc_target_bps"],
            quality_cfg["webrtc_max_bps"],
            fps=quality_cfg["fps"],
        )

        ice_servers = to_rtc_ice_servers(build_ice_servers(token_exp=token_exp, user_id=claims["userId"]))
        pc = RTCPeerConnection(configuration=RTCConfiguration(iceServers=ice_servers))
        session = ChiakiSession(
            psn_token=psn_token,
            psn_account_id=psn_account_id,
            quality=quality_name,
            allow_ps_button=is_host_test,
            auto_open_game=auto_open_game,
        )
        await session.start()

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

        async def _expire_at_deadline() -> None:
            await asyncio.sleep(max(0.0, active.exp - time.time()))
            await active.close(reason="token expired")

        active.expiry_task = asyncio.create_task(_expire_at_deadline())

        @pc.on("connectionstatechange")
        async def on_connectionstatechange() -> None:
            log.info("Peer connection state: %s", pc.connectionState)
            if pc.connectionState in ("failed", "closed", "disconnected"):
                await active.close(reason=f"pc {pc.connectionState}")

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
            pc.addTrack(
                BridgeVideoTrack(
                    session,
                    width=quality_cfg["width"],
                    height=quality_cfg["height"],
                    fps=quality_cfg["fps"],
                )
            )
            pc.addTrack(BridgeAudioTrack(session))
            _prefer_h264_codec(pc)

            answer = await pc.createAnswer()
            if session.h264_passthrough and not _sdp_negotiated_h264(answer.sdp):
                log.warning("Peer did not negotiate H.264; falling back to decode+reencode")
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
            await wait_ice_gathering(pc)
        except Exception:
            await active.close(reason="offer negotiation failed")
            raise

    return web.json_response(
        {"sdp": pc.localDescription.sdp, "type": pc.localDescription.type}
    )


async def handle_internal_revoke(request: web.Request) -> web.Response:
    secret = _get_stream_bridge_secret()
    token = _extract_bearer_jwt(request)
    if not secret or not hmac.compare_digest(token.encode("utf-8"), secret.encode("utf-8")):
        raise _json_error(web.HTTPUnauthorized, "Invalid internal secret")

    try:
        payload = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON body"}, status=400)
    if not isinstance(payload, dict):
        return web.json_response({"error": "Invalid JSON body"}, status=400)

    booking_id = str(payload.get("bookingId") or payload.get("booking_id") or "").strip()
    console_id = str(payload.get("consoleId") or payload.get("console_id") or "").strip()
    if not booking_id and not console_id:
        return web.json_response({"error": "Missing bookingId or consoleId"}, status=400)

    targets: dict[int, ActiveSession] = {}
    if booking_id and booking_id in ACTIVE_BY_BOOKING:
        s = ACTIVE_BY_BOOKING[booking_id]
        targets[id(s)] = s
    if console_id and console_id in ACTIVE_BY_CONSOLE:
        s = ACTIVE_BY_CONSOLE[console_id]
        targets[id(s)] = s

    matched_exp: float | None = None
    revoked_ids: set[str] = set()
    if booking_id:
        revoked_ids.add(booking_id)

    for active in targets.values():
        revoked_ids.add(active.booking_id)
        matched_exp = active.exp if matched_exp is None else max(matched_exp, active.exp)
        await active.close(reason="revoked")

    raw_exp = payload.get("exp")
    if isinstance(raw_exp, (int, float)) and not isinstance(raw_exp, bool):
        revoke_exp = float(raw_exp)
    elif matched_exp is not None:
        revoke_exp = matched_exp
    else:
        revoke_exp = time.time() + 86400

    _prune_revoked_bookings(time.time())
    for bid in revoked_ids:
        REVOKED_BOOKINGS[bid] = max(REVOKED_BOOKINGS.get(bid, 0.0), revoke_exp)

    return web.json_response({"ok": True, "closed": len(targets)})


async def on_shutdown(_: web.Application) -> None:
    sessions = list({id(s): s for s in list(ACTIVE_BY_BOOKING.values()) + list(ACTIVE_BY_CONSOLE.values())}.values())
    if sessions:
        await asyncio.gather(*(s.close(reason="shutdown") for s in sessions), return_exceptions=True)
    coros = [pc.close() for pc in list(PEER_CONNECTIONS)]
    PEER_CONNECTIONS.clear()
    if coros:
        await asyncio.gather(*coros, return_exceptions=True)


def create_app() -> web.Application:
    is_prod = os.getenv("ENV", "production").strip().lower() not in ("dev", "development", "test", "local")
    if is_prod and not _get_stream_bridge_secret():
        raise RuntimeError("STREAM_BRIDGE_SECRET is required in production")

    app = web.Application(middlewares=[cors_middleware, stream_auth_middleware])
    app.router.add_get("/health", handle_health)
    app.router.add_get("/ice-config", handle_ice_config)
    app.router.add_post("/psn/link", handle_psn_link)
    app.router.add_post("/offer", handle_offer)
    app.router.add_post("/internal/revoke", handle_internal_revoke)
    app.on_shutdown.append(on_shutdown)
    return app


if __name__ == "__main__":
    web.run_app(create_app(), host="0.0.0.0", port=8080)
