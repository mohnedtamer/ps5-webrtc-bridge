(() => {
  const cfg = window.PX_CONFIG || {};
  const apiBase = (cfg.API_BASE_URL || "").replace(/\/$/, "");
  const icePath = cfg.ICE_CONFIG_PATH || "/ice-config";
  const offerPath = cfg.OFFER_PATH || "/offer";
  const streamToken = String(cfg.STREAM_TOKEN || "").trim();
  const bookingId = String(cfg.BOOKING_ID || "").trim();
  const consoleId = String(cfg.CONSOLE_ID || "").trim();

  const MODE_LABELS = { fit: "احتواء", cover: "قص", stretch: "تمديد" };

  const stage = document.getElementById("stage");
  const video = document.getElementById("remoteVideo");
  const startBtn = document.getElementById("startBtn");
  const sessionStatusText = document.getElementById("sessionStatusText");
  const loadingBarWrap = document.getElementById("loadingBarWrap");
  const loadingBarFill = document.getElementById("loadingBarFill");
  const qualitySelect = document.getElementById("qualitySelect");
  const engineSelect = document.getElementById("engineSelect");
  const sessionBtn = document.getElementById("sessionBtn");
  const muteBtn = document.getElementById("muteBtn");
  const autoplayAudioBtn = document.getElementById("autoplayAudioBtn");
  const fullscreenBtn = document.getElementById("fullscreenBtn");
  const fsEnterIcon = fullscreenBtn.querySelector(".icon-fs-enter");
  const fsExitIcon = fullscreenBtn.querySelector(".icon-fs-exit");
  const connBadge = document.getElementById("connBadge");
  const connLabel = document.getElementById("connLabel");
  const hud = document.getElementById("hud");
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
  const showDiagStats = Boolean(cfg.IS_HOST_TEST) || diagParams.get("diag") === "1";

  let pc = null;
  let statusDc = null;
  let gamepadDc = null;
  let connectAbort = null;
  let connectGen = 0;
  let isConnecting = false;
  let playInFlight = null;
  let disconnectGraceTimer = null;
  let hudTimer = null;
  let statsTimer = null;
  let lastJitterDelay = 0;
  let lastJitterEmitted = 0;
  let bookingTimer = null;
  let endTimer = null;
  let videoNativeFs = false;
  let streamReady = false;

  function readSavedQuality() {
    try {
      return localStorage.getItem("pxraid_quality") || "balanced";
    } catch (_) {
      return "balanced";
    }
  }

  function saveQuality(q) {
    try {
      localStorage.setItem("pxraid_quality", q);
    } catch (_) {}
  }

  let selectedQuality = readSavedQuality();
  if (qualitySelect && ["balanced", "high", "saver"].includes(selectedQuality)) {
    qualitySelect.value = selectedQuality;
  }

  function readSavedEngine() {
    try {
      const saved = localStorage.getItem("pxraid_engine");
      return saved === "native" ? "native" : "python";
    } catch (_) {
      return "python";
    }
  }

  function saveEngine(engine) {
    try {
      localStorage.setItem("pxraid_engine", engine);
    } catch (_) {}
  }

  let selectedEngine = readSavedEngine();
  if (engineSelect) {
    engineSelect.value = selectedEngine;
  }

  function parseBookingTime(raw) {
    if (raw == null || raw === "") return null;
    const str = String(raw).trim();
    if (/^\d+(\.\d+)?$/.test(str)) {
      const n = Number(str);
      if (!Number.isFinite(n)) return null;
      return n < 1e12 ? n * 1000 : n;
    }
    const ms = Date.parse(str);
    return Number.isFinite(ms) ? ms : null;
  }

  function getBookingWindow() {
    const params = new URLSearchParams(window.location.search);
    const startRaw = params.get("start") || params.get("session_start") || cfg.SESSION_START;
    const endRaw = params.get("end") || params.get("session_end") || cfg.SESSION_END || cfg.TOKEN_EXP;
    return {
      start: parseBookingTime(startRaw),
      end: parseBookingTime(endRaw),
    };
  }

  function formatClock(ms) {
    return new Intl.DateTimeFormat("ar", {
      hour: "2-digit",
      minute: "2-digit",
      numberingSystem: "latn",
    }).format(ms);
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
        const pct = Math.max(8, Math.min(100, progressPct));
        loadingBarFill.style.transform = `scaleX(${pct / 100})`;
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
        syncFullscreenUi();
        return;
      } catch (_) {
        // Fall through to viewport fallback
      }
    }

    setFallbackFullscreen(true);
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

  function closeDisplayMenu(restoreFocus = false) {
    if (displayMenu.hidden) return;
    displayMenu.hidden = true;
    displayMenuBtn.setAttribute("aria-expanded", "false");
    if (restoreFocus) displayMenuBtn.focus();
  }

  function hideHud() {
    clearTimeout(hudTimer);
    closeDisplayMenu(false);
    stage.classList.add("hud-hidden");
    if (hud) {
      const hadFocus = hud.contains(document.activeElement);
      hud.inert = true;
      if (hudRevealBtn) {
        hudRevealBtn.hidden = false;
        if (hadFocus) hudRevealBtn.focus();
      }
    } else if (hudRevealBtn) {
      hudRevealBtn.hidden = false;
    }
  }

  function revealHud() {
    stage.classList.remove("hud-hidden");
    if (hud) hud.inert = false;
    if (hudRevealBtn) hudRevealBtn.hidden = true;
    clearTimeout(hudTimer);
    const pointerOrFocusInside = Boolean(
      hud && (hud.matches(":hover") || hud.contains(document.activeElement))
    );
    const shouldAutoHide =
      (stage.classList.contains("has-stream") || isFullscreen()) &&
      displayMenu.hidden &&
      !pointerOrFocusInside;
    if (!shouldAutoHide) return;
    hudTimer = setTimeout(() => {
      hideHud();
    }, 3000);
  }

  function applyDisplayMode(mode) {
    stage.dataset.fit = mode;
    setBtnLabel(displayMenuBtn, `العرض: ${MODE_LABELS[mode] || mode}`);
    modeOpts.forEach((btn) => {
      const isSelected = btn.dataset.mode === mode;
      btn.classList.toggle("active", isSelected);
      btn.setAttribute("aria-checked", String(isSelected));
    });
    zoomWrap.hidden = mode !== "cover";
    video.style.transform = mode === "cover" ? `scale(${zoomRange.value})` : "";
  }

  function authHeaders(extra = {}) {
    return {
      ...extra,
      Authorization: `Bearer ${streamToken}`,
    };
  }

  async function readJsonSafe(res, label) {
    const text = await res.text();
    try {
      return JSON.parse(text);
    } catch (_) {
      throw new Error(`استجابة \u2068${label}\u2069 غير صالحة`);
    }
  }

  async function fetchIceServers(signal) {
    const res = await fetch(`${apiBase}${icePath}`, {
      method: "GET",
      headers: authHeaders(),
      signal,
    });
    if (!res.ok) throw new Error(`فشل جلب إعدادات \u2068ICE\u2069 \u2068(${res.status})\u2069`);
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
    connectGen += 1;
    if (connectAbort) {
      connectAbort.abort();
      connectAbort = null;
    }
    isConnecting = false;
    clearTimeout(disconnectGraceTimer);
    disconnectGraceTimer = null;
    clearTimeout(hudTimer);
    stopStatsLoop();
    streamReady = false;
    playInFlight = null;
    stage.classList.remove("hud-hidden", "has-stream");
    if (hud) hud.inert = false;
    if (hudRevealBtn) hudRevealBtn.hidden = true;
    autoplayAudioBtn.hidden = true;
    if (window.PX_GAMEPAD) window.PX_GAMEPAD.setDataChannel(null);

    if (statusDc) {
      statusDc.onmessage = null;
      try { statusDc.close(); } catch (_) {}
      statusDc = null;
    }
    if (gamepadDc) {
      try { gamepadDc.close(); } catch (_) {}
      gamepadDc = null;
    }
    if (pc) {
      const oldPc = pc;
      pc = null;
      oldPc.onconnectionstatechange = null;
      oldPc.ontrack = null;
      try { oldPc.close(); } catch (_) {}
    }

    video.srcObject = null;
    setState("disconnected", "غير متصل");
    if (manual) {
      setIdleStatus("تم إنهاء الجلسة", true, null);
    }
  }

  async function safeStartVideoPlayback() {
    if (playInFlight) return;
    playInFlight = video.play().catch((err) => {
      if (err && err.name === "NotAllowedError") {
        video.muted = true;
        syncMuteBtn();
        autoplayAudioBtn.hidden = false;
        return video.play().catch(() => {});
      }
      return undefined;
    }).finally(() => {
      playInFlight = null;
    });
    await playInFlight;
  }

  async function connect() {
    if (isConnecting) return;

    const { start, end } = getBookingWindow();
    const now = Date.now();
    if (start !== null && now < start) {
      evaluateBooking();
      return;
    }
    if (end !== null && now >= end) {
      evaluateBooking();
      return;
    }

    if (!streamToken || !bookingId || !consoleId) {
      const missingMsg = "بيانات جلسة البث غير مكتملة (التوكن أو معرف الجهاز غير موجود)";
      showError(missingMsg);
      setState("error", "خطأ");
      setIdleStatus(missingMsg, false, null);
      return;
    }

    disconnect(false);
    const myGen = connectGen;
    connectAbort = new AbortController();
    isConnecting = true;

    showError("");
    streamReady = false;
    setState("connecting", "جاري الاتصال");
    setIdleStatus("جاري البحث عن جهاز PlayStation", false, 15);

    try {
      const iceServers = await fetchIceServers(connectAbort.signal);
      if (myGen !== connectGen) return;

      const peer = new RTCPeerConnection({ iceServers });
      pc = peer;

      const videoTransceiver = peer.addTransceiver("video", { direction: "recvonly" });
      const audioTransceiver = peer.addTransceiver("audio", { direction: "recvonly" });
      applyLowLatencyReceiverHint(videoTransceiver && videoTransceiver.receiver);
      applyLowLatencyReceiverHint(audioTransceiver && audioTransceiver.receiver);

      const sDc = peer.createDataChannel("status", { ordered: true });
      statusDc = sDc;
      sDc.onmessage = (evt) => {
        if (myGen !== connectGen || typeof evt.data !== "string") return;
        let msg = null;
        try {
          msg = JSON.parse(evt.data);
        } catch (_) {
          return;
        }
        if (!msg || typeof msg !== "object") return;
        if (msg.type === "STATUS") {
          if (!streamReady) {
            setIdleStatus(msg.message || "جاري الاتصال", false, typeof msg.progress === "number" ? msg.progress : 45);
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
          disconnect(false);
          setState("error", "خطأ");
          setIdleStatus(reason, msg.stage !== "expired", null);
        }
      };

      const gDc = peer.createDataChannel("gamepad", { ordered: false, maxRetransmits: 0 });
      gamepadDc = gDc;
      if (window.PX_GAMEPAD) window.PX_GAMEPAD.setDataChannel(gDc);

      peer.ontrack = (event) => {
        if (myGen !== connectGen || pc !== peer) return;
        applyLowLatencyReceiverHint(event.receiver);
        applyLowLatencyReceiverHints(peer);

        let stream = video.srcObject;
        if (!(stream instanceof MediaStream)) {
          stream = new MediaStream();
          video.srcObject = stream;
        }
        if (!stream.getTracks().some((t) => t.id === event.track.id)) {
          stream.addTrack(event.track);
        }
        safeStartVideoPlayback();
      };

      peer.onconnectionstatechange = () => {
        if (myGen !== connectGen || pc !== peer) return;
        const s = peer.connectionState;
        if (s === "connected") {
          clearTimeout(disconnectGraceTimer);
          disconnectGraceTimer = null;
          applyLowLatencyReceiverHints(peer);
          if (streamReady) {
            setState("connected", "متصل");
            revealHud();
          }
        } else if (s === "disconnected") {
          if (!disconnectGraceTimer) {
            disconnectGraceTimer = setTimeout(() => {
              disconnectGraceTimer = null;
              if (myGen === connectGen && pc === peer && peer.connectionState === "disconnected") {
                disconnect(false);
                setIdleStatus("انقطع الاتصال", true, null);
              }
            }, 5000);
          }
        } else if (s === "failed" || s === "closed") {
          clearTimeout(disconnectGraceTimer);
          disconnectGraceTimer = null;
          if (s === "failed") showError("فشل اتصال WebRTC");
          disconnect(false);
          setIdleStatus("انقطع الاتصال", true, null);
        }
      };

      const offer = await peer.createOffer();
      if (myGen !== connectGen) return;
      await peer.setLocalDescription(offer);
      if (myGen !== connectGen) return;
      await waitForIceGathering(peer);
      if (myGen !== connectGen) return;

      const activeOfferPath = selectedEngine === "native" ? "/native/offer" : offerPath;
      const res = await fetch(`${apiBase}${activeOfferPath}`, {
        method: "POST",
        headers: authHeaders({ "Content-Type": "application/json" }),
        signal: connectAbort.signal,
        body: JSON.stringify({
          sdp: peer.localDescription.sdp,
          type: peer.localDescription.type,
          quality: selectedQuality,
          booking_id: bookingId,
          console_id: consoleId,
        }),
      });
      if (myGen !== connectGen) return;
      if (!res.ok) {
        let detail = "";
        try {
          const errJson = await res.json();
          if (errJson && errJson.error) detail = `: ${errJson.error}`;
        } catch (_) {}
        throw new Error(`فشل إرسال \u2068Offer\u2069 \u2068(${res.status})\u2069${detail}`);
      }

      const answer = await readJsonSafe(res, "Offer");
      if (myGen !== connectGen) return;
      if (!answer || typeof answer.sdp !== "string" || typeof answer.type !== "string") {
        throw new Error("بيانات SDP غير مكتملة من السيرفر");
      }
      await peer.setRemoteDescription(new RTCSessionDescription(answer));
      if (myGen !== connectGen) return;
      applyLowLatencyReceiverHints(peer);
    } catch (err) {
      if (myGen !== connectGen || (err && err.name === "AbortError")) return;
      showError(err && err.message ? err.message : "تعذر الاتصال");
      disconnect(false);
      setState("error", "خطأ");
      setIdleStatus("تعذر الاتصال بالبث", true, null);
    } finally {
      if (myGen === connectGen) {
        isConnecting = false;
      }
    }
  }

  function evaluateBooking() {
    clearTimeout(bookingTimer);
    clearTimeout(endTimer);

    const { start, end } = getBookingWindow();
    const now = Date.now();

    if (end !== null && now >= end) {
      disconnect(false);
      sessionBtn.disabled = true;
      setBtnLabel(sessionBtn, "انتهت الجلسة");
      setIdleStatus("انتهى وقت الجلسة", false, null);
      return;
    }

    sessionBtn.disabled = false;

    if (start !== null && now < start) {
      setState("disconnected", "في الانتظار");
      sessionBtn.disabled = true;
      setBtnLabel(sessionBtn, "في الانتظار");
      setIdleStatus(`تبدأ الجلسة الساعة \u2068${formatClock(start)}\u2069`, false, null);
      bookingTimer = setTimeout(evaluateBooking, Math.min(start - now, 2147483647));
      return;
    }

    if (end !== null && now < end) {
      endTimer = setTimeout(evaluateBooking, Math.min(end - now, 2147483647));
    }

    if (!pc && !isConnecting) connect();
  }

  // Events
  startBtn.addEventListener("click", connect);
  sessionBtn.addEventListener("click", () => (pc || isConnecting ? disconnect(true) : connect()));
  if (qualitySelect) {
    qualitySelect.addEventListener("change", () => {
      selectedQuality = qualitySelect.value || "balanced";
      saveQuality(selectedQuality);
      if (pc || isConnecting) {
        disconnect(false);
        connect();
      }
    });
  }
  if (engineSelect) {
    engineSelect.addEventListener("change", () => {
      selectedEngine = engineSelect.value === "native" ? "native" : "python";
      saveEngine(selectedEngine);
      if (pc || isConnecting) {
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
      closeDisplayMenu(true);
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

  if (hud) {
    hud.addEventListener("pointerenter", () => clearTimeout(hudTimer));
    hud.addEventListener("pointerleave", () => revealHud());
    hud.addEventListener("focusin", () => clearTimeout(hudTimer));
    hud.addEventListener("focusout", () => revealHud());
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
    setFallbackFullscreen(false);
    syncFullscreenUi();
  });

  video.addEventListener("webkitendfullscreen", () => {
    videoNativeFs = false;
    setFallbackFullscreen(false);
    syncFullscreenUi();
    revealHud();
  });

  window.addEventListener("orientationchange", () => {
    syncFullscreenUi();
    revealHud();
  });

  window.addEventListener("resize", syncFullscreenUi);

  stage.addEventListener("pointerdown", (e) => {
    if (!displayMenu.contains(e.target) && !displayMenuBtn.contains(e.target)) {
      closeDisplayMenu(false);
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
    if (e.key === "Escape") {
      if (!displayMenu.hidden) {
        closeDisplayMenu(true);
      } else if (stage.classList.contains("fullscreen-fallback")) {
        exitFullscreen();
      }
    }
    revealHud();
  });

  syncMuteBtn();
  syncFullscreenUi();
  applyDisplayMode("fit");
  evaluateBooking();
})();
