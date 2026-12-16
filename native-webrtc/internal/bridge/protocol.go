package bridge

import (
	"bytes"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"math"
	"strings"
)

const MaxBridgePacketBytes = 16 * 1024 * 1024

const (
	PacketVideo       byte = 'V'
	PacketAudio       byte = 'A'
	PacketAudioHeader byte = 'H'
)

const (
	ChiakiButtonCross    uint32 = 1 << 0
	ChiakiButtonShare    uint32 = 1 << 13
	ChiakiButtonTouchpad uint32 = 1 << 14
	ChiakiButtonPS       uint32 = 1 << 15
)

type buttonMapEntry struct {
	Index int
	Bit   uint32
}

var gamepadButtonMap = []buttonMapEntry{
	{0, ChiakiButtonCross},     // Cross
	{1, 1 << 1},                // Circle
	{2, 1 << 2},                // Square
	{3, 1 << 3},                // Triangle
	{4, 1 << 8},                // L1
	{5, 1 << 9},                // R1
	{8, ChiakiButtonShare},     // Share
	{9, 1 << 12},               // Options
	{10, 1 << 10},              // L3
	{11, 1 << 11},              // R3
	{12, 1 << 6},               // D-Pad Up
	{13, 1 << 7},               // D-Pad Down
	{14, 1 << 4},               // D-Pad Left
	{15, 1 << 5},               // D-Pad Right
	{16, ChiakiButtonPS},       // PS
	{17, ChiakiButtonTouchpad}, // Touchpad Click
}

var ErrOversizedPacket = errors.New("chiaki-bridge oversized packet")

type Packet struct {
	Type    byte
	Payload []byte
}

// ReadPacket reads a single framed packet ([1B type][4B u32 LE len][payload]) from chiaki-bridge stdout.
func ReadPacket(r io.Reader) (Packet, error) {
	var hdr [5]byte
	if _, err := io.ReadFull(r, hdr[:]); err != nil {
		return Packet{}, err
	}
	pktType := hdr[0]
	length := binary.LittleEndian.Uint32(hdr[1:5])
	if length > MaxBridgePacketBytes {
		return Packet{}, fmt.Errorf("%w: %d bytes", ErrOversizedPacket, length)
	}
	var payload []byte
	if length > 0 {
		payload = make([]byte, length)
		if _, err := io.ReadFull(r, payload); err != nil {
			return Packet{}, err
		}
	}
	return Packet{Type: pktType, Payload: payload}, nil
}

// SplitAnnexBNALUs splits an H.264 Annex-B byte stream into individual NAL units without start codes.
func SplitAnnexBNALUs(data []byte) [][]byte {
	var nalus [][]byte
	n := len(data)
	i := 0
	start := -1
	startCode := []byte{0x00, 0x00, 0x01}

	for i < n {
		rel := bytes.Index(data[i:], startCode)
		if rel < 0 {
			break
		}
		pos := i + rel
		scStart := pos
		if scStart > 0 && data[scStart-1] == 0 {
			scStart--
		}
		limit := start
		if limit < 0 {
			limit = 0
		}
		for scStart > limit && data[scStart-1] == 0 {
			scStart--
		}
		if start != -1 && scStart > start {
			nalu := data[start:scStart]
			if len(nalu) > 0 {
				nalus = append(nalus, nalu)
			}
		}
		start = pos + 3
		i = start
	}
	if start != -1 && start < n {
		nalu := data[start:]
		if len(nalu) > 0 {
			nalus = append(nalus, nalu)
		}
	}
	return nalus
}

// H264AccessUnitNormalizer caches SPS/PPS, drops leading P/B frames before first IDR,
// and ensures every IDR access unit carries SPS/PPS in Annex-B order (after AUD if present).
type H264AccessUnitNormalizer struct {
	cachedSPS      []byte
	cachedPPS      []byte
	emittedFirstAU bool
}

type SkipReason string

