import asyncio
import base64
import hashlib
import hmac
import importlib.util
import json
import os
import sys
import types
import unittest
from pathlib import Path


def _install_stubs() -> None:
    if all(importlib.util.find_spec(m) is not None for m in ("aiohttp", "aiortc", "av")):
        return

    class FakeHTTPException(Exception):
        def __init__(self, text: str = "", content_type: str = "", status: int = 500) -> None:
            super().__init__(text)
            self.text = text
            self.content_type = content_type
            self.status = status
            self.headers: dict[str, str] = {}

    class FakeResponse:
        def __init__(self, status: int = 200, text: str = "", content_type: str = "", body: bytes | None = None) -> None:
            self.status = status
            self.text = text if body is None else body.decode("utf-8", errors="replace")
            self.body = body
            self.content_type = content_type
            self.headers: dict[str, str] = {}

    web = types.ModuleType("aiohttp.web")
    web.HTTPException = FakeHTTPException
    web.HTTPUnauthorized = type("HTTPUnauthorized", (FakeHTTPException,), {"status": 401})
    web.HTTPForbidden = type("HTTPForbidden", (FakeHTTPException,), {"status": 403})
    web.HTTPBadRequest = type("HTTPBadRequest", (FakeHTTPException,), {"status": 400})
    web.HTTPNotFound = type("HTTPNotFound", (FakeHTTPException,), {"status": 404})
    web.HTTPBadGateway = type("HTTPBadGateway", (FakeHTTPException,), {"status": 502})
    web.HTTPInternalServerError = type("HTTPInternalServerError", (FakeHTTPException,), {"status": 500})
    web.Request = dict
    web.Response = FakeResponse
    web.StreamResponse = FakeResponse
    web.middleware = lambda fn: fn
    web.json_response = lambda data, status=200: FakeResponse(
        status=status, text=json.dumps(data), content_type="application/json"
    )

    class FakeRouter:
        def __init__(self) -> None:
            self.routes: list[tuple[str, str]] = []

        def add_get(self, path: str, _handler) -> None:
            self.routes.append(("GET", path))

        def add_post(self, path: str, _handler) -> None:
            self.routes.append(("POST", path))

    class FakeApplication:
        def __init__(self, middlewares=None) -> None:
            self.middlewares = middlewares or []
            self.router = FakeRouter()
            self.on_startup: list = []
            self.on_shutdown: list = []

    web.Application = FakeApplication

    class FakeClientSession:
        def __init__(self, **_kwargs) -> None:
            self.closed = False

        async def close(self) -> None:
            self.closed = True

    aiohttp = types.ModuleType("aiohttp")
    aiohttp.ClientError = Exception
    aiohttp.ClientSession = FakeClientSession
    aiohttp.ClientTimeout = lambda **_: None
    aiohttp.web = web

    class FakeMediaStreamTrack:
        def __init__(self) -> None:
            self.readyState = "live"

    class FakeMediaStreamError(Exception):
        pass

    aiortc = types.ModuleType("aiortc")
    aiortc.MediaStreamTrack = FakeMediaStreamTrack
    aiortc.RTCConfiguration = lambda **kw: kw
    aiortc.RTCIceServer = lambda **kw: kw
    aiortc.RTCSessionDescription = lambda **kw: types.SimpleNamespace(**kw)

    aiortc_mediastreams = types.ModuleType("aiortc.mediastreams")
    aiortc_mediastreams.MediaStreamError = FakeMediaStreamError

    class FakePC:
        default_answer_sdp = (
            "v=0\r\n"
            "m=video 9 UDP/TLS/RTP/SAVPF 96\r\n"
            "c=IN IP4 0.0.0.0\r\n"
            "a=rtpmap:96 H264/90000\r\n"
            "a=fmtp:96 level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=42001f\r\n"
        )

        def __init__(self, configuration=None) -> None:
            self.configuration = configuration
            self.iceGatheringState = "complete"
            self.connectionState = "new"
            self.closed = False
            self.localDescription = types.SimpleNamespace(sdp=self.default_answer_sdp, type="answer")
            self._handlers: dict[str, list] = {}

        def on(self, event: str):
            def deco(fn):
                self._handlers.setdefault(event, []).append(fn)
                return fn
            return deco

        def getTransceivers(self):
            return []

        async def setRemoteDescription(self, _desc) -> None:
            pass

        def addTrack(self, _track) -> None:
            pass

        async def createAnswer(self):
            return types.SimpleNamespace(sdp=self.default_answer_sdp, type="answer")

        async def setLocalDescription(self, desc) -> None:
            self.localDescription = desc

        async def close(self) -> None:
            self.closed = True

    aiortc.RTCPeerConnection = FakePC

    class FakePlane:
        def __init__(self, size: int) -> None:
            self.buffer_size = size
            self.data = b""

        def update(self, data: bytes) -> None:
            self.data = bytes(data)

    class FakeVideoFrame:
        def __init__(self, width: int = 1280, height: int = 720, format: str = "yuv420p") -> None:
            self.width = width
            self.height = height
            self.format = format
            self.pts = 0
            self.time_base = None
            y_sz = width * height
            uv_sz = (width // 2) * (height // 2)
            self.planes = [FakePlane(y_sz), FakePlane(uv_sz), FakePlane(uv_sz)]

    class FakeAudioFrame:
        def __init__(self, format: str = "s16", layout: str = "stereo", samples: int = 960) -> None:
            self.format = format
            self.layout = layout
            self.samples = samples
            self.sample_rate = 48000
            self.pts = 0
            self.time_base = None
            self.planes = [FakePlane(samples * 4)]

    class FakePacket:
        def __init__(self, data: bytes = b"") -> None:
            self.data = bytes(data)
            self.pts = None
            self.dts = None
            self.time_base = None

        def __bytes__(self) -> bytes:
            return self.data

    av = types.ModuleType("av")
    av.AudioFrame = FakeAudioFrame
    av.AudioResampler = lambda **_: None
    av.CodecContext = types.SimpleNamespace(create=lambda *_: types.SimpleNamespace(decode=lambda _p: []))
    av.Packet = FakePacket
    av.VideoFrame = FakeVideoFrame

    sys.modules["aiohttp"] = aiohttp
    sys.modules["aiohttp.web"] = web
    sys.modules["aiortc"] = aiortc
    sys.modules["aiortc.mediastreams"] = aiortc_mediastreams
    sys.modules["av"] = av


_install_stubs()
sys.path.insert(0, str(Path(__file__).resolve().parent))
import server  # noqa: E402


def _make_hs256_jwt(claims: dict, secret: str, header: dict | None = None) -> str:
    hdr = header or {"alg": "HS256", "typ": "JWT"}
    b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")
    h = b64(json.dumps(hdr, separators=(",", ":")).encode("utf-8"))
    p = b64(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
    sig = b64(hmac.new(secret.encode("utf-8"), f"{h}.{p}".encode("ascii"), hashlib.sha256).digest())
    return f"{h}.{p}.{sig}"


class FakeRequest(dict):
    def __init__(self, method: str = "GET", path: str = "/", headers: dict | None = None, body=None) -> None:
        super().__init__()
        self.method = method
        self.path = path
        self.headers = headers or {}
        self._body = body

    async def json(self):
        return self._body


class ServerSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._env_backup = os.environ.copy()
        os.environ["STREAM_BRIDGE_SECRET"] = "test-secret-key"
        os.environ["ENV"] = "test"
        for k in (
            "ALLOWED_ORIGINS",
            "TURN_SECRET",
            "SUPABASE_URL",
            "SUPABASE_SERVICE_ROLE_KEY",
            "PSN_OAUTH_TOKEN",
            "PSN_REFRESH_TOKEN",
            "PSN_ACCOUNT_ID",
            "PS5_HOST",
            "PS5_REGIST_KEY",
        ):
            os.environ.pop(k, None)
        server.ACTIVE_BY_BOOKING.clear()
        server.ACTIVE_BY_CONSOLE.clear()
        server.PEER_CONNECTIONS.clear()
        server.REVOKED_BOOKINGS.clear()
        server.REVOKED_CONSOLES.clear()

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._env_backup)

    def test_fail_fast_in_production_without_secret(self) -> None:
        os.environ["ENV"] = "production"
        os.environ.pop("STREAM_BRIDGE_SECRET", None)
        with self.assertRaises(RuntimeError):
            server.create_app()

    def test_verify_stream_token_cases(self) -> None:
        now = 1_700_000_000.0
        claims = {
            "bookingId": "b1",
            "consoleId": "c1",
            "userId": "u1",
            "exp": now + 120,
            "jti": "jti-1",
        }
        tok = _make_hs256_jwt(claims, "test-secret-key")
        self.assertEqual(server.verify_stream_token(tok, "test-secret-key", now=now)["bookingId"], "b1")

        with self.assertRaises(server.web.HTTPUnauthorized):
            server.verify_stream_token(tok, "wrong-secret", now=now)

        with self.assertRaises(server.web.HTTPUnauthorized):
            server.verify_stream_token(tok, "test-secret-key", now=now + 120)

        bad_alg = _make_hs256_jwt(claims, "test-secret-key", header={"alg": "none"})
        with self.assertRaises(server.web.HTTPUnauthorized):
            server.verify_stream_token(bad_alg, "test-secret-key", now=now)

        missing = _make_hs256_jwt({"bookingId": "b1", "exp": now + 60}, "test-secret-key")
        with self.assertRaises(server.web.HTTPUnauthorized):
            server.verify_stream_token(missing, "test-secret-key", now=now)

        # Reject NaN exp
        b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")
        h = b64(b'{"alg":"HS256","typ":"JWT"}')
        p = b64(b'{"bookingId":"b1","consoleId":"c1","userId":"u1","jti":"j1","exp":NaN}')
        sig = b64(hmac.new(b"test-secret-key", f"{h}.{p}".encode("ascii"), hashlib.sha256).digest())
        with self.assertRaises(server.web.HTTPUnauthorized):
            server.verify_stream_token(f"{h}.{p}.{sig}", "test-secret-key", now=now)

    def test_ice_config_ttl_capped(self) -> None:
        os.environ["TURN_URL"] = "turn:turn.pxraid.com:3478"
        os.environ["TURN_SECRET"] = "coturn-secret"
        exp = int(server.time.time()) + 300
        servers = server.build_ice_servers(token_exp=exp, user_id="u1")
        turn = servers[1]
        expiry_ts = int(turn["username"].split(":")[0])
        self.assertLessEqual(expiry_ts, exp + 1)
        self.assertGreater(expiry_ts, int(server.time.time()))

        long_exp = int(server.time.time()) + 9000
        servers_long = server.build_ice_servers(token_exp=long_exp, user_id="u1")
        expiry_long = int(servers_long[1]["username"].split(":")[0])
        self.assertLessEqual(expiry_long - int(server.time.time()), 3600)

    def test_cors_origins_and_middleware(self) -> None:
        self.assertEqual(server.get_allowed_origins(), {"https://pxraid.com"})
        os.environ["ALLOWED_ORIGINS"] = "http://localhost:3000, https://staging.pxraid.com/"
        self.assertEqual(
            server.get_allowed_origins(),
            {"https://pxraid.com", "http://localhost:3000", "https://staging.pxraid.com"},
        )

        async def _run() -> None:
            req_opt = FakeRequest("OPTIONS", "/offer", headers={"Origin": "https://pxraid.com"})
            resp_opt = await server.cors_middleware(req_opt, lambda _r: None)
            self.assertEqual(resp_opt.status, 204)
            self.assertEqual(resp_opt.headers["Access-Control-Allow-Origin"], "https://pxraid.com")

            async def boom(_r):
                raise RuntimeError("boom")

            req_err = FakeRequest("POST", "/offer", headers={"Origin": "https://pxraid.com"})
            resp_err = await server.cors_middleware(req_err, boom)
            self.assertEqual(resp_err.status, 500)
            self.assertEqual(resp_err.headers["Access-Control-Allow-Origin"], "https://pxraid.com")

        asyncio.run(_run())

    def test_offer_single_session_expiry_and_revoke(self) -> None:
        async def _run() -> None:
            async def fake_resolve(_cid: str):
                return "psn-tok", "psn-acc"

            orig_resolve = server.resolve_console_psn_credentials
            orig_start = server.ChiakiSession.start
            server.resolve_console_psn_credentials = fake_resolve

            async def noop_start(self):
                return None

            server.ChiakiSession.start = noop_start
            try:
                now = server.time.time()
                claims1 = {"bookingId": "b1", "consoleId": "c1", "userId": "u1", "exp": now + 60, "jti": "j1"}

                req_mismatch = FakeRequest(
                    "POST",
                    "/offer",
                    body={"sdp": "v=0", "type": "offer", "booking_id": "other", "console_id": "c1"},
                )
                req_mismatch["stream_claims"] = claims1
                resp = await server.handle_offer(req_mismatch)
                self.assertEqual(resp.status, 403)

                req_ok = FakeRequest(
                    "POST",
                    "/offer",
                    body={"sdp": "v=0", "type": "offer", "booking_id": "b1", "console_id": "c1"},
                )
                req_ok["stream_claims"] = claims1
                resp1 = await server.handle_offer(req_ok)
                self.assertEqual(resp1.status, 200)
                first_pc = server.ACTIVE_BY_BOOKING["b1"].pc

                claims2 = {"bookingId": "b2", "consoleId": "c1", "userId": "u2", "exp": now + 60, "jti": "j2"}
                req_conflict = FakeRequest(
                    "POST",
                    "/offer",
                    body={"sdp": "v=0", "type": "offer", "booking_id": "b2", "console_id": "c1"},
                )
                req_conflict["stream_claims"] = claims2
                resp_conflict = await server.handle_offer(req_conflict)
                self.assertEqual(resp_conflict.status, 409)

                req_reconn = FakeRequest(
                    "POST",
                    "/offer",
                    body={"sdp": "v=0", "type": "offer", "booking_id": "b1", "console_id": "c1"},
                )
                req_reconn["stream_claims"] = claims1
                resp_reconn = await server.handle_offer(req_reconn)
                self.assertEqual(resp_reconn.status, 200)
                self.assertTrue(first_pc.closed)
                second_pc = server.ACTIVE_BY_BOOKING["b1"].pc
                self.assertIsNot(first_pc, second_pc)

                req_revoke = FakeRequest(
                    "POST",
                    "/internal/revoke",
                    headers={"Authorization": "Bearer test-secret-key"},
                    body={"bookingId": "b1"},
                )
                resp_rev = await server.handle_internal_revoke(req_revoke)
                self.assertEqual(resp_rev.status, 200)
                self.assertTrue(second_pc.closed)
                self.assertNotIn("b1", server.ACTIVE_BY_BOOKING)

                tok1 = _make_hs256_jwt(claims1, "test-secret-key")
                with self.assertRaises(server.web.HTTPUnauthorized):
                    server.verify_stream_token(tok1, "test-secret-key", now=now + 1)

                claims_short = {
                    "bookingId": "b3",
                    "consoleId": "c2",
                    "userId": "u3",
                    "exp": server.time.time() + 0.05,
                    "jti": "j3",
                }
                req_short = FakeRequest(
                    "POST",
                    "/offer",
                    body={"sdp": "v=0", "type": "offer", "booking_id": "b3", "console_id": "c2"},
                )
                req_short["stream_claims"] = claims_short
                await server.handle_offer(req_short)
                short_pc = server.ACTIVE_BY_BOOKING["b3"].pc
                await asyncio.sleep(0.12)
                self.assertTrue(short_pc.closed)
                self.assertNotIn("b3", server.ACTIVE_BY_BOOKING)
            finally:
                server.resolve_console_psn_credentials = orig_resolve
                server.ChiakiSession.start = orig_start

        asyncio.run(_run())

    def test_create_answer_runs_before_session_start_and_vp8_fallback(self) -> None:
        async def _run() -> None:
            orig_resolve = server.resolve_console_psn_credentials
            orig_start = server.ChiakiSession.start
            orig_h264_mod = server._aiortc_h264
            orig_answer = server.RTCPeerConnection.default_answer_sdp

            server._aiortc_h264 = types.SimpleNamespace(
                H264Encoder=types.SimpleNamespace(pack=lambda _pkt: ([], 0)),
            )
            os.environ["CHIAKI_CODEC"] = "h264"
            os.environ["H264_PASSTHROUGH"] = "1"
            os.environ.pop("CHIAKI_BITRATE", None)

            call_order: list[str] = []
            observed_in_start: dict = {}

            async def fake_resolve(_cid: str):
                return "psn-tok", "psn-acc"

            orig_create_answer = server.RTCPeerConnection.createAnswer

            async def traced_create_answer(self):
                call_order.append("createAnswer")
                return types.SimpleNamespace(
                    sdp="v=0\r\nm=video 9 UDP/TLS/RTP/SAVPF 97\r\na=rtpmap:97 VP8/90000\r\n",
                    type="answer",
                )

            async def traced_start(self):
                call_order.append("session.start")
                observed_in_start["passthrough"] = self.h264_passthrough
                observed_in_start["bitrate"] = self.effective_chiaki_bitrate_kbps

            server.resolve_console_psn_credentials = fake_resolve
            server.RTCPeerConnection.createAnswer = traced_create_answer
            server.ChiakiSession.start = traced_start
            try:
                now = server.time.time()
                req = FakeRequest(
                    "POST",
                    "/offer",
                    body={"sdp": "v=0", "type": "offer", "booking_id": "b-vp8", "console_id": "c-vp8"},
                )
                req["stream_claims"] = {
                    "bookingId": "b-vp8",
                    "consoleId": "c-vp8",
                    "userId": "u1",
                    "exp": now + 60,
                    "jti": "j-vp8",
                }
                resp = await server.handle_offer(req)
                self.assertEqual(resp.status, 200)
                self.assertEqual(call_order, ["createAnswer", "session.start"])
                self.assertFalse(observed_in_start["passthrough"])
                self.assertEqual(observed_in_start["bitrate"], 8000)
                await server.ACTIVE_BY_BOOKING["b-vp8"].close("test cleanup")
            finally:
                server.resolve_console_psn_credentials = orig_resolve
                server.ChiakiSession.start = orig_start
                server.RTCPeerConnection.createAnswer = orig_create_answer
                server._aiortc_h264 = orig_h264_mod
                server.RTCPeerConnection.default_answer_sdp = orig_answer

        asyncio.run(_run())

    def test_inject_sdp_video_bitrate_rfc4566_order(self) -> None:
        sdp = (
            "v=0\r\n"
            "m=video 9 UDP/TLS/RTP/SAVPF 96 97\r\n"
            "c=IN IP4 0.0.0.0\r\n"
            "a=rtpmap:96 H264/90000\r\n"
            "a=fmtp:96 level-asymmetry-allowed=1;packetization-mode=1\r\n"
            "a=rtpmap:97 VP8/90000\r\n"
            "m=audio 9 UDP/TLS/RTP/SAVPF 111\r\n"
            "a=rtpmap:111 opus/48000/2\r\n"
        )
        out = server._inject_sdp_video_bitrate(sdp, 2_500_000, 3_800_000, 4_500_000)
        lines = out.splitlines()
        c_idx = lines.index("c=IN IP4 0.0.0.0")
        b_idx = lines.index("b=AS:4500")
        a_idx = lines.index("a=rtpmap:96 H264/90000")
        self.assertGreater(b_idx, c_idx)
        self.assertLess(b_idx, a_idx)
        fmtp = next(line for line in lines if line.startswith("a=fmtp:96"))
        self.assertIn("x-google-min-bitrate=2500", fmtp)
        self.assertIn("x-google-start-bitrate=3800", fmtp)
        self.assertIn("x-google-max-bitrate=4500", fmtp)

    def test_black_frame_yuv_and_queue_size(self) -> None:
        session = server.ChiakiSession()
        self.assertEqual(session.video_queue.maxsize, 1)
        self.assertEqual(session.audio_queue.maxsize, 4)
        track = server.BridgeVideoTrack(session, width=320, height=180, fps=60)
        frame = track._make_black_frame()
        self.assertEqual(frame.planes[0].data, b"\x00" * (320 * 180))
        self.assertEqual(frame.planes[1].data, b"\x80" * (160 * 90))
        self.assertEqual(frame.planes[2].data, b"\x80" * (160 * 90))

    def test_bridge_audio_track_pts_starts_at_zero_and_paces(self) -> None:
        async def _run() -> None:
            session = server.ChiakiSession()
            track = server.BridgeAudioTrack(session, sample_rate=48000, samples=960)
            f1 = await track.recv()
            f2 = await track.recv()
            self.assertEqual(f1.pts, 0)
            self.assertEqual(f2.pts, 960)

        asyncio.run(_run())

    def test_stderr_translation_and_stream_events(self) -> None:
        self.assertEqual(
            server.translate_chiaki_stderr("[chiaki-bridge] PSN selected console: PS5-123")["stage"],
            "console_found",
        )
        self.assertEqual(
            server.translate_chiaki_stderr("[chiaki:i] websocket_thread_func started")["stage"],
            "waking",
        )
        self.assertEqual(
            server.translate_chiaki_stderr("[chiaki:i] Starting session request for PS5")["stage"],
            "waking",
        )
        self.assertEqual(
            server.translate_chiaki_stderr("[chiaki:i] Ctrl connected")["stage"],
            "opening_stream",
        )
        self.assertEqual(
            server.translate_chiaki_stderr("[chiaki:i] Punching hole for data connection")["stage"],
            "opening_stream",
        )
        failed = server.translate_chiaki_stderr("[chiaki:e] !! Failed to punch hole for data connection.")
        self.assertEqual(failed["type"], "STREAM_FAILED")
        quit_ev = server.translate_chiaki_stderr("[chiaki-bridge] quit event: stopped")
        self.assertEqual(quit_ev["type"], "STREAM_FAILED")

    def test_gamepad_mask_blocks_ps_and_share_for_renters_and_handles_bad_payloads(self) -> None:
        btns = [0] * 18
        btns[0] = 1   # Cross
        btns[8] = 1   # Share
        btns[9] = 1   # Options
        btns[16] = 1  # PS
        btns[17] = 1  # Touchpad

        renter = server.ChiakiSession(allow_ps_button=False)
        renter_mask = renter.build_gamepad_mask({"btns": btns})
        self.assertTrue(renter_mask & server.CHIAKI_BUTTON_CROSS)
        self.assertTrue(renter_mask & (1 << 12))  # Options
        self.assertTrue(renter_mask & server.CHIAKI_BUTTON_TOUCHPAD)
        self.assertFalse(renter_mask & server.CHIAKI_BUTTON_PS)
        self.assertFalse(renter_mask & server.CHIAKI_BUTTON_SHARE)

        # Malformed payloads must not raise
        self.assertEqual(renter.build_gamepad_mask({"btns": 12345}), 0)
        self.assertEqual(renter.build_gamepad_mask({"btns": "111"}), 0)
        renter.proc = types.SimpleNamespace(stdin=types.SimpleNamespace(is_closing=lambda: False, write=lambda _b: None))
        renter.send_gamepad({"btns": None, "lx": float("nan"), "ly": "bad", "l2": None})

        host = server.ChiakiSession(allow_ps_button=True)
        host_mask = host.build_gamepad_mask({"btns": btns})
        self.assertTrue(host_mask & server.CHIAKI_BUTTON_PS)
        self.assertFalse(host_mask & server.CHIAKI_BUTTON_SHARE)

    def test_host_test_offer_and_quality_presets(self) -> None:
        async def _run() -> None:
            async def fake_resolve(_cid: str):
                return "psn-tok", "psn-acc"

            orig_resolve = server.resolve_console_psn_credentials
            orig_start = server.ChiakiSession.start
            server.resolve_console_psn_credentials = fake_resolve

            async def noop_start(self):
                return None

            server.ChiakiSession.start = noop_start
            try:
                now = server.time.time()
                host_claims = {
                    "bookingId": "host-test-c99",
                    "consoleId": "c99",
                    "userId": "host1",
                    "isHostTest": True,
                    "exp": now + 60,
                    "jti": "j-host",
                }
                req = FakeRequest(
                    "POST",
                    "/offer",
                    body={"sdp": "v=0", "type": "offer", "console_id": "c99", "quality": "high"},
                )
                req["stream_claims"] = host_claims
                resp = await server.handle_offer(req)
                self.assertEqual(resp.status, 200)
                active = server.ACTIVE_BY_BOOKING["host-test-c99"]
                self.assertTrue(active.session.allow_ps_button)
                self.assertFalse(active.session.auto_open_game)
                self.assertEqual(active.session.quality_name, "high")
                self.assertEqual(active.session.quality_cfg["chiaki_bitrate_kbps"], 12000)
                await active.close("test cleanup")
            finally:
                server.resolve_console_psn_credentials = orig_resolve
                server.ChiakiSession.start = orig_start

        asyncio.run(_run())

    def test_h264_passthrough_annexb_sps_pps_and_track_recv(self) -> None:
        orig_h264_mod = server._aiortc_h264
        server._aiortc_h264 = types.SimpleNamespace(
            H264Encoder=types.SimpleNamespace(pack=lambda _pkt: ([], 0)),
        )
        os.environ["CHIAKI_CODEC"] = "h264"
        os.environ["H264_PASSTHROUGH"] = "1"
        os.environ.pop("CHIAKI_BITRATE", None)
        try:
            session = server.ChiakiSession(quality="balanced")
            self.assertTrue(session.h264_passthrough)
            self.assertIsNone(session._video_decoder)
            self.assertEqual(session.effective_chiaki_bitrate_kbps, 3800)

            aud = b"\x09\xf0"
            sps = b"\x67\x42\xe0\x1f\xaa"
            pps = b"\x68\xce\x38\x80"
            idr = b"\x65\x88\x84\x21"
            p_frame = b"\x41\x9a\x22\x10"

            # Leading P-frame before any IDR is dropped and does not mark STREAM_READY.
            session._passthrough_video(b"\x00\x00\x00\x01" + p_frame)
            self.assertTrue(session.video_queue.empty())
            self.assertFalse(session._stream_ready)

            # Standalone SPS+PPS buffer is cached and not queued alone.
            session._passthrough_video(b"\x00\x00\x00\x01" + sps + b"\x00\x00\x01" + pps)
            self.assertTrue(session.video_queue.empty())
            self.assertFalse(session._stream_ready)

            # IDR with AUD prepends cached SPS+PPS *after* AUD.
            session._passthrough_video(b"\x00\x00\x00\x01" + aud + b"\x00\x00\x00\x01" + idr)
            self.assertFalse(session.video_queue.empty())
            self.assertTrue(session._stream_ready)
            self.assertTrue(session._queued_is_keyframe)

            # Trailing P-frame must not evict unconsumed IDR keyframe.
            session._passthrough_video(b"\x00\x00\x00\x01" + p_frame)

            async def _recv_checks() -> None:
                track = server.BridgeVideoTrack(session, width=1280, height=720, fps=60)
                pkt1 = await track.recv()
                self.assertIsInstance(pkt1, server.Packet)
                self.assertEqual(
                    bytes(pkt1),
                    b"\x00\x00\x00\x01" + aud
                    + b"\x00\x00\x00\x01" + sps
                    + b"\x00\x00\x00\x01" + pps
                    + b"\x00\x00\x00\x01" + idr,
                )
                self.assertEqual(pkt1.pts, pkt1.dts)
                self.assertGreater(pkt1.pts, 0)

                session._passthrough_video(b"\x00\x00\x00\x01" + p_frame)
                pkt2 = await track.recv()
                self.assertEqual(bytes(pkt2), b"\x00\x00\x00\x01" + p_frame)
                self.assertGreater(pkt2.pts, pkt1.pts)

            asyncio.run(_recv_checks())

            os.environ["CHIAKI_CODEC"] = "h265"
            hevc_session = server.ChiakiSession(quality="balanced")
            self.assertFalse(hevc_session.h264_passthrough)
            self.assertIsNotNone(hevc_session._video_decoder)

            os.environ["CHIAKI_CODEC"] = "h264"
            os.environ["H264_PASSTHROUGH"] = "0"
            no_pt_session = server.ChiakiSession(quality="balanced")
            self.assertFalse(no_pt_session.h264_passthrough)
            self.assertIsNotNone(no_pt_session._video_decoder)
        finally:
            server._aiortc_h264 = orig_h264_mod

    def test_sdp_negotiated_h264_detection(self) -> None:
        h264_sdp = (
            "v=0\r\n"
            "m=video 9 UDP/TLS/RTP/SAVPF 96 97\r\n"
            "a=rtpmap:96 H264/90000\r\n"
            "a=rtpmap:97 VP8/90000\r\n"
        )
        vp8_sdp = (
            "v=0\r\n"
            "m=video 9 UDP/TLS/RTP/SAVPF 97 96\r\n"
            "a=rtpmap:96 H264/90000\r\n"
            "a=rtpmap:97 VP8/90000\r\n"
        )
        self.assertTrue(server._sdp_negotiated_h264(h264_sdp))
        self.assertFalse(server._sdp_negotiated_h264(vp8_sdp))

    def test_env_fallback_mode_without_supabase(self) -> None:
        async def _run() -> None:
            with self.assertRaises(server.web.HTTPInternalServerError):
                await server.resolve_console_credentials("c1")

            os.environ["PS5_HOST"] = "192.168.1.50"
            os.environ["PS5_REGIST_KEY"] = "deadbeef"
            creds = await server.resolve_console_credentials("c1")
            self.assertEqual(creds.source, "env-local")
            self.assertEqual(creds.ps5_host, "192.168.1.50")
            self.assertEqual(creds.regist_key, "deadbeef")

        asyncio.run(_run())

    def test_create_app_registers_static_web_routes(self) -> None:
        app = server.create_app()
        routes = set(app.router.routes)
        self.assertIn(("GET", "/health"), routes)
        self.assertIn(("GET", "/ice-config"), routes)
        self.assertIn(("POST", "/offer"), routes)
        self.assertIn(("POST", "/psn/link"), routes)
        self.assertIn(("POST", "/internal/revoke"), routes)
        self.assertIn(("GET", "/"), routes)
        self.assertIn(("GET", "/webrtc.js"), routes)
        self.assertIn(("GET", "/gamepad.js"), routes)
        self.assertIn(("GET", "/config.js"), routes)
        self.assertIn(("GET", "/styles.css"), routes)

    def test_video_telemetry_interval_parsing(self) -> None:
        self.assertEqual(server._parse_telemetry_interval(None), 5.0)
        self.assertEqual(server._parse_telemetry_interval(""), 5.0)
        self.assertEqual(server._parse_telemetry_interval("2.5"), 2.5)
        self.assertEqual(server._parse_telemetry_interval("0"), 0.0)
        self.assertEqual(server._parse_telemetry_interval("-1"), 0.0)
        self.assertEqual(server._parse_telemetry_interval("off"), 0.0)
        self.assertEqual(server._parse_telemetry_interval("invalid"), 5.0)
        self.assertEqual(server._parse_telemetry_interval("nan"), 5.0)

    def test_video_telemetry_timing_drops_and_periodic_logging(self) -> None:
        orig_h264_mod = server._aiortc_h264
        server._aiortc_h264 = types.SimpleNamespace(
            H264Encoder=types.SimpleNamespace(pack=lambda _pkt: ([], 0)),
        )
        os.environ["CHIAKI_CODEC"] = "h264"
        os.environ["H264_PASSTHROUGH"] = "1"
        os.environ["TELEMETRY_LOG_INTERVAL"] = "1.0"
        try:
            now_val = [100.0]

            def fake_clock() -> float:
                return now_val[0]

            logged: list[str] = []

            class FakeLogger:
                def info(self, msg: str, *args) -> None:
                    logged.append(msg % args if args else msg)

            session = server.ChiakiSession(quality="balanced")
            session._clock = fake_clock
            session.clock_start = fake_clock()
            session.telemetry = server.VideoTelemetry(clock=fake_clock, logger=FakeLogger())

            sps = b"\x00\x00\x00\x01\x67\x42\xe0\x1f\xaa"
            pps = b"\x00\x00\x00\x01\x68\xce\x38\x80"
            idr = b"\x00\x00\x00\x01\x65\x88\x84\x21"
            p_frame = b"\x00\x00\x00\x01\x41\x9a\x22\x10"

            # 1) Leading P-frame dropped before first IDR
            session._passthrough_video(p_frame, rx_ts=100.000)
            # 2) Standalone SPS+PPS non-VCL config packet (not a frame drop)
            session._passthrough_video(sps + pps, rx_ts=100.005)
            # 3) IDR arrives at 100.010, P-frame arrives while IDR is queued (dropped preserve_idr)
            now_val[0] = 100.010
            session._passthrough_video(idr, rx_ts=100.010)
            now_val[0] = 100.015
            session._passthrough_video(p_frame, rx_ts=100.015)

            async def _run_recv() -> None:
                track = server.BridgeVideoTrack(session, width=1280, height=720, fps=60)
                # Dequeue IDR at 100.030 -> queue_ms=20ms, delta_ms=20ms
                now_val[0] = 100.030
                await track.recv()

                # Push two P-frames before recv() -> first evicted (queue_evict=1)
                now_val[0] = 100.040
                session._passthrough_video(p_frame, rx_ts=100.040)
                now_val[0] = 100.056
                session._passthrough_video(p_frame, rx_ts=100.056)

                # Dequeue second P-frame at 100.066 -> queue_ms=10ms, delta_ms=10ms
                now_val[0] = 100.066
                await track.recv()

            asyncio.run(_run_recv())

            snap_before_log = session.telemetry.snapshot()
            self.assertEqual(snap_before_log["received"], 6)
            self.assertEqual(snap_before_log["non_vcl"], 1)
            self.assertEqual(snap_before_log["dropped"], 3)
            self.assertEqual(
                snap_before_log["dropped_by_reason"],
                {"pre_idr": 1, "preserve_idr": 1, "queue_evict": 1, "decode_err": 0},
            )
            self.assertEqual(snap_before_log["passthrough"], 2)
            self.assertAlmostEqual(snap_before_log["delta_avg_ms"], 15.0, places=3)
            self.assertAlmostEqual(snap_before_log["delta_max_ms"], 20.0, places=3)
            self.assertAlmostEqual(snap_before_log["queue_avg_ms"], 15.0, places=3)
            self.assertAlmostEqual(snap_before_log["queue_max_ms"], 20.0, places=3)
            self.assertEqual(len(logged), 0)

            # Advance past TELEMETRY_LOG_INTERVAL=1.0 -> triggers periodic log and resets window
            now_val[0] = 101.050
            session._passthrough_video(p_frame, rx_ts=101.050)
            self.assertEqual(len(logged), 1)
            self.assertIn("video_telemetry", logged[0])
            self.assertIn("delta_ms(avg=15.00 max=20.00)", logged[0])
            self.assertIn("queue_ms(avg=15.00 max=20.00)", logged[0])
            self.assertIn("dropped=3 (pre_idr=1 preserve_idr=1 queue_evict=1 decode_err=0)", logged[0])
            self.assertIn("out_passthrough=2", logged[0])

            # Window was reset, totals preserved
            after_log = session.telemetry.snapshot()
            self.assertEqual(after_log["received"], 0)
            self.assertEqual(after_log["total_received"], 7)
            self.assertEqual(after_log["total_dropped"], 3)
            self.assertEqual(after_log["total_passthrough"], 2)

            # When TELEMETRY_LOG_INTERVAL=0, periodic and forced logs are suppressed
            os.environ["TELEMETRY_LOG_INTERVAL"] = "0"
            quiet = server.VideoTelemetry(clock=fake_clock, logger=FakeLogger())
            quiet.record_received(102.0)
            self.assertFalse(quiet.maybe_log(120.0, force=True))
            self.assertEqual(len(logged), 1)
        finally:
            server._aiortc_h264 = orig_h264_mod

    def test_video_telemetry_decode_error_and_eviction(self) -> None:
        os.environ["CHIAKI_CODEC"] = "h265"
        os.environ["TELEMETRY_LOG_INTERVAL"] = "0"
        session = server.ChiakiSession(quality="balanced")

        def broken_decode(_pkt):
            raise RuntimeError("bad bitstream")

        session._video_decoder = types.SimpleNamespace(decode=broken_decode)
        session._decode_video(b"\x00\x00\x01\x02", rx_ts=1.0)
        snap = session.telemetry.snapshot()
        self.assertEqual(snap["total_received"], 1)
        self.assertEqual(snap["total_dropped"], 1)
        self.assertEqual(snap["total_dropped_by_reason"]["decode_err"], 1)

        # Successful decode followed by queue eviction
        session._video_decoder = types.SimpleNamespace(decode=lambda _p: [server.VideoFrame(320, 180)])
        session._decode_video(b"frame1", rx_ts=1.1)
        session._decode_video(b"frame2", rx_ts=1.2)
        snap2 = session.telemetry.snapshot()
        self.assertEqual(snap2["total_received"], 3)
        self.assertEqual(snap2["total_dropped"], 2)
        self.assertEqual(snap2["total_dropped_by_reason"]["queue_evict"], 1)

    def test_fake_bridge_auth_bypass_disabled_in_production(self) -> None:
        os.environ["CHIAKI_BRIDGE_BIN"] = "/usr/local/bin/fake-bridge"

        os.environ["ENV"] = "production"
        self.assertFalse(server._is_fake_bridge_mode())

        async def _next(_req):
            return server.web.Response(status=200, text="ok")

        for path in ("/offer", "/native/offer"):
            with self.assertRaises(server.web.HTTPUnauthorized):
                asyncio.run(server.stream_auth_middleware(FakeRequest(method="POST", path=path), _next))

        os.environ.pop("ENV", None)
        self.assertFalse(server._is_fake_bridge_mode())

        for env_name in ("development", "dev", "test", "local"):
            os.environ["ENV"] = env_name
            self.assertTrue(server._is_fake_bridge_mode())


if __name__ == "__main__":
    unittest.main()
