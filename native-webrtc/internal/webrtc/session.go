package webrtc

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"os"
	"os/exec"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/pion/rtcp"
	"github.com/pion/webrtc/v4"
	"github.com/pion/webrtc/v4/pkg/media"
	"github.com/pxraid/ps5-webrtc-bridge/native-webrtc/internal/bridge"
)

type ICEServerConfig struct {
	URLs       []string `json:"urls"`
	Username   string   `json:"username,omitempty"`
	Credential string   `json:"credential,omitempty"`
}

type Credentials struct {
	PSNToken      string `json:"psn_token,omitempty"`
	PSNAccountID  string `json:"psn_account_id,omitempty"`
	PSNDeviceName string `json:"psn_device_name,omitempty"`
	PSNDeviceUID  string `json:"psn_device_uid,omitempty"`
	PS5Host       string `json:"ps5_host,omitempty"`
	RegistKey     string `json:"regist_key,omitempty"`
	Morning       string `json:"morning,omitempty"`
}

type QualityConfig struct {
	Resolution        string `json:"resolution"`
	Width             int    `json:"width"`
	Height            int    `json:"height"`
	FPS               int    `json:"fps"`
	ChiakiBitrateKbps int    `json:"chiaki_bitrate_kbps"`
	Codec             string `json:"codec"`
}

type OfferRequest struct {
	SDP          string            `json:"sdp"`
	Type         string            `json:"type"`
	BookingID    string            `json:"booking_id"`
	ConsoleID    string            `json:"console_id"`
	Exp          float64           `json:"exp"`
	AllowPS      bool              `json:"allow_ps_button"`
	AutoOpenGame *bool             `json:"auto_open_game,omitempty"`
	ICEServers   []ICEServerConfig `json:"ice_servers"`
	Quality      QualityConfig     `json:"quality"`
	Credentials  Credentials       `json:"credentials"`
}

type OfferResponse struct {
	SDP  string `json:"sdp"`
	Type string `json:"type"`
}

type Telemetry struct {
	Interval time.Duration

	mu           sync.Mutex
	windowStart  time.Time
	winRx        uint64
	winDropped   uint64
	winSent      uint64
	winDeltaSum  time.Duration
	winDeltaMax  time.Duration
	winDeltaCnt  uint64
	totalRx      uint64
	totalDropped uint64
	totalSent    uint64
}

func NewTelemetry(interval time.Duration) *Telemetry {
	return &Telemetry{
		Interval:    interval,
		windowStart: time.Now(),
	}
}

func (t *Telemetry) RecordRx() {
	t.mu.Lock()
	t.winRx++
	t.totalRx++
	t.maybeLogLocked(time.Now(), false)
	t.mu.Unlock()
}

func (t *Telemetry) RecordDrop() {
	t.mu.Lock()
	t.winDropped++
	t.totalDropped++
	t.maybeLogLocked(time.Now(), false)
	t.mu.Unlock()
}

func (t *Telemetry) RecordSent(delta time.Duration) {
	now := time.Now()
	t.mu.Lock()
	t.winSent++
	t.totalSent++
	t.winDeltaCnt++
	t.winDeltaSum += delta
	if delta > t.winDeltaMax {
		t.winDeltaMax = delta
	}
	t.maybeLogLocked(now, false)
	t.mu.Unlock()
}

func (t *Telemetry) Flush() {
	t.mu.Lock()
	t.maybeLogLocked(time.Now(), true)
	t.mu.Unlock()
}

func (t *Telemetry) maybeLogLocked(now time.Time, force bool) {
	if t.Interval <= 0 {
		return
	}
	elapsed := now.Sub(t.windowStart)
	if !force && elapsed < t.Interval {
		return
	}
	if t.winRx == 0 && t.winDropped == 0 && t.winSent == 0 {
		t.windowStart = now
		return
	}
	var avgMs float64
	if t.winDeltaCnt > 0 {
		avgMs = float64(t.winDeltaSum.Microseconds()) / float64(t.winDeltaCnt) / 1000.0
	}
	maxMs := float64(t.winDeltaMax.Microseconds()) / 1000.0
	log.Printf(
		"native_video_telemetry interval=%.2fs rx=%d dropped=%d sent=%d delta_ms(avg=%.2f max=%.2f) totals(rx=%d dropped=%d sent=%d)",
		elapsed.Seconds(),
		t.winRx,
		t.winDropped,
		t.winSent,
		avgMs,
		maxMs,
		t.totalRx,
		t.totalDropped,
		t.totalSent,
	)
	t.windowStart = now
	t.winRx = 0
	t.winDropped = 0
	t.winSent = 0
	t.winDeltaSum = 0
	t.winDeltaMax = 0
	t.winDeltaCnt = 0
}

