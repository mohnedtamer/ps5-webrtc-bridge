# Root Cause Analysis & Native WebRTC Migration Plan (`ps5-webrtc-bridge`)

## 1. Executive Summary

The current streaming pipeline (`app/chiaki_bridge.c` -> stdout pipe -> `app/server.py` -> `aiortc` -> browser) runs **all** control-plane HTTP/Supabase work, `chiaki-bridge` I/O, H.264 NALU parsing, audio Opus decode/resample/re-encode, RTP packetization, SRTP encryption, and 125 Hz gamepad SCTP DataChannels inside a **single Python `asyncio` process** (`app/server.py`).

Even with `H264_PASSTHROUGH=1` (zero video re-encoding), `aiortc` + Python `asyncio` remains a structural bottleneck under real 720p60/1080p60 PS5 streaming loads:

1. **Single-thread event loop & GIL contention**: `chiaki-bridge` stdout reads, `AudioDecoder`/`AudioResampler` (Opus -> s16 PCM -> Opus), `_split_annexb_nalus`, `aiortc` `H264Encoder.pack`, `RTCRtpSender._run_rtp` SRTP encryption, and SCTP DataChannel traffic all share one Python event loop.
2. **Double Opus processing**: `chiaki-ng` already delivers Opus audio packets (`'A'`), yet `server.py` decodes them to PCM (`CodecContext.create("opus", "r")`), resamples, pushes to `audio_queue`, and lets `aiortc` re-encode back to Opus.
3. **Python RTP/RTCP & pacing overhead**: At 5–12 Mbps 1080p60 (~500–1,000+ RTP packets/sec), per-packet Python object creation, `asyncio` timer jitter, and lack of direct RTCP PLI/FIR -> `chiaki_session_request_idr()` wiring cause `video_queue(maxsize=1)` evictions and WebRTC jitter buffer spikes (`JB ms` in `web/webrtc.js`).
4. **Measurement first (Step 1)**: `VideoTelemetry` (`TELEMETRY_LOG_INTERVAL`, default `5.0`s) is now wired into `app/server.py` to record exact `delta_ms` (from `chiaki_bridge` stdout read to WebRTC track output), `queue_ms` (time waiting in `video_queue`), and drop counts by cause (`pre_idr`, `preserve_idr`, `queue_evict`, `decode_err`).

---

## 2. Current Pipeline & Bottleneck Map

```
PS5 (Remote Play)
  │
  ▼ UDP/Chiaki
chiaki-bridge (C / libchiaki)
  │ stdout pipe: [1B type ('V'|'A'|'H')][4B u32 LE len][payload]
  │ stdin  pipe: "K\n" (IDR), "C <mask> <l2> <r2> <lx> <ly> <rx> <ry>\n"
  ▼
app/server.py (Single Python asyncio loop + GIL)
  ├── _read_stdout() -> _split_annexb_nalus() -> video_queue (maxsize=1)
  ├── _decode_audio() -> Opus decode + s16 resample -> audio_queue (maxsize=4)
  ├── BridgeVideoTrack.recv() -> Packet / SessionH264Encoder (libx264 fallback)
  └── aiortc RTCPeerConnection
        ├── H264Encoder.pack() (Python FU-A / STAP-A)
        ├── Opus re-encode + pacing
        ├── SRTP encryption + UDP sendto
        └── SCTP DataChannels ("status", "gamepad" @ 125 Hz)
  │
  ▼ ICE / TURN (coturn: turn.pxraid.com)
Browser (pxraid.com / web/webrtc.js)
```

### Observed Architectural Chokepoints
- **Upstream of `BridgeVideoTrack.recv()`** (measured directly by Step 1 `VideoTelemetry`):
  - `queue_ms`: delay while frames wait in `video_queue` for `aiortc` to call `recv()`.
  - `queue_evict` / `preserve_idr`: frames dropped because `aiortc` did not drain `video_queue` before the next PS5 frame arrived.
- **Downstream of `BridgeVideoTrack.recv()`** (inside `aiortc`, invisible to `BridgeVideoTrack`):
  - Pure-Python RTP packetization (`H264Encoder.pack`), `RTCRtpSender` coroutine scheduling/pacing, and `pylibsrtp` wrapping.
  - No native RTCP `PictureLossIndication` (PLI) / `FullIntraRequest` (FIR) callback forwarding from `RTCRtpSender` to `chiaki-bridge` stdin (`K\n`).

---

## 3. Architecture Comparison

