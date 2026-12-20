package main

import (
	"context"
	"encoding/json"
	"errors"
	"log"
	"net/http"
	"os"
	"os/exec"
	"os/signal"
	"sync"
	"syscall"
	"time"

	nativewebrtc "github.com/pxraid/ps5-webrtc-bridge/native-webrtc/internal/webrtc"
)

type revokeRequest struct {
	BookingID string `json:"booking_id"`
	ConsoleID string `json:"console_id"`
}

type sessionManager struct {
	mu        sync.Mutex
	byBooking map[string]*nativewebrtc.Session
	byConsole map[string]*nativewebrtc.Session
	bridgeBin string
}

func newSessionManager(bridgeBin string) *sessionManager {
	return &sessionManager{
		byBooking: make(map[string]*nativewebrtc.Session),
		byConsole: make(map[string]*nativewebrtc.Session),
		bridgeBin: bridgeBin,
	}
}

func (m *sessionManager) closeSession(s *nativewebrtc.Session) {
	if s == nil {
		return
	}
	s.Close()
	m.mu.Lock()
	if cur, ok := m.byBooking[s.BookingID]; ok && cur == s {
		delete(m.byBooking, s.BookingID)
	}
	if cur, ok := m.byConsole[s.ConsoleID]; ok && cur == s {
		delete(m.byConsole, s.ConsoleID)
	}
	m.mu.Unlock()
}

func (m *sessionManager) closeAll() {
	m.mu.Lock()
	seen := make(map[*nativewebrtc.Session]struct{})
	for _, s := range m.byBooking {
		seen[s] = struct{}{}
	}
	for _, s := range m.byConsole {
		seen[s] = struct{}{}
	}
	m.byBooking = make(map[string]*nativewebrtc.Session)
	m.byConsole = make(map[string]*nativewebrtc.Session)
	m.mu.Unlock()
	for s := range seen {
		s.Close()
	}
}

func writeJSON(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(v)
}

func main() {
	nativewebrtc.CheckUDPBufferLimits()

	addr := os.Getenv("NATIVE_WEBRTC_ADDR")
	if addr == "" {
		if port := os.Getenv("PORT"); port != "" {
			addr = "127.0.0.1:" + port
		} else {
			addr = "127.0.0.1:8081"
		}
	}
	bridgeBin := os.Getenv("CHIAKI_BRIDGE_BIN")
	if bridgeBin == "" {
		if resolved, err := exec.LookPath("chiaki-bridge"); err == nil {
			bridgeBin = resolved
		} else {
			bridgeBin = "chiaki-bridge"
		}
	}

	mgr := newSessionManager(bridgeBin)
	mux := http.NewServeMux()

	mux.HandleFunc("GET /health", func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, http.StatusOK, map[string]any{
			"ok":     true,
			"engine": "pion-webrtc-v4",
		})
	})

	mux.HandleFunc("GET /test", func(w http.ResponseWriter, r *http.Request) {
		testHTML := os.Getenv("TEST_HTML_PATH")
		if testHTML == "" {
			for _, candidate := range []string{"/usr/local/share/native-webrtc/test.html", "test.html"} {
				if _, err := os.Stat(candidate); err == nil {
					testHTML = candidate
					break
				}
			}
		}
		if testHTML == "" {
			http.NotFound(w, r)
			return
		}
		http.ServeFile(w, r, testHTML)
	})

	mux.HandleFunc("POST /offer", func(w http.ResponseWriter, r *http.Request) {
		var req nativewebrtc.OfferRequest
		if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 1<<20)).Decode(&req); err != nil {
			writeJSON(w, http.StatusBadRequest, map[string]string{"error": "invalid json"})
			return
		}
		if req.SDP == "" || req.Type != "offer" || req.BookingID == "" || req.ConsoleID == "" {
			writeJSON(w, http.StatusBadRequest, map[string]string{"error": "missing sdp/booking_id/console_id"})
			return
		}

		mgr.mu.Lock()
		if existing, ok := mgr.byConsole[req.ConsoleID]; ok && existing.BookingID != req.BookingID {
			mgr.mu.Unlock()
			writeJSON(w, http.StatusConflict, map[string]string{"error": "Console already has an active session"})
			return
		}
		if prev := mgr.byBooking[req.BookingID]; prev != nil {
			delete(mgr.byBooking, req.BookingID)
			if mgr.byConsole[prev.ConsoleID] == prev {
				delete(mgr.byConsole, prev.ConsoleID)
			}
			mgr.mu.Unlock()
			prev.Close()
		} else {
			mgr.mu.Unlock()
		}

		sess, resp, err := nativewebrtc.StartSession(context.Background(), mgr.bridgeBin, req, func(closedSess *nativewebrtc.Session) {
			mgr.closeSession(closedSess)
		})
		if err != nil {
			writeJSON(w, http.StatusBadGateway, map[string]string{"error": err.Error()})
			return
		}

		mgr.mu.Lock()
		if !sess.IsClosed() {
			mgr.byBooking[req.BookingID] = sess
			mgr.byConsole[req.ConsoleID] = sess
		}
		mgr.mu.Unlock()

		writeJSON(w, http.StatusOK, resp)
	})

	mux.HandleFunc("POST /revoke", func(w http.ResponseWriter, r *http.Request) {
		var req revokeRequest
		if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 64<<10)).Decode(&req); err != nil {
			writeJSON(w, http.StatusBadRequest, map[string]string{"error": "invalid json"})
			return
		}
		mgr.mu.Lock()
		var targets []*nativewebrtc.Session
		if req.BookingID != "" {
			if s := mgr.byBooking[req.BookingID]; s != nil {
				targets = append(targets, s)
			}
		}
		if req.ConsoleID != "" {
			if s := mgr.byConsole[req.ConsoleID]; s != nil {
				targets = append(targets, s)
			}
		}
		mgr.mu.Unlock()

		closed := 0
		seen := make(map[*nativewebrtc.Session]struct{})
		for _, s := range targets {
			if _, ok := seen[s]; ok {
				continue
			}
			seen[s] = struct{}{}
			mgr.closeSession(s)
			closed++
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "closed": closed})
	})

	srv := &http.Server{
		Addr:              addr,
		Handler:           mux,
		ReadHeaderTimeout: 10 * time.Second,
	}

	go func() {
		sigCh := make(chan os.Signal, 1)
		signal.Notify(sigCh, syscall.SIGINT, syscall.SIGTERM)
		<-sigCh
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		mgr.closeAll()
		_ = srv.Shutdown(ctx)
	}()

	log.Printf("native-webrtc media engine listening on %s", addr)
	if err := srv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
		log.Fatalf("server failed: %v", err)
	}
}