type Session struct {
	BookingID string
	ConsoleID string

	pc         *webrtc.PeerConnection
	videoTrack *webrtc.TrackLocalStaticSample
	audioTrack *webrtc.TrackLocalStaticSample

	cmd        *exec.Cmd
	stdin      io.WriteCloser
	stdinMu    sync.Mutex
	lastIDRReq int64

	statusMu      sync.Mutex
	statusDC      *webrtc.DataChannel
	statusHistory []bridge.StatusEvent
	streamReady   atomic.Bool
	streamFailed  atomic.Bool

	allowPS        bool
	autoOpenGame   bool
	autoOpenOnce   sync.Once
	sawManualInput atomic.Bool
	ctx            context.Context

	telemetry *Telemetry
	cancel    context.CancelFunc
	closeOnce sync.Once
	closed    atomic.Bool
}

const (
	defaultUDPPortMin = 40200
	defaultUDPPortMax = 41200
	recommendedUDPBuf = 8388608 // 8 MB
)

// CheckUDPBufferLimits checks Linux UDP socket buffer limits and logs a warning if below recommendedUDPBuf.
func CheckUDPBufferLimits() {
	check := func(path, name string) {
		raw, err := os.ReadFile(path)
		if err != nil {
			log.Printf("[webrtc] warn: could not read %s: %v", path, err)
			return
		}
		val, err := strconv.Atoi(strings.TrimSpace(string(raw)))
		if err != nil {
			log.Printf("[webrtc] warn: invalid value in %s: %q", path, strings.TrimSpace(string(raw)))
			return
		}
		if val < recommendedUDPBuf {
			log.Printf("[webrtc] WARN: %s=%d is below recommended %d (run: sudo sysctl -w net.core.rmem_max=%d net.core.wmem_max=%d)",
				name, val, recommendedUDPBuf, recommendedUDPBuf, recommendedUDPBuf)
		} else {
			log.Printf("[webrtc] ok: %s=%d", name, val)
		}
	}

	check("/proc/sys/net/core/rmem_max", "net.core.rmem_max")
	check("/proc/sys/net/core/wmem_max", "net.core.wmem_max")
}

func newWebRTCAPI() (*webrtc.API, error) {
	se := webrtc.SettingEngine{}

	minPort := parseEnvUint16("WEBRTC_UDP_PORT_MIN", defaultUDPPortMin)
	maxPort := parseEnvUint16("WEBRTC_UDP_PORT_MAX", defaultUDPPortMax)
	if err := se.SetEphemeralUDPPortRange(minPort, maxPort); err != nil {
		return nil, fmt.Errorf("set udp port range %d-%d: %w", minPort, maxPort, err)
	}

	if publicIP := strings.TrimSpace(os.Getenv("WEBRTC_PUBLIC_IP")); publicIP != "" {
		se.SetNAT1To1IPs([]string{publicIP}, webrtc.ICECandidateTypeHost)
	}

	m := &webrtc.MediaEngine{}
	if err := m.RegisterDefaultCodecs(); err != nil {
		return nil, fmt.Errorf("register default codecs: %w", err)
	}

	return webrtc.NewAPI(
		webrtc.WithMediaEngine(m),
		webrtc.WithSettingEngine(se),
	), nil
}

func parseEnvUint16(key string, fallback uint16) uint16 {
	raw := strings.TrimSpace(os.Getenv(key))
	if raw == "" {
		return fallback
	}
	v, err := strconv.ParseUint(raw, 10, 16)
	if err != nil || v == 0 {
		log.Printf("[webrtc] warn: invalid %s=%q, using default %d", key, raw, fallback)
		return fallback
	}
	return uint16(v)
}

func ParseTelemetryInterval() time.Duration {
	raw := os.Getenv("TELEMETRY_LOG_INTERVAL")
	if raw == "" {
		return 5 * time.Second
	}
	sec, err := strconv.ParseFloat(raw, 64)
	if err != nil {
		return 5 * time.Second
	}
	if sec <= 0 {
		return 0
	}
	return time.Duration(sec * float64(time.Second))
}