const (
	SkipNone   SkipReason = ""
	SkipEmpty  SkipReason = "empty"
	SkipNonVCL SkipReason = "non_vcl"
	SkipPreIDR SkipReason = "pre_idr"
)

func (n *H264AccessUnitNormalizer) Prepare(payload []byte) (au []byte, isKeyframe bool, skip SkipReason) {
	nalus := SplitAnnexBNALUs(payload)
	if len(nalus) == 0 {
		return nil, false, SkipEmpty
	}

	hasSPS := false
	hasPPS := false
	hasIDR := false
	hasVCL := false
	startsWithAUD := (nalus[0][0] & 0x1F) == 9

	for _, nalu := range nalus {
		nalType := nalu[0] & 0x1F
		switch nalType {
		case 7:
			hasSPS = true
			n.cachedSPS = append([]byte(nil), nalu...)
		case 8:
			hasPPS = true
			n.cachedPPS = append([]byte(nil), nalu...)
		case 5:
			hasIDR = true
			hasVCL = true
		case 1, 2, 3, 4:
			hasVCL = true
		}
	}

	if !hasVCL {
		return nil, false, SkipNonVCL
	}
	if !n.emittedFirstAU && !hasIDR {
		return nil, false, SkipPreIDR
	}

	out := payload
	if hasIDR {
		var prefix bytes.Buffer
		if !hasSPS && len(n.cachedSPS) > 0 {
			prefix.Write([]byte{0x00, 0x00, 0x00, 0x01})
			prefix.Write(n.cachedSPS)
		}
		if !hasPPS && len(n.cachedPPS) > 0 {
			prefix.Write([]byte{0x00, 0x00, 0x00, 0x01})
			prefix.Write(n.cachedPPS)
		}
		if prefix.Len() > 0 {
			if startsWithAUD {
				var rebuilt bytes.Buffer
				rebuilt.Write([]byte{0x00, 0x00, 0x00, 0x01})
				rebuilt.Write(nalus[0])
				rebuilt.Write(prefix.Bytes())
				for _, rem := range nalus[1:] {
					rebuilt.Write([]byte{0x00, 0x00, 0x00, 0x01})
					rebuilt.Write(rem)
				}
				out = rebuilt.Bytes()
			} else {
				out = make([]byte, prefix.Len()+len(payload))
				copy(out, prefix.Bytes())
				copy(out[prefix.Len():], payload)
			}
		}
	}

	n.emittedFirstAU = true
	return out, hasIDR, SkipNone
}

// GamepadState mirrors the JSON payload sent over the "gamepad" DataChannel.
type GamepadState struct {
	Btns     []any   `json:"btns"`
	Touchpad bool    `json:"touchpad"`
	L2       float64 `json:"l2"`
	R2       float64 `json:"r2"`
	LX       float64 `json:"lx"`
	LY       float64 `json:"ly"`
	RX       float64 `json:"rx"`
	RY       float64 `json:"ry"`
}

func isTruthyBtn(v any) bool {
	switch x := v.(type) {
	case bool:
		return x
	case float64:
		return x != 0 && !math.IsNaN(x)
	case int:
		return x != 0
	default:
		return false
	}
}

func clampI16(v float64) int16 {
	if math.IsNaN(v) || math.IsInf(v, 0) {
		return 0
	}
	if v < -1.0 {
		v = -1.0
	} else if v > 1.0 {
		v = 1.0
	}
	scaled := int(math.Round(v * 32767.0))
	if scaled < -32767 {
		return -32767
	}
	if scaled > 32767 {
		return 32767
	}
	return int16(scaled)
}

func clampU8(v float64) uint8 {
	if math.IsNaN(v) || math.IsInf(v, 0) {
		return 0
	}
	if v < 0.0 {
		v = 0.0
	} else if v > 1.0 {
		v = 1.0
	}
	scaled := int(math.Round(v * 255.0))
	if scaled < 0 {
		return 0
	}
	if scaled > 255 {
		return 255
	}
	return uint8(scaled)
}

