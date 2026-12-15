import asyncio
import base64
from datetime import datetime, timezone
import fractions
import json
import logging
import os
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
from av import AudioFrame, AudioResampler, CodecContext, Packet, VideoFrame

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("px-bridge")

DEFAULT_CORS_ORIGINS = {
    "https://ps5-webrtc-bridge.pages.dev",
    "https://pxraid.com",
    "https://www.pxraid.com",
    "http://localhost:8080",
    "http://127.0.0.1:8080",
}

# Standard W3C Gamepad button index -> ChiakiControllerButton bitmask (controller.h)
GAMEPAD_BUTTON_MAP: tuple[tuple[int, int], ...] = (
    (0, 1 << 0),   # Cross
    (1, 1 << 1),   # Circle (Moon)
    (2, 1 << 2),   # Square (Box)
    (3, 1 << 3),   # Triangle (Pyramid)
    (4, 1 << 8),   # L1
    (5, 1 << 9),   # R1
    (8, 1 << 13),  # Share
    (9, 1 << 12),  # Options
    (10, 1 << 10), # L3
    (11, 1 << 11), # R3
    (12, 1 << 6),  # D-Pad Up
    (13, 1 << 7),  # D-Pad Down
    (14, 1 << 4),  # D-Pad Left
    (15, 1 << 5),  # D-Pad Right
    (16, 1 << 15), # PS
)

PEER_CONNECTIONS: set[RTCPeerConnection] = set()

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


async def _verify_supabase_user(http: ClientSession, sb_url: str, sb_key: str, user_jwt: str) -> str:
    user_headers = {"apikey": sb_key, "Authorization": f"Bearer {user_jwt}"}
    async with http.get(f"{sb_url}/auth/v1/user", headers=user_headers) as resp:
        if resp.status != 200:
            raise _json_error(web.HTTPUnauthorized, "Invalid Supabase user token")
        user_data = await resp.json()
    user_id = str(user_data.get("id") or "").strip()
    if not user_id:
        raise _json_error(web.HTTPUnauthorized, "Supabase user id missing")
    return user_id


async def _authorize_console_stream(
    http: ClientSession, sb_url: str, sb_key: str, user_id: str, console_id: str
) -> None:
    safe_cid = quote(console_id, safe="")
    safe_uid = quote(user_id, safe="")

    # Allow console owner (host_user_id) to test their own console
    console_q = f"{sb_url}/rest/v1/consoles?id=eq.{safe_cid}&select=id,host_user_id&limit=1"
    async with http.get(console_q, headers=_supabase_headers(sb_key)) as resp:
        if resp.status == 400:
            raise _json_error(web.HTTPBadRequest, "Invalid console_id")
        if resp.status != 200:
            raise _json_error(web.HTTPBadGateway, "Failed to query consoles")
        console_rows = await resp.json()

    if console_rows and str(console_rows[0].get("host_user_id") or "") == user_id:
        return

    # Otherwise require an active booking for this user on this console right now
    now_iso = quote(datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), safe="")
    booking_q = (
        f"{sb_url}/rest/v1/bookings"
        f"?user_id=eq.{safe_uid}"
        f"&console_id=eq.{safe_cid}"
        f"&status=eq.active"
        f"&start_at=lte.{now_iso}"
        f"&expires_at=gt.{now_iso}"
        f"&select=id&limit=1"
    )
    async with http.get(booking_q, headers=_supabase_headers(sb_key)) as resp:
        if resp.status == 400:
            raise _json_error(web.HTTPBadRequest, "Invalid console_id")
        if resp.status != 200:
            raise _json_error(web.HTTPBadGateway, "Failed to query bookings")
        booking_rows = await resp.json()

    if not booking_rows:
        raise _json_error(web.HTTPForbidden, "Forbidden: active booking or console ownership required")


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
    raw = os.getenv("CORS_ORIGINS", "")
    extra = {o.strip().rstrip("/") for o in raw.split(",") if o.strip()}
    return DEFAULT_CORS_ORIGINS | extra