func StartSession(parentCtx context.Context, bridgeBin string, req OfferRequest, onClose func(*Session)) (*Session, OfferResponse, error) {
	ctx, cancel := context.WithCancel(parentCtx)

	iceServers := make([]webrtc.ICEServer, 0, len(req.ICEServers))
	for _, s := range req.ICEServers {
		iceServers = append(iceServers, webrtc.ICEServer{
			URLs:       s.URLs,
			Username:   s.Username,
			Credential: s.Credential,
		})
	}

	api, err := newWebRTCAPI()
	if err != nil {
		cancel()
		return nil, OfferResponse{}, err
	}

	pc, err := api.NewPeerConnection(webrtc.Configuration{ICEServers: iceServers})
	if err != nil {
		cancel()
		return nil, OfferResponse{}, err
	}

	videoTrack, err := webrtc.NewTrackLocalStaticSample(
		webrtc.RTPCodecCapability{MimeType: webrtc.MimeTypeH264, ClockRate: 90000},
		"video",
		"ps5-stream",
	)
	if err != nil {
		_ = pc.Close()
		cancel()
		return nil, OfferResponse{}, err
	}

	audioTrack, err := webrtc.NewTrackLocalStaticSample(
		webrtc.RTPCodecCapability{MimeType: webrtc.MimeTypeOpus, ClockRate: 48000, Channels: 2},
		"audio",
		"ps5-stream",
	)
	if err != nil {
		_ = pc.Close()
		cancel()
		return nil, OfferResponse{}, err
	}

	videoSender, err := pc.AddTrack(videoTrack)
	if err != nil {
		_ = pc.Close()
		cancel()
		return nil, OfferResponse{}, err
	}
	if _, err := pc.AddTrack(audioTrack); err != nil {
		_ = pc.Close()
		cancel()
		return nil, OfferResponse{}, err
	}

	sess := &Session{
		BookingID:    req.BookingID,
		ConsoleID:    req.ConsoleID,
		pc:           pc,
		videoTrack:   videoTrack,
		audioTrack:   audioTrack,
		allowPS:      req.AllowPS,
		autoOpenGame: req.AutoOpenGame != nil && *req.AutoOpenGame && !req.AllowPS,
		ctx:          ctx,
		telemetry:    NewTelemetry(ParseTelemetryInterval()),
		cancel:       cancel,
	}

	pc.OnConnectionStateChange(func(state webrtc.PeerConnectionState) {
		log.Printf("native peer connection state=%s booking=%s", state.String(), req.BookingID)
		if state == webrtc.PeerConnectionStateFailed || state == webrtc.PeerConnectionStateClosed {
			sess.Close()
			if onClose != nil {
				onClose(sess)
			}
		}
	})

	pc.OnDataChannel(func(dc *webrtc.DataChannel) {
		switch dc.Label() {
		case "status":
			sess.attachStatusChannel(dc)
		case "gamepad":
			dc.OnMessage(func(msg webrtc.DataChannelMessage) {
				if msg.IsString {
					var gs bridge.GamepadState
					if json.Unmarshal(msg.Data, &gs) == nil {
						sess.sawManualInput.Store(true)
						sess.sendStdin(bridge.FormatGamepadCommand(gs, req.AllowPS))
					}
				}
			})
		}
	})

	if err := pc.SetRemoteDescription(webrtc.SessionDescription{
		Type: webrtc.SDPTypeOffer,
		SDP:  req.SDP,
	}); err != nil {
		sess.Close()
		return nil, OfferResponse{}, err
	}

	answer, err := pc.CreateAnswer(nil)
	if err != nil {
		sess.Close()
		return nil, OfferResponse{}, err
	}

	gatherDone := webrtc.GatheringCompletePromise(pc)
	if err := pc.SetLocalDescription(answer); err != nil {
		sess.Close()
		return nil, OfferResponse{}, err
	}

	if err := sess.startChiakiBridge(ctx, bridgeBin, req); err != nil {
		sess.Close()
		return nil, OfferResponse{}, err
	}

	// Forward RTCP PLI / FIR directly to chiaki-bridge ("K\n") for instant keyframe recovery.
	go func() {
		for {
			pkts, _, rtcpErr := videoSender.ReadRTCP()
			if rtcpErr != nil {
				return
			}
			for _, pkt := range pkts {
				switch pkt.(type) {
				case *rtcp.PictureLossIndication, *rtcp.FullIntraRequest:
					sess.RequestKeyframe(500 * time.Millisecond)
				}
			}
		}
	}()

	select {
	case <-gatherDone:
	case <-time.After(2 * time.Second):
	case <-ctx.Done():
		sess.Close()
		return nil, OfferResponse{}, ctx.Err()
	}

	localDesc := pc.LocalDescription()
	return sess, OfferResponse{SDP: localDesc.SDP, Type: localDesc.Type.String()}, nil
}

