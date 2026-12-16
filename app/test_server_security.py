import asyncio
import base64
import hashlib
import hmac
import json
import os
import sys
import types
import unittest
from pathlib import Path


def _install_stubs() -> None:
    class FakeHTTPException(Exception):
        def __init__(self, text: str = "", content_type: str = "", status: int = 500) -> None:
            super().__init__(text)
            self.text = text
            self.content_type = content_type
            self.status = status
            self.headers: dict[str, str] = {}

    class FakeResponse:
        def __init__(self, status: int = 200, text: str = "", content_type: str = "") -> None:
            self.status = status
            self.text = text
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
    web.json_response = lambda data, status=200: FakeResponse(status=status, text=json.dumps(data), content_type="application/json")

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
            self.on_shutdown: list = []

    web.Application = FakeApplication

    aiohttp = types.ModuleType("aiohttp")
    aiohttp.ClientSession = object
    aiohttp.ClientTimeout = lambda **_: None
    aiohttp.web = web

    aiortc = types.ModuleType("aiortc")
    aiortc.MediaStreamTrack = object
    aiortc.RTCConfiguration = lambda **kw: kw
    aiortc.RTCIceServer = lambda **kw: kw
    aiortc.RTCSessionDescription = lambda **kw: types.SimpleNamespace(**kw)

    class FakePC:
        def __init__(self, configuration=None) -> None:
            self.configuration = configuration
            self.iceGatheringState = "complete"
            self.connectionState = "new"
            self.closed = False
            self.localDescription = types.SimpleNamespace(sdp="v=0\r\n", type="answer")
            self._handlers: dict[str, list] = {}

        def on(self, event: str):
            def deco(fn):
                self._handlers.setdefault(event, []).append(fn)
                return fn
            return deco

        async def setRemoteDescription(self, _desc) -> None:
            pass

        def addTrack(self, _track) -> None:
            pass

        async def createAnswer(self):
            return self.localDescription

        async def setLocalDescription(self, _desc) -> None:
            pass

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

    class FakePacket:
        def __init__(self, data: bytes = b"") -> None:
            self.data = bytes(data)
            self.pts = None
            self.dts = None
            self.time_base = None

        def __bytes__(self) -> bytes:
            return self.data

    av = types.ModuleType("av")
    av.AudioFrame = object
    av.AudioResampler = lambda **_: None
    av.CodecContext = types.SimpleNamespace(create=lambda *_: types.SimpleNamespace(decode=lambda _p: []))
    av.Packet = FakePacket
    av.VideoFrame = FakeVideoFrame

    sys.modules["aiohttp"] = aiohttp
    sys.modules["aiohttp.web"] = web
    sys.modules["aiortc"] = aiortc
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
        os.environ["STREAM_BRIDGE_SECRET"] = "test-secret-key"
        os.environ["ENV"] = "test"
        os.environ.pop("ALLOWED_ORIGINS", None)
        os.environ.pop("TURN_SECRET", None)
        server.ACTIVE_BY_BOOKING.clear()
        server.ACTIVE_BY_CONSOLE.clear()
        server.PEER_CONNECTIONS.clear()
        server.REVOKED_BOOKINGS.clear()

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

        # Wrong secret
        with self.assertRaises(server.web.HTTPUnauthorized):
            server.verify_stream_token(tok, "wrong-secret", now=now)

        # Expired
        with self.assertRaises(server.web.HTTPUnauthorized):
            server.verify_stream_token(tok, "test-secret-key", now=now + 120)

        # Wrong alg
        bad_alg = _make_hs256_jwt(claims, "test-secret-key", header={"alg": "none"})
        with self.assertRaises(server.web.HTTPUnauthorized):
            server.verify_stream_token(bad_alg, "test-secret-key", now=now)

        # Missing claim
        missing = _make_hs256_jwt({"bookingId": "b1", "exp": now + 60}, "test-secret-key")
        with self.assertRaises(server.web.HTTPUnauthorized):
            server.verify_stream_token(missing, "test-secret-key", now=now)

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

    def test_cors_origins(self) -> None:
        self.assertEqual(server.get_allowed_origins(), {"https://pxraid.com"})
        os.environ["ALLOWED_ORIGINS"] = "http://localhost:3000, https://staging.pxraid.com/"
        self.assertEqual(
            server.get_allowed_origins(),
            {"https://pxraid.com", "http://localhost:3000", "https://staging.pxraid.com"},
        )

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

                # Mismatched body -> 403
                req_mismatch = FakeRequest(
                    "POST",
                    "/offer",
                    body={"sdp": "v=0", "type": "offer", "booking_id": "other", "console_id": "c1"},
                )
                req_mismatch["stream_claims"] = claims1
                resp = await server.handle_offer(req_mismatch)
                self.assertEqual(resp.status, 403)

                # Valid offer -> 200
                req_ok = FakeRequest(
                    "POST",
                    "/offer",
                    body={"sdp": "v=0", "type": "offer", "booking_id": "b1", "console_id": "c1"},
                )
                req_ok["stream_claims"] = claims1
                resp1 = await server.handle_offer(req_ok)
                self.assertEqual(resp1.status, 200)
                first_pc = server.ACTIVE_BY_BOOKING["b1"].pc

                # Different booking on same console -> 409
                claims2 = {"bookingId": "b2", "consoleId": "c1", "userId": "u2", "exp": now + 60, "jti": "j2"}
                req_conflict = FakeRequest(
                    "POST",
                    "/offer",
                    body={"sdp": "v=0", "type": "offer", "booking_id": "b2", "console_id": "c1"},
                )
                req_conflict["stream_claims"] = claims2
                resp_conflict = await server.handle_offer(req_conflict)
                self.assertEqual(resp_conflict.status, 409)

                # Same booking reconnects -> closes previous pc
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

                # Internal revoke -> closes active session and blocks token reuse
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

                # Short exp triggers hard server-side teardown
                claims_short = {"bookingId": "b3", "consoleId": "c2", "userId": "u3", "exp": server.time.time() + 0.05, "jti": "j3"}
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

    def test_black_frame_yuv_and_queue_size(self) -> None:
        session = server.ChiakiSession()
        self.assertEqual(session.video_queue.maxsize, 1)
        track = server.BridgeVideoTrack(session, width=320, height=180, fps=60)
        frame = track._make_black_frame()
        self.assertEqual(frame.planes[0].data, b"\x00" * (320 * 180))
        self.assertEqual(frame.planes[1].data, b"\x80" * (160 * 90))
        self.assertEqual(frame.planes[2].data, b"\x80" * (160 * 90))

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

    def test_gamepad_mask_blocks_ps_and_share_for_renters(self) -> None:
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
        orig_codec_env = os.environ.get("CHIAKI_CODEC")
        orig_pt_env = os.environ.get("H264_PASSTHROUGH")
        orig_br_env = os.environ.get("CHIAKI_BITRATE")
        server._aiortc_h264 = types.SimpleNamespace(
            H264Encoder=types.SimpleNamespace(pack=lambda _pkt: ([], 0)),
            MIN_BITRATE=2_500_000,
            DEFAULT_BITRATE=3_800_000,
            MAX_BITRATE=4_500_000,
        )
        os.environ["CHIAKI_CODEC"] = "h264"
        os.environ["H264_PASSTHROUGH"] = "1"
        os.environ.pop("CHIAKI_BITRATE", None)
        try:
            session = server.ChiakiSession(quality="balanced")
            self.assertTrue(session.h264_passthrough)
            self.assertIsNone(session._video_decoder)
            self.assertEqual(session.effective_chiaki_bitrate_kbps, 3800)

            sps = b"\x67\x42\xe0\x1f\xaa"
            pps = b"\x68\xce\x38\x80"
            idr = b"\x65\x88\x84\x21"
            p_frame = b"\x41\x9a\x22\x10"

            # Standalone SPS+PPS buffer is cached and not queued alone.
            session._passthrough_video(b"\x00\x00\x00\x01" + sps + b"\x00\x00\x01" + pps)
            self.assertTrue(session.video_queue.empty())
            self.assertFalse(session._stream_ready)

            # IDR without inline SPS/PPS gets cached SPS+PPS prepended.
            session._passthrough_video(b"\x00\x00\x00\x01" + idr)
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
                    b"\x00\x00\x00\x01" + sps + b"\x00\x00\x00\x01" + pps + b"\x00\x00\x00\x01" + idr,
                )
                self.assertEqual(pkt1.pts, pkt1.dts)
                self.assertGreater(pkt1.pts, 0)

                # Subsequent P-frame should NOT prepend SPS/PPS again.
                session._passthrough_video(b"\x00\x00\x00\x01" + p_frame)
                pkt2 = await track.recv()
                self.assertEqual(bytes(pkt2), b"\x00\x00\x00\x01" + p_frame)
                self.assertGreater(pkt2.pts, pkt1.pts)

            asyncio.run(_recv_checks())

            # HEVC or disabled flag falls back to decoder path.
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
            if orig_codec_env is None:
                os.environ.pop("CHIAKI_CODEC", None)
            else:
                os.environ["CHIAKI_CODEC"] = orig_codec_env
            if orig_pt_env is None:
                os.environ.pop("H264_PASSTHROUGH", None)
            else:
                os.environ["H264_PASSTHROUGH"] = orig_pt_env
            if orig_br_env is None:
                os.environ.pop("CHIAKI_BITRATE", None)
            else:
                os.environ["CHIAKI_BITRATE"] = orig_br_env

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


if __name__ == "__main__":
    unittest.main()
