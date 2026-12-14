import asyncio
import fractions
import json
import logging
import os
import shutil
import time

from aiohttp import web
from aiortc import (
    MediaStreamTrack,
    RTCConfiguration,
    RTCIceServer,
    RTCPeerConnection,
    RTCSessionDescription,
)
from av import AudioFrame, VideoFrame

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("px-bridge")

DEFAULT_CORS_ORIGINS = {
    "https://ps5-webrtc-bridge.pages.dev",
    "https://pxraid.com",
    "http://localhost:8080",
    "http://127.0.0.1:8080",
}

PEER_CONNECTIONS: set[RTCPeerConnection] = set()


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


class ChiakiSession:
    """Manages chiaki-ng CLI process and forwards browser gamepad JSON."""

    def __init__(self) -> None:
        self.proc: asyncio.subprocess.Process | None = None
        self.ps5_host = os.getenv("PS5_HOST", "").strip()
        self.regist_key = os.getenv("PS5_REGIST_KEY", "").strip()
        self.wakeup_key = os.getenv("PS5_WAKEUP_KEY", "").strip()
        self.last_gamepad: dict | None = None

    async def start(self) -> None:
        chiaki_bin = shutil.which("chiaki") or shutil.which("chiaki-cli")
        if not chiaki_bin or not self.ps5_host or not self.regist_key:
            log.info("chiaki-ng standby (missing binary, PS5_HOST, or PS5_REGIST_KEY)")
            return

        # shortcut: chiaki CLI stream flags/pipes need live PS5 pairing verification
        if self.wakeup_key:
            try:
                wake = await asyncio.create_subprocess_exec(
                    chiaki_bin,
                    "wakeup",
                    "-h",
                    self.ps5_host,
                    "-r",
                    self.wakeup_key,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(wake.wait(), timeout=5.0)
            except Exception as exc:
                log.warning("chiaki wakeup skipped: %s", exc)

        try:
            self.proc = await asyncio.create_subprocess_exec(
                chiaki_bin,
                "stream",
                "-h",
                self.ps5_host,
                "-r",
                self.regist_key,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            log.info("chiaki-ng process started (pid=%s)", self.proc.pid)
        except Exception as exc:
            log.warning("failed to start chiaki-ng: %s", exc)
            self.proc = None

    def send_gamepad(self, state: dict) -> None:
        self.last_gamepad = state
        if self.proc and self.proc.stdin and not self.proc.stdin.is_closing():
            try:
                line = (json.dumps(state, separators=(",", ":")) + "\n").encode("utf-8")
                self.proc.stdin.write(line)
            except Exception:
                pass

    async def stop(self) -> None:
        if self.proc and self.proc.returncode is None:
            self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                self.proc.kill()
        self.proc = None


class BridgeVideoTrack(MediaStreamTrack):
    kind = "video"

    def __init__(self, width: int = 1280, height: int = 720, fps: int = 30) -> None:
        super().__init__()
        self.width = width
        self.height = height
        self.fps = fps
        self._start: float | None = None
        self._pts = 0
        self._time_base = fractions.Fraction(1, 90000)

    async def recv(self) -> VideoFrame:
        step = 1.0 / self.fps
        if self._start is None:
            self._start = time.monotonic()
        else:
            self._pts += int(90000 / self.fps)
            wait = (self._start + (self._pts / 90000.0)) - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)

        frame = VideoFrame(width=self.width, height=self.height, format="yuv420p")
        for plane in frame.planes:
            plane.update(bytes(plane.buffer_size))
        frame.pts = self._pts
        frame.time_base = self._time_base
        return frame


class BridgeAudioTrack(MediaStreamTrack):
    kind = "audio"

    def __init__(self, sample_rate: int = 48000, samples: int = 960) -> None:
        super().__init__()
        self.sample_rate = sample_rate
        self.samples = samples
        self._start: float | None = None
        self._pts = 0
        self._time_base = fractions.Fraction(1, sample_rate)

    async def recv(self) -> AudioFrame:
        if self._start is None:
            self._start = time.monotonic()
        else:
            self._pts += self.samples
            wait = (self._start + (self._pts / self.sample_rate)) - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)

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


async def handle_health(_: web.Request) -> web.Response:
    return web.json_response({"status": "ok", "activePeers": len(PEER_CONNECTIONS)})


async def handle_ice_config(_: web.Request) -> web.Response:
    return web.json_response({"iceServers": build_ice_servers()})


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
    pc.addTrack(BridgeVideoTrack())
    pc.addTrack(BridgeAudioTrack())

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