def build_ice_servers() -> list[dict]:
    servers: list[dict] = [{"urls": ["stun:stun.l.google.com:19302"]}]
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


class ChiakiSession:
    """Manages chiaki-bridge (libchiaki) subprocess, A/V decoding, and gamepad input."""

    def __init__(self, psn_token: str = "", psn_account_id: str = "") -> None:
        self.proc: asyncio.subprocess.Process | None = None
        self.psn_token = psn_token.strip() or os.getenv("PSN_OAUTH_TOKEN", "").strip()
        self.psn_refresh_token = "" if psn_token else os.getenv("PSN_REFRESH_TOKEN", "").strip()
        self.psn_account_id = psn_account_id.strip() or os.getenv("PSN_ACCOUNT_ID", "").strip()
        self._explicit_psn = bool(psn_token.strip() and psn_account_id.strip())
        self.ps5_host = os.getenv("PS5_HOST", "").strip()
        self.regist_key = os.getenv("PS5_REGIST_KEY", "").strip()
        self.wakeup_key = os.getenv("PS5_WAKEUP_KEY", "").strip()
        self.video_queue: asyncio.Queue[VideoFrame] = asyncio.Queue(maxsize=4)
        self.audio_queue: asyncio.Queue[AudioFrame] = asyncio.Queue(maxsize=16)
        self._tasks: list[asyncio.Task] = []
        self._video_decoder = CodecContext.create("h264", "r")
        self._audio_decoder = CodecContext.create("opus", "r")
        self._audio_decoder.sample_rate = 48000
        self._audio_decoder.layout = "stereo"
        self._resampler = AudioResampler(format="s16", layout="stereo", rate=48000)

    async def start(self) -> None:
        bridge_bin = shutil.which("chiaki-bridge")
        has_psn = bool((self.psn_token or self.psn_refresh_token) and self.psn_account_id)
        has_local = bool(self.ps5_host and self.regist_key)
        if not bridge_bin or (not has_psn and not has_local):
            log.info("chiaki-bridge standby (set PSN_OAUTH_TOKEN/PSN_REFRESH_TOKEN+PSN_ACCOUNT_ID or PS5_HOST+PS5_REGIST_KEY)")
            return

        child_env = os.environ.copy()
        if has_psn:
            fresh_token = self.psn_token if self._explicit_psn else await ensure_psn_access_token()
            if not fresh_token:
                log.warning("PSN access token unavailable after refresh")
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
            log.info("chiaki-bridge started (pid=%s)", self.proc.pid)
            self._tasks.append(asyncio.create_task(self._read_stdout()))
            self._tasks.append(asyncio.create_task(self._read_stderr()))
        except Exception as exc:
            log.warning("failed to start chiaki-bridge: %s", exc)
            self.proc = None

    async def _read_stderr(self) -> None:
        assert self.proc and self.proc.stderr
        try:
            while True:
                line = await self.proc.stderr.readline()
                if not line:
                    break
                log.info("%s", line.decode("utf-8", errors="replace").rstrip())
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
                    self._decode_video(payload)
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

    def _decode_video(self, payload: bytes) -> None:
        try:
            for frame in self._video_decoder.decode(Packet(payload)):
                _push_latest(self.video_queue, frame)
        except Exception:
            pass

    def _decode_audio(self, payload: bytes) -> None:
        try:
            for frame in self._audio_decoder.decode(Packet(payload)):
                for resampled in self._resampler.resample(frame):
                    _push_latest(self.audio_queue, resampled)
        except Exception:
            pass

    def send_gamepad(self, state: dict) -> None:
        if not self.proc or not self.proc.stdin or self.proc.stdin.is_closing():
            return

        btns_arr = state.get("btns") or []
        mask = 0
        for idx, bit in GAMEPAD_BUTTON_MAP:
            if idx < len(btns_arr) and btns_arr[idx]:
                mask |= bit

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

    def __init__(self, session: ChiakiSession, width: int = 1280, height: int = 720, fps: int = 30) -> None:
        super().__init__()
        self.session = session
        self.width = width
        self.height = height
        self.fps = fps
        self._start: float | None = None
        self._pts = 0
        self._time_base = fractions.Fraction(1, 90000)

    async def recv(self) -> VideoFrame:
        try:
            frame = await asyncio.wait_for(self.session.video_queue.get(), timeout=0.5)
            if self._start is None:
                self._start = time.monotonic()
            self._pts = int((time.monotonic() - self._start) * 90000)
            frame.pts = self._pts
            frame.time_base = self._time_base
            return frame
        except asyncio.TimeoutError:
            if self._start is None:
                self._start = time.monotonic()
            self._pts += int(90000 / self.fps)
            frame = VideoFrame(width=self.width, height=self.height, format="yuv420p")
            for plane in frame.planes:
                plane.update(bytes(plane.buffer_size))
            frame.pts = self._pts
            frame.time_base = self._time_base
            return frame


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
            frame = await asyncio.wait_for(self.session.audio_queue.get(), timeout=0.05)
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
    allowed = get_allowed_origins()
    allow_origin = origin if origin in allowed else "https://ps5-webrtc-bridge.pages.dev"

    if request.method == "OPTIONS":
        resp = web.Response(status=204)
    else:
        try:
            resp = await handler(request)
        except web.HTTPException as exc:
            resp = exc

    resp.headers["Access-Control-Allow-Origin"] = allow_origin
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    resp.headers["Vary"] = "Origin"
    return resp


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