func (s *Session) startChiakiBridge(ctx context.Context, bridgeBin string, req OfferRequest) error {
	cmd := exec.CommandContext(ctx, bridgeBin)
	env := []string{}
	for _, key := range []string{"PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR"} {
		if v := os.Getenv(key); v != "" {
			env = append(env, key+"="+v)
		}
	}
	res := req.Quality.Resolution
	if res == "" {
		res = "720p"
	}
	fps := req.Quality.FPS
	if fps <= 0 {
		fps = 60
	}
	bitrate := req.Quality.ChiakiBitrateKbps
	if bitrate <= 0 {
		bitrate = 3800
	}
	env = append(env,
		"CHIAKI_RESOLUTION="+res,
		"CHIAKI_FPS="+strconv.Itoa(fps),
		"CHIAKI_BITRATE="+strconv.Itoa(bitrate),
		"CHIAKI_CODEC=h264",
	)
	if req.AutoOpenGame != nil {
		// Note: chiaki_bridge.c ignores AUTO_OPEN_GAME; Session.autoOpenGameAfterReady performs the Cross tap.
		if *req.AutoOpenGame {
			env = append(env, "AUTO_OPEN_GAME=1")
		} else {
			env = append(env, "AUTO_OPEN_GAME=0")
		}
	}
	if req.Credentials.PSNToken != "" && req.Credentials.PSNAccountID != "" {
		env = append(env,
			"PSN_OAUTH_TOKEN="+req.Credentials.PSNToken,
			"PSN_ACCOUNT_ID="+req.Credentials.PSNAccountID,
		)
		if req.Credentials.PSNDeviceName != "" {
			env = append(env, "PSN_DEVICE_NAME="+req.Credentials.PSNDeviceName)
		}
		if req.Credentials.PSNDeviceUID != "" {
			env = append(env, "PSN_DEVICE_UID="+req.Credentials.PSNDeviceUID)
		}
	} else {
		env = append(env,
			"PS5_HOST="+req.Credentials.PS5Host,
			"PS5_REGIST_KEY="+req.Credentials.RegistKey,
		)
		if req.Credentials.Morning != "" {
			env = append(env, "PS5_MORNING="+req.Credentials.Morning)
		}
	}
	cmd.Env = env

	stdin, err := cmd.StdinPipe()
	if err != nil {
		return err
	}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		return err
	}
	stderr, err := cmd.StderrPipe()
	if err != nil {
		return err
	}
	if err := cmd.Start(); err != nil {
		return err
	}

	s.cmd = cmd
	s.stdin = stdin

	s.emitStatus(bridge.StatusEvent{
		Type:     "STATUS",
		Stage:    "starting",
		Message:  "جاري البحث عن جهاز PlayStation",
		Progress: 15,
	})

	frameDuration := time.Second / time.Duration(fps)
	go s.readStdoutLoop(stdout, frameDuration)
	go s.readStderrLoop(stderr)
	return nil
}

func (s *Session) readStdoutLoop(r io.Reader, frameDuration time.Duration) {
	var norm bridge.H264AccessUnitNormalizer
	for {
		pkt, err := bridge.ReadPacket(r)
		if err != nil {
			if !errors.Is(err, io.EOF) {
				log.Printf("chiaki-bridge stdout stopped booking=%s: %v", s.BookingID, err)
			}
			return
		}
		rxTime := time.Now()
		switch pkt.Type {
		case bridge.PacketVideo:
			s.telemetry.RecordRx()
			au, _, skip := norm.Prepare(pkt.Payload)
			if au == nil {
				if skip == bridge.SkipPreIDR {
					s.telemetry.RecordDrop()
				}
				continue
			}
			if writeErr := s.videoTrack.WriteSample(media.Sample{
				Data:     au,
				Duration: frameDuration,
			}); writeErr != nil {
				s.telemetry.RecordDrop()
				continue
			}
			s.telemetry.RecordSent(time.Since(rxTime))
			if s.streamReady.CompareAndSwap(false, true) {
				s.emitStatus(bridge.StatusEvent{
					Type:     "STREAM_READY",
					Stage:    "ready",
					Message:  "تم الاتصال بالبث المباشر",
					Progress: 100,
				})
				if s.autoOpenGame && !s.allowPS {
					s.autoOpenOnce.Do(func() {
						go s.autoOpenGameAfterReady()
					})
				}
			}
		case bridge.PacketAudio:
			// Direct Opus passthrough to WebRTC without PCM decode/re-encode.
			_ = s.audioTrack.WriteSample(media.Sample{
				Data:     pkt.Payload,
				Duration: 20 * time.Millisecond,
			})
		}
	}
}