func BuildGamepadMask(state GamepadState, allowPSButton bool) uint32 {
	var mask uint32
	for _, entry := range gamepadButtonMap {
		if entry.Index < len(state.Btns) && isTruthyBtn(state.Btns[entry.Index]) {
			mask |= entry.Bit
		}
	}
	if state.Touchpad {
		mask |= ChiakiButtonTouchpad
	}
	if !allowPSButton {
		mask &^= (ChiakiButtonPS | ChiakiButtonShare)
	} else {
		mask &^= ChiakiButtonShare
	}
	return mask
}

func FormatGamepadCommand(state GamepadState, allowPSButton bool) []byte {
	mask := BuildGamepadMask(state, allowPSButton)
	return []byte(fmt.Sprintf(
		"C %d %d %d %d %d %d %d\n",
		mask,
		clampU8(state.L2),
		clampU8(state.R2),
		clampI16(state.LX),
		clampI16(state.LY),
		clampI16(state.RX),
		clampI16(state.RY),
	))
}

// StatusEvent matches the JSON contract consumed by web/webrtc.js over the "status" DataChannel.
type StatusEvent struct {
	Type     string `json:"type"`
	Stage    string `json:"stage"`
	Message  string `json:"message"`
	Progress int    `json:"progress,omitempty"`
	Detail   string `json:"detail,omitempty"`
}

func TranslateChiakiStderr(line string) *StatusEvent {
	low := strings.ToLower(line)
	if strings.Contains(low, "psn selected console") {
		return &StatusEvent{
			Type:     "STATUS",
			Stage:    "console_found",
			Message:  "تم العثور على جهاز PlayStation",
			Progress: 35,
		}
	}
	if strings.Contains(low, "websocket_thread_func") ||
		strings.Contains(low, "session request") ||
		strings.Contains(low, "holepunch session creation") {
		return &StatusEvent{
			Type:     "STATUS",
			Stage:    "waking",
			Message:  "جاري إيقاظ الجهاز والتواصل مع سيرفرات سوني",
			Progress: 55,
		}
	}
	if strings.Contains(low, "ctrl connected") || strings.Contains(low, "punching hole") {
		return &StatusEvent{
			Type:     "STATUS",
			Stage:    "opening_stream",
			Message:  "جاري فتح مسار البث المباشر",
			Progress: 80,
		}
	}
	if strings.Contains(low, "failed to punch hole") ||
		strings.Contains(low, "quit event") ||
		strings.Contains(low, "holepunch setup failed") ||
		strings.Contains(low, "list_devices failed") ||
		strings.Contains(low, "session_start failed") ||
		strings.Contains(low, "session_init failed") {
		reason := "تعذر الاتصال بجهاز PlayStation. تأكد من أن الجهاز في وضع Rest Mode ومتصل بالإنترنت."
		if strings.Contains(low, "rp_in_use") || strings.Contains(low, "in use") {
			reason = "جهاز PlayStation قيد الاستخدام حاليًا من جلسة Remote Play أخرى."
		} else if strings.Contains(low, "list_devices failed") {
			reason = "تعذر العثور على جهاز PlayStation مرتبط بالحساب أو انتهت صلاحية الربط."
		} else if strings.Contains(low, "failed to punch hole") || strings.Contains(low, "holepunch setup failed") {
			reason = "تعذر فتح مسار الاتصال المباشر مع الجهاز. تأكد من اتصال الجهاز بالإنترنت ثم أعد المحاولة."
		}
		detail := strings.TrimSpace(line)
		if len(detail) > 300 {
			detail = detail[:300]
		}
		return &StatusEvent{
			Type:    "STREAM_FAILED",
			Stage:   "failed",
			Message: reason,
			Detail:  detail,
		}
	}
	return nil
}
