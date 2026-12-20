package main

import (
	"bufio"
	"context"
	"encoding/binary"
	"fmt"
	"io"
	"os"
	"os/exec"
	"os/signal"
	"strconv"
	"strings"
	"syscall"
)

const packetVideo byte = 'V'

func resolutionToWH(res string) (int, int) {
	switch strings.ToLower(strings.TrimSpace(res)) {
	case "1080p":
		return 1920, 1080
	case "540p":
		return 960, 540
	case "360p":
		return 640, 360
	default:
		return 1280, 720
	}
}

func parsePositiveInt(key string, fallback int) int {
	raw := strings.TrimSpace(os.Getenv(key))
	if raw == "" {
		return fallback
	}
	v, err := strconv.Atoi(raw)
	if err != nil || v <= 0 {
		return fallback
	}
	return v
}

func findAUD(data []byte, start int) int {
	for i := start; i+4 <= len(data); i++ {
		if data[i] == 0x00 && data[i+1] == 0x00 {
			if data[i+2] == 0x01 && (data[i+3]&0x1F) == 9 {
				return i
			}
			if i+5 <= len(data) && data[i+2] == 0x00 && data[i+3] == 0x01 && (data[i+4]&0x1F) == 9 {
				return i
			}
		}
	}
	return -1
}

func writeVideoPacket(w io.Writer, payload []byte) error {
	var hdr [5]byte
	hdr[0] = packetVideo
	binary.LittleEndian.PutUint32(hdr[1:5], uint32(len(payload)))
	if _, err := w.Write(hdr[:]); err != nil {
		return err
	}
	_, err := w.Write(payload)
	return err
}

func main() {
	width, height := resolutionToWH(os.Getenv("CHIAKI_RESOLUTION"))
	fps := parsePositiveInt("CHIAKI_FPS", 60)
	bitrateKbps := parsePositiveInt("CHIAKI_BITRATE", 2500)

	ffmpegBin, err := exec.LookPath("ffmpeg")
	if err != nil {
		fmt.Fprintf(os.Stderr, "[fake-bridge] error: ffmpeg not found in PATH\n")
		os.Exit(1)
	}

	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()

	// Log stdin commands (gamepad inputs & "K" keyframe requests) to stderr.
	go func() {
		scanner := bufio.NewScanner(os.Stdin)
		for scanner.Scan() {
			line := strings.TrimSpace(scanner.Text())
			if line == "" {
				continue
			}
			if line == "K" {
				fmt.Fprintf(os.Stderr, "[fake-bridge] stdin keyframe request: %s\n", line)
			} else {
				fmt.Fprintf(os.Stderr, "[fake-bridge] stdin command: %s\n", line)
			}
		}
	}()

	fmt.Fprintf(os.Stderr, "[fake-bridge] psn selected console (synthetic test pattern %dx%d@%dfps %dkbps)\n", width, height, fps, bitrateKbps)
	fmt.Fprintf(os.Stderr, "[fake-bridge] ctrl connected\n")

	args := []string{
		"-hide_banner", "-loglevel", "error",
		"-re",
		"-f", "lavfi",
		"-i", fmt.Sprintf("testsrc=size=%dx%d:rate=%d", width, height, fps),
		"-c:v", "libx264",
		"-preset", "ultrafast",
		"-tune", "zerolatency",
		"-profile:v", "baseline",
		"-pix_fmt", "yuv420p",
		"-b:v", fmt.Sprintf("%dk", bitrateKbps),
		"-maxrate", fmt.Sprintf("%dk", bitrateKbps),
		"-bufsize", fmt.Sprintf("%dk", bitrateKbps),
		"-g", strconv.Itoa(fps),
		"-keyint_min", strconv.Itoa(fps),
		"-sc_threshold", "0",
		"-bf", "0",
		"-x264-params", "aud=1:repeat-headers=1:annexb=1",
		"-fflags", "nobuffer",
		"-flush_packets", "1",
		"-f", "h264",
		"pipe:1",
	}

	cmd := exec.CommandContext(ctx, ffmpegBin, args...)
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		fmt.Fprintf(os.Stderr, "[fake-bridge] stdout pipe failed: %v\n", err)
		os.Exit(1)
	}
	cmd.Stderr = os.Stderr

	if err := cmd.Start(); err != nil {
		fmt.Fprintf(os.Stderr, "[fake-bridge] ffmpeg start failed: %v\n", err)
		os.Exit(1)
	}

	buf := make([]byte, 0, 512*1024)
	tmp := make([]byte, 64*1024)
	seenFirstAUD := false

	for {
		n, readErr := stdout.Read(tmp)
		if n > 0 {
			buf = append(buf, tmp[:n]...)

			if !seenFirstAUD {
				first := findAUD(buf, 0)
				if first < 0 {
					if len(buf) > 1024*1024 {
						buf = buf[:0]
					}
					continue
				}
				if first > 0 {
					buf = append(buf[:0], buf[first:]...)
				}
				seenFirstAUD = true
			}

			for {
				next := findAUD(buf, 4)
				if next < 0 {
					break
				}
				if err := writeVideoPacket(os.Stdout, buf[:next]); err != nil {
					fmt.Fprintf(os.Stderr, "[fake-bridge] stdout write stopped: %v\n", err)
					cancel()
					_ = cmd.Wait()
					return
				}
				buf = append(buf[:0], buf[next:]...)
			}
		}
		if readErr != nil {
			if readErr != io.EOF {
				fmt.Fprintf(os.Stderr, "[fake-bridge] ffmpeg read error: %v\n", readErr)
			}
			break
		}
	}

	if seenFirstAUD && len(buf) > 0 {
		_ = writeVideoPacket(os.Stdout, buf)
	}
	_ = cmd.Wait()
}
