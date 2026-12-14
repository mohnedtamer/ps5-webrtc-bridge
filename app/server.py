import asyncio
import base64
import fractions
import json
import logging
import os
import shutil
import struct
import time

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

        auth_raw = f"{PSN_CLIENT_ID}:{PSN_CLIENT_SECRET}".encode("ascii")
        headers = {
            "Authorization": "Basic " + base64.b64encode(auth_raw).decode("ascii"),
            "Content-Type": "application/x-www-form-urlencoded",
        }
        form = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "scope": PSN_SCOPE,
            "redirect_uri": PSN_REDIRECT_URI,
        }

        try:
            async with ClientSession(timeout=ClientTimeout(total=15)) as http:
                async with http.post(PSN_TOKEN_URL, headers=headers, data=form) as resp:
                    if resp.status != 200:
                        body = await resp.text()
                        log.warning("PSN token refresh failed (%s): %s", resp.status, body)
                        return access_token
                    data = await resp.json()
        except Exception as exc:
            log.warning("PSN token refresh error: %s", exc)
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

    def __init__(self) -> None:
        self.proc: asyncio.subprocess.Process | None = None
        self.psn_token = os.getenv("PSN_OAUTH_TOKEN", "").strip()
        self.psn_refresh_token = os.getenv("PSN_REFRESH_TOKEN", "").strip()
        self.psn_account_id = os.getenv("PSN_ACCOUNT_ID", "").strip()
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
            fresh_token = await ensure_psn_access_token()
            if not fresh_token:
                log.warning("PSN access token unavailable after refresh")
                return
            child_env["PSN_OAUTH_TOKEN"] = fresh_token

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


async def handle_offer(request: web.Request) -> web.Response:
    try:
        payload = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON body"}, status=400)

    sdp = payload.get("sdp")
    sdp_type = payload.get("type")
    if not isinstance(sdp, str) or sdp_type != "offer":
        return web.json_response({"error": "Missing sdp or type='offer'"}, status=400)

    ice_servers = to_rtc_ice_servers(build_ice_servers())
    pc = RTCPeerConnection(configuration=RTCConfiguration(iceServers=ice_servers))
    PEER_CONNECTIONS.add(pc)

    session = ChiakiSession()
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
    app.router.add_post("/offer", handle_offer)
    app.on_shutdown.append(on_shutdown)
    return app


if __name__ == "__main__":
    web.run_app(create_app(), host="0.0.0.0", port=8080)