| Criterion | Option A: Tune `aiortc` in Python | Option B: Go + `pion/webrtc/v4` Media Engine *(Recommended)* | Option C: GStreamer (`webrtcbin`) or C++/Rust (`libdatachannel`) |
|---|---|---|---|
| **Video Path Performance** | Bounded by Python GIL, `asyncio` loop, and Python RTP/SRTP | Native goroutines, compiled RTP FU-A/STAP-A packetization, compiled SRTP/DTLS/SCTP, zero GIL | Native C/C++/Rust performance; zero GC |
| **Audio Path** | Opus -> PCM -> Opus re-encode | **Zero-transcode Opus passthrough** via `TrackLocalStaticSample` (`MimeTypeOpus`) | Zero-transcode possible, more glue code |
| **RTCP PLI/FIR -> IDR** | Not exposed cleanly to `ChiakiSession` | Native `sender.ReadRTCP()` directly triggers `K\n` to `chiaki-bridge` on PLI/FIR | Supported, requires GLib pad/signal plumbing (GStreamer) or custom C++ callbacks |
| **Process / Crash Isolation** | `chiaki-bridge` already isolated as subprocess | Keeps `chiaki-bridge` subprocess isolated (same binary protocol `'V'`/`'A'`/`'H'`) | Same if wrapping `chiaki-bridge` |
| **Container & Build Complexity** | Minimal (`python:3.12-slim`) | Simple single static Go binary + existing `chiaki-bridge` | GStreamer adds heavy `gst-plugins-*` + GLib deps; C++/Rust slows iteration |
| **Compatibility (`pxraid.com`, `coturn`, Supabase)** | Native | **100% compatible** via Control-Plane / Media-Plane split or shared HTTP contract | Compatible, higher maintenance |

### Why **Go + `pion/webrtc/v4`** Wins
1. **Minimal blast radius**: `app/chiaki_bridge.c` already speaks a clean 5-byte framed binary stream (`V`, `A`, `H`) and line-based stdin (`K`, `C ...`). Go reads this pipe directly in dedicated goroutines with zero C rewrite.
2. **True zero-transcode A/V**: Both H.264 (`V`) and Opus (`A`) pass directly into `pion`'s `TrackLocalStaticSample` (`WriteSample`), eliminating PyAV video wrapping *and* double Opus transcoding.
3. **Production-proven WebRTC stack**: `pion/webrtc/v4` supports Chrome/Safari/Firefox H.264 packetization modes, `coturn` UDP/TCP/TLS ICE candidates, SCTP unreliable DataChannels (`ordered: false, maxRetransmits: 0` for `gamepad`), and direct RTCP PLI/FIR/NACK handling.
4. **Gradual, reversible rollout**: Python (`app/server.py`) can stay as the **Control Plane** (CORS, HS256 JWT verification, Supabase `console_psn_tokens` lookup & Sony OAuth token refresh, `coturn` HMAC credential generation, booking revocation), delegating only `/offer` media sessions to the Go `pion` **Media Engine** behind a feature flag (`WEBRTC_ENGINE=pion` vs `aiortc`).

---

## 4. Compatibility Design (Zero Breaking Changes)

### 4.1 `pxraid.com` & `web/webrtc.js`
- Browser continues calling the exact same endpoints (`GET /ice-config`, `POST /offer`) with the same HS256 `Authorization: Bearer <stream_token>` header and JSON body (`sdp`, `type`, `quality`, `booking_id`, `console_id`).
- Browser creates the exact same two DataChannels (`status` ordered, `gamepad` unordered `maxRetransmits: 0`).
- `native-webrtc` emits identical `status` JSON messages (`STATUS`, `STREAM_READY`, `STREAM_FAILED`) translated from `chiaki-bridge` stderr.

### 4.2 `coturn` (`turn.pxraid.com`)
- Control plane (`server.py`) generates ephemeral HMAC-SHA1 `TURN_SECRET` credentials capped to `min(3600, token_exp - now)` and sends `iceServers` both to the browser (`/ice-config`) and to `native-webrtc` in the internal `/offer` payload.
- `native-webrtc` passes `iceServers` directly to `webrtc.Configuration{ICEServers: ...}` so relay allocation over `turn:turn.pxraid.com:3478` and `turns:turn.pxraid.com:5349` works identically.

### 4.3 `chiaki-ng` (`app/chiaki_bridge.c`)
- **No breaking changes to `chiaki_bridge.c`** are required for Phase 1.
- `native-webrtc` spawns `chiaki-bridge` with the same env vars (`PSN_OAUTH_TOKEN`, `PSN_ACCOUNT_ID`, `PSN_DEVICE_NAME`, `PSN_DEVICE_UID` or `PS5_HOST`, `PS5_REGIST_KEY`, `PS5_MORNING`, plus `CHIAKI_RESOLUTION`, `CHIAKI_FPS`, `CHIAKI_BITRATE`, `CHIAKI_CODEC=h264`).
- Optional future enhancement: pass a `chiaki-bridge` RTP/UDP or Unix socket flag if pipe syscalls ever show measurable overhead (unlikely compared to `aiortc` savings).

