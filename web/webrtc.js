(() => {
  const cfg = window.PX_CONFIG || {};
  const apiBase = (cfg.API_BASE_URL || "").replace(/\/$/, "");
  const icePath = cfg.ICE_CONFIG_PATH || "/ice-config";
  const offerPath = cfg.OFFER_PATH || "/offer";

  const MODE_LABELS = { fit: "احتواء", cover: "قص", stretch: "تمديد" };

  const stage = document.getElementById("stage");
  const video = document.getElementById("remoteVideo");
  const startBtn = document.getElementById("startBtn");
  const sessionStatusText = document.getElementById("sessionStatusText");
  const loadingBarWrap = document.getElementById("loadingBarWrap");
  const loadingBarFill = document.getElementById("loadingBarFill");
  const qualitySelect = document.getElementById("qualitySelect");
  const sessionBtn = document.getElementById("sessionBtn");
  const muteBtn = document.getElementById("muteBtn");
  const autoplayAudioBtn = document.getElementById("autoplayAudioBtn");
  const fullscreenBtn = document.getElementById("fullscreenBtn");
  const fsEnterIcon = fullscreenBtn.querySelector(".icon-fs-enter");
  const fsExitIcon = fullscreenBtn.querySelector(".icon-fs-exit");
  const connBadge = document.getElementById("connBadge");
  const connLabel = document.getElementById("connLabel");
  const displayMenuBtn = document.getElementById("displayMenuBtn");
  const displayMenu = document.getElementById("displayMenu");
  const modeOpts = document.querySelectorAll(".mode-opt");
  const zoomWrap = document.getElementById("zoomWrap");
  const zoomRange = document.getElementById("zoomRange");
  const zoomVal = document.getElementById("zoomVal");
  const hudToggleBtn = document.getElementById("hudToggleBtn");
  const hudRevealBtn = document.getElementById("hudRevealBtn");
  const touchPadLayer = document.getElementById("touchPadLayer");
  const statsBadge = document.getElementById("statsBadge");
  const errorToast = document.getElementById("errorToast");

  const diagParams = new URLSearchParams(window.location.search);
  const showDiagStats = diagParams.get("host_test") === "1" || diagParams.get("diag") === "1";

  let pc = null;
  let hudTimer = null;
  let statsTimer = null;
  let lastJitterDelay = 0;
  let lastJitterEmitted = 0;
  let bookingTimer = null;
  let endTimer = null;
  let videoNativeFs = false;
  let streamReady = false;
  let selectedQuality = localStorage.getItem("pxraid_quality") || "balanced";
  if (qualitySelect && ["balanced", "high", "saver"].includes(selectedQuality)) {
    qualitySelect.value = selectedQuality;
  }

  function parseBookingTime(raw) {
    if (raw == null || raw === "") return null;
    const str = String(raw).trim();
    if (/^\d+$/.test(str)) {
      const n = Number(str);
      return str.length <= 10 ? n * 1000 : n;
    }
    const ms = Date.parse(str);
    return Number.isFinite(ms) ? ms : null;
  }

  function getBookingWindow() {
    const params = new URLSearchParams(window.location.search);
    const startRaw = params.get("start") || params.get("session_start") || cfg.SESSION_START;
    const endRaw = params.get("end") || params.get("session_end") || cfg.SESSION_END;
    return {
      start: parseBookingTime(startRaw),
      end: parseBookingTime(endRaw),
    };
  }

  function formatClock(ms) {
    return new Intl.DateTimeFormat("ar", { hour: "2-digit", minute: "2-digit" }).format(ms);
  }

  function setIdleStatus(text, showRetryBtn, progressPct = null) {
    sessionStatusText.textContent = text || "";
    sessionStatusText.hidden = !text;
    startBtn.hidden = !showRetryBtn;
    if (loadingBarWrap && loadingBarFill) {
      if (progressPct == null || showRetryBtn) {
        loadingBarWrap.hidden = true;
      } else {
        loadingBarWrap.hidden = false;
        loadingBarFill.style.width = `${Math.max(8, Math.min(100, progressPct))}%`;
      }
    }
  }

  function isFullscreen() {
    return Boolean(
      document.fullscreenElement ||
      document.webkitFullscreenElement ||
      video.webkitPresentingFullscreen ||
      videoNativeFs ||
      stage.classList.contains("fullscreen-fallback")
    );
  }

  function setFallbackFullscreen(active) {
    stage.classList.toggle("fullscreen-fallback", active);
    document.documentElement.classList.toggle("is-fullscreen-fallback", active);
  }

  function syncFullscreenUi() {
    const active = isFullscreen();
    const label = active ? "تصغير الشاشة" : "ملء الشاشة";
    setBtnLabel(fullscreenBtn, label);
    fullscreenBtn.classList.toggle("active", active);
    fullscreenBtn.setAttribute("aria-pressed", String(active));
    fullscreenBtn.setAttribute("aria-label", label);
    if (fsEnterIcon) fsEnterIcon.hidden = active;
    if (fsExitIcon) fsExitIcon.hidden = !active;
  }

  async function exitFullscreen() {
    setFallbackFullscreen(false);
    const fsEl = document.fullscreenElement || document.webkitFullscreenElement;
    if (fsEl) {
      if (document.exitFullscreen) await document.exitFullscreen().catch(() => {});
      else if (document.webkitExitFullscreen) document.webkitExitFullscreen();
    } else if ((video.webkitPresentingFullscreen || videoNativeFs) && typeof video.webkitExitFullscreen === "function") {
      video.webkitExitFullscreen();
    }
    videoNativeFs = Boolean(video.webkitPresentingFullscreen);
    syncFullscreenUi();
  }

  async function enterFullscreen() {
    const targets = [stage, video];
    for (const el of targets) {
      try {
        if (el.requestFullscreen) {
          await el.requestFullscreen();
          if (document.fullscreenElement || document.webkitFullscreenElement) {
            syncFullscreenUi();
            return;
          }
        } else if (el.webkitRequestFullscreen) {
          el.webkitRequestFullscreen();
          await new Promise((r) => setTimeout(r, 80));
          if (document.fullscreenElement || document.webkitFullscreenElement) {
            syncFullscreenUi();
            return;
          }
        }
      } catch (_) {
        // Try next fullscreen strategy
      }
    }

    if (typeof video.webkitEnterFullscreen === "function" && video.webkitSupportsFullscreen && video.readyState >= 1) {
      try {
        video.webkitEnterFullscreen();
        await new Promise((r) => setTimeout(r, 120));
        if (video.webkitPresentingFullscreen || videoNativeFs) {
          syncFullscreenUi();
          return;
        }
      } catch (_) {
        // Fall through to viewport fallback
      }
    }

    // iOS Safari fallback when native Fullscreen API is unavailable
    setFallbackFullscreen(true);
    window.scrollTo(0, 1);
    syncFullscreenUi();
  }

  function showError(msg) {
    errorToast.textContent = msg || "";
    errorToast.hidden = !msg;
  }

  function setBtnLabel(btn, text) {
    const labelEl = btn.querySelector(".btn-label");
    if (labelEl) labelEl.textContent = text;
    else btn.textContent = text;
  }

  function setState(state, label) {
    connBadge.dataset.state = state;
    connLabel.textContent = label;
    const active = state === "connecting" || state === "connected";
    setBtnLabel(sessionBtn, active ? "إنهاء الجلسة" : "إعادة الاتصال");
    sessionBtn.classList.toggle("connected", active);
  }

  function syncMuteBtn() {
    setBtnLabel(muteBtn, video.muted ? "تشغيل الصوت" : "كتم الصوت");
    muteBtn.classList.toggle("active", video.muted);
    if (!video.muted) autoplayAudioBtn.hidden = true;
  }

  function hideHud() {
    clearTimeout(hudTimer);
    displayMenu.hidden = true;
    displayMenuBtn.setAttribute("aria-expanded", "false");
    stage.classList.add("hud-hidden");
    if (hudRevealBtn) hudRevealBtn.hidden = false;
  }

  function revealHud() {
    stage.classList.remove("hud-hidden");
    if (hudRevealBtn) hudRevealBtn.hidden = true;
    clearTimeout(hudTimer);
    const shouldAutoHide =
      (stage.classList.contains("has-stream") || isFullscreen()) && displayMenu.hidden;
    if (!shouldAutoHide) return;
    hudTimer = setTimeout(() => {
      hideHud();
    }, 3000);
  }

  function applyDisplayMode(mode) {
    stage.dataset.fit = mode;
    setBtnLabel(displayMenuBtn, `العرض: ${MODE_LABELS[mode] || mode}`);
    modeOpts.forEach((btn) => btn.classList.toggle("active", btn.dataset.mode === mode));
    zoomWrap.hidden = mode !== "cover";
    video.style.transform = mode === "cover" ? `scale(${zoomRange.value})` : "";
  }

  async function readJsonSafe(res, label) {
    const text = await res.text();
    try {
      return JSON.parse(text);
    } catch (_) {
      throw new Error(`استجابة ${label} غير صالحة (ليست JSON)`);
    }
  }

  async function fetchIceServers() {
    const res = await fetch(`${apiBase}${icePath}`, { method: "GET" });
    if (!res.ok) throw new Error(`فشل جلب إعدادات ICE (${res.status})`);
    const data = await readJsonSafe(res, "ICE");
    return Array.isArray(data) ? data : data.iceServers || [];
  }

  function waitForIceGathering(peer, timeoutMs = 2000) {
    if (peer.iceGatheringState === "complete") return Promise.resolve();
    return new Promise((resolve) => {
      const timer = setTimeout(() => {
        peer.removeEventListener("icegatheringstatechange", onChange);
        resolve();
      }, timeoutMs);
      function onChange() {
        if (peer.iceGatheringState === "complete") {
          clearTimeout(timer);
          peer.removeEventListener("icegatheringstatechange", onChange);
          resolve();
        }
      }
      peer.addEventListener("icegatheringstatechange", onChange);
    });
  }

  function stopStatsLoop() {
    if (statsTimer !== null) {
      clearInterval(statsTimer);
      statsTimer = null;
    }
    lastJitterDelay = 0;
    lastJitterEmitted = 0;
    if (statsBadge) statsBadge.hidden = true;
  }

  function applyLowLatencyReceiverHint(receiver) {
    if (!receiver) return;
    try {
      if ("playoutDelayHint" in receiver) {
        receiver.playoutDelayHint = 0;
      }
    } catch (_) {}
    try {
      if ("jitterBufferTarget" in receiver) {
        receiver.jitterBufferTarget = 0;
      }
    } catch (_) {}
  }

  function applyLowLatencyReceiverHints(peerConn) {
    if (!peerConn || typeof peerConn.getReceivers !== "function") return;
    peerConn.getReceivers().forEach(applyLowLatencyReceiverHint);
  }

  function startStatsLoop() {
    if (!showDiagStats || !statsBadge || !pc) return;
    stopStatsLoop();
    statsBadge.hidden = false;
    statsTimer = setInterval(async () => {
      if (!pc || pc.connectionState !== "connected") return;
      applyLowLatencyReceiverHints(pc);
      try {
        const stats = await pc.getStats();
        let rttMs = null;
        let jbMs = null;
        let decoded = null;
        let dropped = null;
        stats.forEach((report) => {
          if (report.type === "candidate-pair" && (report.nominated || report.state === "succeeded")) {
            if (typeof report.currentRoundTripTime === "number") {
              rttMs = Math.round(report.currentRoundTripTime * 1000);
            }
          } else if (report.type === "inbound-rtp" && report.kind === "video") {
            const delay = typeof report.jitterBufferDelay === "number" ? report.jitterBufferDelay : 0;
            const emitted = typeof report.jitterBufferEmittedCount === "number" ? report.jitterBufferEmittedCount : 0;
            const dDelay = delay - lastJitterDelay;
            const dEmitted = emitted - lastJitterEmitted;
            if (dEmitted > 0 && dDelay >= 0) {
              jbMs = Math.round((dDelay / dEmitted) * 1000);
            } else if (emitted > 0) {
              jbMs = Math.round((delay / emitted) * 1000);
            }
            lastJitterDelay = delay;
            lastJitterEmitted = emitted;
            if (typeof report.framesDecoded === "number") decoded = report.framesDecoded;
            if (typeof report.framesDropped === "number") dropped = report.framesDropped;
          }
        });
        const rttStr = rttMs !== null ? `${rttMs}ms` : "--";
        const jbStr = jbMs !== null ? `${jbMs}ms` : "--";
        const framesStr = decoded !== null ? ` · ${decoded}/${dropped ?? 0}` : "";
        statsBadge.textContent = `RTT ${rttStr} · JB ${jbStr}${framesStr}`;
      } catch (_) {}
    }, 1500);
  }

  function disconnect(manual = false) {
    clearTimeout(hudTimer);
    stopStatsLoop();
    streamReady = false;
    stage.classList.remove("hud-hidden", "has-stream");
    if (hudRevealBtn) hudRevealBtn.hidden = true;
    autoplayAudioBtn.hidden = true;
    if (window.PX_GAMEPAD) window.PX_GAMEPAD.setDataChannel(null);
    if (pc) {
      pc.close();
      pc = null;
    }
    video.srcObject = null;
    setState("disconnected", "غير متصل");
    if (manual) {
      setIdleStatus("تم إنهاء الجلسة", true, null);
    }
  }

  async function connect() {
    const { start, end } = getBookingWindow();
    const now = Date.now();
    if (start && now < start) {
      evaluateBooking();
      return;
    }
    if (end && now >= end) {
      evaluateBooking();
      return;
    }

    showError("");
    streamReady = false;
    setState("connecting", "جاري الاتصال");
    setIdleStatus("جاري البحث عن جهاز PlayStation...", false, 15);

    try {
      const iceServers = await fetchIceServers();
      pc = new RTCPeerConnection({ iceServers });

      const videoTransceiver = pc.addTransceiver("video", { direction: "recvonly" });
      const audioTransceiver = pc.addTransceiver("audio", { direction: "recvonly" });
      applyLowLatencyReceiverHint(videoTransceiver && videoTransceiver.receiver);
      applyLowLatencyReceiverHint(audioTransceiver && audioTransceiver.receiver);

      const statusDc = pc.createDataChannel("status", { ordered: true });
      statusDc.onmessage = (evt) => {
        if (typeof evt.data !== "string") return;
        let msg = null;
        try {
          msg = JSON.parse(evt.data);
        } catch (_) {
          return;
        }
        if (!msg || typeof msg !== "object") return;
        if (msg.type === "STATUS") {
          if (!streamReady) {
            setIdleStatus(msg.message || "جاري الاتصال...", false, typeof msg.progress === "number" ? msg.progress : 45);
          }
        } else if (msg.type === "STREAM_READY") {
          streamReady = true;
          stage.classList.add("has-stream");
          setState("connected", "متصل");
          setIdleStatus("", false, null);
          startStatsLoop();
          revealHud();
        } else if (msg.type === "STREAM_FAILED") {
          const reason = msg.message || "تعذر الاتصال بجهاز PlayStation";
          showError(reason);
          disconnect();
          setState("error", "خطأ");
          setIdleStatus(reason, true, null);
        }
      };

      const dc = pc.createDataChannel("gamepad", { ordered: false, maxRetransmits: 0 });
      if (window.PX_GAMEPAD) window.PX_GAMEPAD.setDataChannel(dc);

      pc.ontrack = async (event) => {
        applyLowLatencyReceiverHint(event.receiver);
        applyLowLatencyReceiverHints(pc);
        if (!video.srcObject) {
          video.srcObject = event.streams[0] || new MediaStream([event.track]);
        } else if (!event.streams[0]) {
          video.srcObject.addTrack(event.track);
        }

        try {
          await video.play();
        } catch (_) {
          // Safari/Chrome blocks unmuted autoplay without gesture; mute to start video and surface audio prompt
          video.muted = true;
          syncMuteBtn();
          autoplayAudioBtn.hidden = false;
          video.play().catch(() => {});
        }
      };

      pc.onconnectionstatechange = () => {
        if (!pc) return;
        const s = pc.connectionState;
        if (s === "connected") {
          applyLowLatencyReceiverHints(pc);
          if (streamReady) {
            setState("connected", "متصل");
            revealHud();
          }
        } else if (s === "failed" || s === "disconnected" || s === "closed") {
          if (s === "failed") showError("فشل اتصال WebRTC");
          disconnect();
          setIdleStatus("انقطع الاتصال", true, null);
        }
      };

      const offer = await pc.createOffer();
      await pc.setLocalDescription(offer);
      await waitForIceGathering(pc);

      const res = await fetch(`${apiBase}${offerPath}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          sdp: pc.localDescription.sdp,
          type: pc.localDescription.type,
          quality: selectedQuality,
        }),
      });
      if (!res.ok) throw new Error(`فشل إرسال Offer (${res.status})`);

      const answer = await readJsonSafe(res, "Offer");
      if (!answer || typeof answer.sdp !== "string" || typeof answer.type !== "string") {
        throw new Error("بيانات SDP غير مكتملة من السيرفر");
      }
      await pc.setRemoteDescription(new RTCSessionDescription(answer));
      applyLowLatencyReceiverHints(pc);
    } catch (err) {
      showError(err && err.message ? err.message : "تعذر الاتصال");
      disconnect();
      setState("error", "خطأ");
      setIdleStatus("تعذر الاتصال بالبث", true, null);
    }
  }

  function evaluateBooking() {
    clearTimeout(bookingTimer);
    clearTimeout(endTimer);

    const { start, end } = getBookingWindow();
    const now = Date.now();

    if (end && now >= end) {
      disconnect();
      sessionBtn.disabled = true;
      setIdleStatus("انتهى وقت الجلسة", false);
      return;
    }

    sessionBtn.disabled = false;

    if (start && now < start) {
      setState("disconnected", "في الانتظار");
      setIdleStatus(`تبدأ الجلسة الساعة ${formatClock(start)}`, false);
      bookingTimer = setTimeout(evaluateBooking, Math.min(start - now, 2147483647));
      return;
    }

    if (end && now < end) {
      endTimer = setTimeout(evaluateBooking, Math.min(end - now, 2147483647));
    }

    if (!pc) connect();
  }

  // Events
  startBtn.addEventListener("click", connect);
  sessionBtn.addEventListener("click", () => (pc ? disconnect(true) : connect()));
  if (qualitySelect) {
    qualitySelect.addEventListener("change", () => {
      selectedQuality = qualitySelect.value || "balanced";
      localStorage.setItem("pxraid_quality", selectedQuality);
      if (pc) {
        disconnect(false);
        connect();
      }
    });
  }

  function unmuteFromGesture() {
    video.muted = false;
    syncMuteBtn();
    video.play().catch(() => {});
    revealHud();
  }

  autoplayAudioBtn.addEventListener("click", unmuteFromGesture);

  muteBtn.addEventListener("click", () => {
    if (video.muted) {
      unmuteFromGesture();
      return;
    }
    video.muted = true;
    syncMuteBtn();
    revealHud();
  });

  displayMenuBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    const open = displayMenu.hidden;
    displayMenu.hidden = !open;
    displayMenuBtn.setAttribute("aria-expanded", String(open));
    revealHud();
  });

  modeOpts.forEach((btn) => {
    btn.addEventListener("click", () => {
      applyDisplayMode(btn.dataset.mode);
      displayMenu.hidden = true;
      displayMenuBtn.setAttribute("aria-expanded", "false");
      revealHud();
    });
  });

  if (hudToggleBtn) {
    hudToggleBtn.addEventListener("click", () => {
      hideHud();
    });
  }

  if (hudRevealBtn) {
    hudRevealBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      revealHud();
    });
  }

  zoomRange.addEventListener("input", () => {
    zoomVal.textContent = `${Number(zoomRange.value).toFixed(2)}x`;
    if (stage.dataset.fit === "cover") {
      video.style.transform = `scale(${zoomRange.value})`;
    }
    revealHud();
  });

  fullscreenBtn.addEventListener("click", async () => {
    if (isFullscreen()) {
      await exitFullscreen();
    } else {
      await enterFullscreen();
    }
    revealHud();
  });

  document.addEventListener("fullscreenchange", () => {
    if (!document.fullscreenElement) setFallbackFullscreen(false);
    syncFullscreenUi();
    revealHud();
  });

  document.addEventListener("webkitfullscreenchange", () => {
    if (!document.webkitFullscreenElement) setFallbackFullscreen(false);
    syncFullscreenUi();
    revealHud();
  });

  video.addEventListener("webkitbeginfullscreen", () => {
    videoNativeFs = true;
    syncFullscreenUi();
  });

  video.addEventListener("webkitendfullscreen", () => {
    videoNativeFs = false;
    syncFullscreenUi();
    revealHud();
  });

  window.addEventListener("orientationchange", () => {
    syncFullscreenUi();
    revealHud();
  });

  window.addEventListener("resize", syncFullscreenUi);

  stage.addEventListener("pointerdown", (e) => {
    if (!displayMenu.contains(e.target) && e.target !== displayMenuBtn) {
      displayMenu.hidden = true;
      displayMenuBtn.setAttribute("aria-expanded", "false");
    }
    if (touchPadLayer && touchPadLayer.contains(e.target)) return;
    revealHud();
  });
  stage.addEventListener("pointermove", (e) => {
    if (e.pointerType !== "mouse") return;
    if (stage.classList.contains("hud-hidden")) return;
    revealHud();
  });
  window.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && stage.classList.contains("fullscreen-fallback")) {
      exitFullscreen();
    }
    revealHud();
  });

  syncMuteBtn();
  syncFullscreenUi();
  applyDisplayMode("fit");
  evaluateBooking();
})();