func parseAutoOpenGameDelay() time.Duration {
	raw := strings.TrimSpace(os.Getenv("AUTO_OPEN_GAME_DELAY_SEC"))
	if raw == "" {
		return 2 * time.Second
	}
	sec, err := strconv.ParseFloat(raw, 64)
	if err != nil || sec < 0 {
		return 2 * time.Second
	}
	return time.Duration(sec * float64(time.Second))
}

func (s *Session) autoOpenGameAfterReady() {
	delay := parseAutoOpenGameDelay()
	if delay > 0 {
		timer := time.NewTimer(delay)
		defer timer.Stop()
		select {
		case <-s.ctx.Done():
			return
		case <-timer.C:
		}
	}
	if s.allowPS || s.closed.Load() || s.streamFailed.Load() || !s.streamReady.Load() || s.sawManualInput.Load() {
		return
	}
	s.sendStdin(bridge.FormatGamepadCommand(bridge.GamepadState{Btns: []any{1}}, s.allowPS))

	releaseTimer := time.NewTimer(120 * time.Millisecond)
	defer releaseTimer.Stop()
	select {
	case <-s.ctx.Done():
		return
	case <-releaseTimer.C:
	}
	if s.closed.Load() || s.sawManualInput.Load() {
		return
	}
	s.sendStdin(bridge.FormatGamepadCommand(bridge.GamepadState{Btns: []any{0}}, s.allowPS))
}

func (s *Session) readStderrLoop(r io.Reader) {
	scanner := bufio.NewScanner(r)
	for scanner.Scan() {
		line := scanner.Text()
		log.Printf("%s", line)
		if ev := bridge.TranslateChiakiStderr(line); ev != nil {
			s.emitStatus(*ev)
		}
	}
	if !s.closed.Load() && !s.streamFailed.Load() {
		msg := "توقفت جلسة الاتصال بجهاز PlayStation قبل بدء البث. اضغط إعادة المحاولة."
		if s.streamReady.Load() {
			msg = "انقطع البث المباشر من جهاز PlayStation."
		}
		s.emitStatus(bridge.StatusEvent{
			Type:    "STREAM_FAILED",
			Stage:   "process_exited",
			Message: msg,
		})
	}
}

func (s *Session) RequestKeyframe(minInterval time.Duration) {
	now := time.Now().UnixNano()
	prev := atomic.LoadInt64(&s.lastIDRReq)
	if now-prev < minInterval.Nanoseconds() {
		return
	}
	if atomic.CompareAndSwapInt64(&s.lastIDRReq, prev, now) {
		s.sendStdin([]byte("K\n"))
	}
}

func (s *Session) sendStdin(data []byte) {
	s.stdinMu.Lock()
	defer s.stdinMu.Unlock()
	if s.stdin != nil {
		_, _ = s.stdin.Write(data)
	}
}

func (s *Session) attachStatusChannel(dc *webrtc.DataChannel) {
	flush := func() {
		s.statusMu.Lock()
		defer s.statusMu.Unlock()
		s.statusDC = dc
		for _, ev := range s.statusHistory {
			if raw, err := json.Marshal(ev); err == nil {
				_ = dc.SendText(string(raw))
			}
		}
	}
	dc.OnOpen(flush)
	if dc.ReadyState() == webrtc.DataChannelStateOpen {
		flush()
	}
}

func (s *Session) emitStatus(ev bridge.StatusEvent) {
	if ev.Type == "STREAM_FAILED" {
		if !s.streamFailed.CompareAndSwap(false, true) {
			return
		}
	}
	s.statusMu.Lock()
	s.statusHistory = append(s.statusHistory, ev)
	dc := s.statusDC
	s.statusMu.Unlock()

	if dc != nil && dc.ReadyState() == webrtc.DataChannelStateOpen {
		if raw, err := json.Marshal(ev); err == nil {
			_ = dc.SendText(string(raw))
		}
	}
}

func (s *Session) IsClosed() bool {
	return s.closed.Load()
}

func (s *Session) Close() {
	s.closeOnce.Do(func() {
		s.closed.Store(true)
		s.telemetry.Flush()
		s.cancel()
		s.stdinMu.Lock()
		if s.stdin != nil {
			_ = s.stdin.Close()
			s.stdin = nil
		}
		s.stdinMu.Unlock()
		if s.cmd != nil && s.cmd.Process != nil {
			_ = s.cmd.Process.Kill()
			_, _ = s.cmd.Process.Wait()
		}
		if s.pc != nil {
			_ = s.pc.Close()
		}
	})
}
