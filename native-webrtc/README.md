# native-webrtc (Go + pion/webrtc/v4 Media Engine Scaffold)

This directory contains the initial Go + `pion/webrtc/v4` media engine foundation described in [ROOT_CAUSE_AND_NATIVE_WEBRTC_PLAN.md](../ROOT_CAUSE_AND_NATIVE_WEBRTC_PLAN.md).

It is intentionally isolated from `app/Dockerfile` and `docker-compose.yml` so the existing production container on `master` remains untouched.

## What Is Included
- `cmd/media-engine/main.go`: Local HTTP control-plane endpoint (`/health`, `/offer`, `/revoke`) designed to sit behind `app/server.py` (which handles Supabase, Sony PSN OAuth, JWT verification, and `coturn` HMAC credentials).
- `internal/bridge/protocol.go`:
  - `chiaki-bridge` binary stdout packet reader (`'V'` video, `'A'` Opus audio, `'H'` audio header).
  - H.264 Annex-B AU normalizer (SPS/PPS caching, pre-IDR P/B gating, AUD-aware SPS/PPS injection on IDR).
  - Stderr -> Arabic `STATUS` / `STREAM_FAILED` JSON event translator (matching `app/server.py`).
  - Stdin command formatter (`K\n` IDR request, `C ...` gamepad bitmask with renter PS/Share masking).
- `internal/webrtc/session.go`:
  - `pion/webrtc/v4` `PeerConnection` with `TrackLocalStaticSample` (`video/H264` + zero-transcode `audio/opus`).
  - `status` & `gamepad` SCTP DataChannels.
  - RTCP PLI/FIR listener forwarding keyframe requests directly to `chiaki-bridge`.
  - Per-session video timing telemetry (`delta_ms`, received/dropped/sent counters).
- `Dockerfile`: Multi-stage build compiling `chiaki-bridge` and `media-engine`.

## Local / Docker Development
> Requires Go 1.22+ (for `go mod tidy` / `go test`) or Docker.

```bash
# Run Go protocol unit tests (on a host with Go installed)
cd native-webrtc
go mod tidy
go test ./...

# Build standalone sidecar image
docker build -f native-webrtc/Dockerfile -t ps5-native-webrtc .
```