### 4.4 Supabase & Session Control
- `app/server.py` retains all Supabase REST integrations (`console_psn_tokens`, `consoles`, `/auth/v1/user`), Sony OAuth token rotation (`_sony_refresh_token` + `PATCH` persistence), `/psn/link`, and `/internal/revoke`.
- On `/internal/revoke` or token expiry, `server.py` calls `POST http://127.0.0.1:8090/revoke` on `native-webrtc` (in addition to closing any local `aiortc` session).

---

## 5. Phased Rollout & Verification Plan

### Phase 0 — Baseline Telemetry on `aiortc` (Implemented in Step 1)
1. Deploy current `master` with `TELEMETRY_LOG_INTERVAL=5` (default).
2. Run a live PS5 session at `balanced` (720p60) and `high` (1080p60) while watching:
   - Server logs: `video_telemetry ... delta_ms(avg=... max=...) queue_ms(avg=... max=...) dropped=...`
   - Browser HUD (`?diag=1`): `RTT`, `JB`, and `framesDecoded / framesDropped`.
3. Decision gate:
   - If `queue_ms` / `queue_evict` spikes correlate with `JB` spikes, `aiortc` `recv()` starvation is directly confirmed.
   - Even if `queue_ms` is low while browser `JB` is high, the bottleneck lies downstream of `recv()` inside `aiortc`'s RTP pacer/SRTP loop—which `pion` also replaces.

### Phase 1 — `native-webrtc` Scaffold & Unit Verification (Started in Step 2)
- Directory `native-webrtc/` holds the isolated Go `pion/webrtc/v4` media engine (`cmd/media-engine`, `internal/bridge`, `internal/webrtc`, `Dockerfile`).
- Current `app/Dockerfile` and `docker-compose.yml` remain **untouched** so production `master` builds stay 100% stable.

### Phase 2 — Sidecar Integration Behind `WEBRTC_ENGINE=pion`
1. Run `native-webrtc` as a localhost sidecar container (e.g. `127.0.0.1:8090` with `network_mode: host`, sharing `chiaki-bridge` binary).
2. Add an optional `WEBRTC_ENGINE` switch (`aiortc` default, `pion` opt-in) in `app/server.py`:
   - `server.py` authenticates the request, resolves `ConsoleCredentials` + `iceServers`, checks single-session locks, and POSTs `{sdp, type, booking_id, console_id, quality_cfg, ice_servers, credentials, allow_ps_button, auto_open_game, exp}` to `http://127.0.0.1:8090/offer`.
   - `server.py` forwards `/internal/revoke` to `http://127.0.0.1:8090/revoke`.
3. Add SDP codec fallback guard: if a browser refuses H.264, `pion` either rejects cleanly or delegates back to `aiortc` decode+reencode.

### Phase 3 — Live A/B Verification & Cutover
- Compare `aiortc` vs `pion` side-by-side using the same PS5, `coturn`, and `?diag=1` metrics (`delta_ms`, `queue_ms`, browser `JB ms`, `framesDropped`, CPU % in `docker stats`).
- Keep `WEBRTC_ENGINE=aiortc` available as an instant env-var rollback until `pion` passes multi-console soak tests.

---

## 6. Scaffold Layout (`native-webrtc/`)

- `native-webrtc/go.mod` — Go module & `github.com/pion/webrtc/v4` dependency.
- `native-webrtc/Dockerfile` — Multi-stage build compiling `chiaki-bridge` + `native-webrtc` sidecar without altering `app/Dockerfile`.
- `native-webrtc/cmd/media-engine/main.go` — Internal HTTP API (`/health`, `/offer`, `/revoke`) + graceful shutdown.
- `native-webrtc/internal/bridge/protocol.go` — `chiaki-bridge` binary stream parser (`V`/`A`/`H`), H.264 Annex-B SPS/PPS caching & keyframe gating, stderr status translator, and gamepad/IDR stdin commands.
- `native-webrtc/internal/bridge/protocol_test.go` — Go unit tests for binary framing, Annex-B AU normalization, gamepad masking, and stderr translation.
- `native-webrtc/internal/webrtc/session.go` — `pion/webrtc/v4` `PeerConnection` lifecycle, `TrackLocalStaticSample` (`H264` + `Opus`), `status`/`gamepad` DataChannels, RTCP PLI/FIR -> `K\n` fast-path, and timing telemetry.