async def handle_ice_config(_: web.Request) -> web.Response:
    return web.json_response({"iceServers": build_ice_servers()})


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
    sb_url, sb_key = _require_supabase_cfg()
    user_jwt = _extract_bearer_jwt(request)

    async with ClientSession(timeout=ClientTimeout(total=15)) as http:
        user_id = await _verify_supabase_user(http, sb_url, sb_key, user_jwt)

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

        console_id = str(payload.get("console_id") or request.query.get("console_id") or "").strip()
        if not console_id:
            return web.json_response({"error": "Missing console_id"}, status=400)

        await _authorize_console_stream(http, sb_url, sb_key, user_id, console_id)

    psn_token, psn_account_id = await resolve_console_psn_credentials(console_id)

    ice_servers = to_rtc_ice_servers(build_ice_servers())
    pc = RTCPeerConnection(configuration=RTCConfiguration(iceServers=ice_servers))
    PEER_CONNECTIONS.add(pc)

    session = ChiakiSession(psn_token=psn_token, psn_account_id=psn_account_id)
    await session.start()

    async def cleanup() -> None:
        if pc in PEER_CONNECTIONS:
            PEER_CONNECTIONS.discard(pc)
            await session.stop()
            await pc.close()

    @pc.on("connectionstatechange")
    async def on_connectionstatechange() -> None:
        log.info("Peer connection state: %s", pc.connectionState)
        if pc.connectionState in ("failed", "closed", "disconnected"):
            await cleanup()

    @pc.on("datachannel")
    def on_datachannel(channel) -> None:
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

    await pc.setRemoteDescription(RTCSessionDescription(sdp=sdp, type=sdp_type))
    pc.addTrack(BridgeVideoTrack(session))
    pc.addTrack(BridgeAudioTrack(session))

    answer = await pc.createAnswer()
    await pc.setLocalDescription(answer)
    await wait_ice_gathering(pc)

    return web.json_response(
        {"sdp": pc.localDescription.sdp, "type": pc.localDescription.type}
    )


async def on_shutdown(_: web.Application) -> None:
    coros = [pc.close() for pc in list(PEER_CONNECTIONS)]
    PEER_CONNECTIONS.clear()
    if coros:
        await asyncio.gather(*coros, return_exceptions=True)


def create_app() -> web.Application:
    app = web.Application(middlewares=[cors_middleware])
    app.router.add_get("/health", handle_health)
    app.router.add_get("/ice-config", handle_ice_config)
    app.router.add_post("/psn/link", handle_psn_link)
    app.router.add_post("/offer", handle_offer)
    app.on_shutdown.append(on_shutdown)
    return app


if __name__ == "__main__":
    web.run_app(create_app(), host="0.0.0.0", port=8080)
