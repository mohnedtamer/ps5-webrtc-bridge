package bridge

import (
	"bytes"
	"encoding/binary"
	"errors"
	"math"
	"testing"
)

func makeFramePacket(pktType byte, payload []byte) []byte {
	var buf bytes.Buffer
	buf.WriteByte(pktType)
	_ = binary.Write(&buf, binary.LittleEndian, uint32(len(payload)))
	buf.Write(payload)
	return buf.Bytes()
}

func TestReadPacket(t *testing.T) {
	raw := makeFramePacket(PacketVideo, []byte{0x00, 0x00, 0x00, 0x01, 0x65})
	pkt, err := ReadPacket(bytes.NewReader(raw))
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if pkt.Type != PacketVideo || len(pkt.Payload) != 5 {
		t.Fatalf("unexpected packet: %+v", pkt)
	}

	var oversized [5]byte
	oversized[0] = PacketVideo
	binary.LittleEndian.PutUint32(oversized[1:5], MaxBridgePacketBytes+1)
	if _, err := ReadPacket(bytes.NewReader(oversized[:])); !errors.Is(err, ErrOversizedPacket) {
		t.Fatalf("expected ErrOversizedPacket, got %v", err)
	}
}

func TestH264Normalizer(t *testing.T) {
	var norm H264AccessUnitNormalizer
	aud := []byte{0x09, 0xF0}
	sps := []byte{0x67, 0x42, 0xE0, 0x1F, 0xAA}
	pps := []byte{0x68, 0xCE, 0x38, 0x80}
	idr := []byte{0x65, 0x88, 0x84, 0x21}
	pFrame := []byte{0x41, 0x9A, 0x22, 0x10}

	if au, _, skip := norm.Prepare(append([]byte{0, 0, 0, 1}, pFrame...)); au != nil || skip != SkipPreIDR {
		t.Fatalf("expected pre-IDR drop, got au=%v skip=%v", au, skip)
	}

	spsPps := append(append([]byte{0, 0, 0, 1}, sps...), append([]byte{0, 0, 1}, pps...)...)
	if au, _, skip := norm.Prepare(spsPps); au != nil || skip != SkipNonVCL {
		t.Fatalf("expected non-VCL skip, got au=%v skip=%v", au, skip)
	}

	audIdr := append(append([]byte{0, 0, 0, 1}, aud...), append([]byte{0, 0, 0, 1}, idr...)...)
	au, kf, skip := norm.Prepare(audIdr)
	if skip != SkipNone || !kf {
		t.Fatalf("expected keyframe AU, got skip=%v kf=%v", skip, kf)
	}

	expected := bytes.Join([][]byte{aud, sps, pps, idr}, []byte{0, 0, 0, 1})
	expected = append([]byte{0, 0, 0, 1}, expected...)
	if !bytes.Equal(au, expected) {
		t.Fatalf("unexpected normalized AU:\ngot:  %x\nwant: %x", au, expected)
	}
}

func TestGamepadMaskAndClamping(t *testing.T) {
	btns := make([]any, 18)
	btns[0] = float64(1)
	btns[8] = float64(1)
	btns[16] = float64(1)
	btns[17] = float64(1)

	renterMask := BuildGamepadMask(GamepadState{Btns: btns}, false)
	if renterMask&ChiakiButtonCross == 0 || renterMask&ChiakiButtonTouchpad == 0 {
		t.Fatalf("expected Cross and Touchpad set in mask: %d", renterMask)
	}
	if renterMask&(ChiakiButtonPS|ChiakiButtonShare) != 0 {
		t.Fatalf("expected PS and Share masked for renter: %d", renterMask)
	}

	hostMask := BuildGamepadMask(GamepadState{Btns: btns}, true)
	if hostMask&ChiakiButtonPS == 0 || hostMask&ChiakiButtonShare != 0 {
		t.Fatalf("unexpected host mask: %d", hostMask)
	}

	cmd := string(FormatGamepadCommand(GamepadState{LX: math.NaN(), L2: 2.0, R2: -1.0}, false))
	if cmd != "C 0 255 0 0 0 0 0\n" {
		t.Fatalf("unexpected formatted command: %q", cmd)
	}
}

func TestTranslateChiakiStderr(t *testing.T) {
	ev := TranslateChiakiStderr("[chiaki-bridge] PSN selected console: PS5-123")
	if ev == nil || ev.Stage != "console_found" {
		t.Fatalf("unexpected event: %+v", ev)
	}
	failEv := TranslateChiakiStderr("[chiaki:e] !! Failed to punch hole for data connection.")
	if failEv == nil || failEv.Type != "STREAM_FAILED" {
		t.Fatalf("unexpected fail event: %+v", failEv)
	}
}
