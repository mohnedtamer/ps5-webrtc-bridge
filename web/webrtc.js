(() => {
  const cfg = window.PX_CONFIG || {};
  const apiBase = (cfg.API_BASE_URL || "").replace(/\/$/, "");
  const icePath = cfg.ICE_CONFIG_PATH || "/ice-config";
  const offerPath = cfg.OFFER_PATH || "/offer";

  const MODE_LABELS = { fit: "احتواء", cover: "قص", stretch: "تمديد" };

  const stage = document.getElementById("stage");
  const video = document.getElementById("remoteVideo");
  const startBtn = document.getElementById("startBtn");
  const sessionBtn = document.getElementById("sessionBtn");
  const muteBtn = document.getElementById("muteBtn");
  const fullscreenBtn = document.getElementById("fullscreenBtn");
  const connBadge = document.getElementById("connBadge");
  const connLabel = document.getElementById("connLabel");
  const displayMenuBtn = document.getElementById("displayMenuBtn");
  const displayMenu = document.getElementById("displayMenu");
  const modeOpts = document.querySelectorAll(".mode-opt");
  const zoomWrap = document.getElementById("zoomWrap");
  const zoomRange = document.getElementById("zoomRange");
  const zoomVal = document.getElementById("zoomVal");
  const errorToast = document.getElementById("errorToast");

  let pc = null;
  let hudTimer = null;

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
    setBtnLabel(sessionBtn, active ? "إنهاء الجلسة" : "بدء الجلسة");
    sessionBtn.classList.toggle("connected", active);
  }

  function syncMuteBtn() {
    setBtnLabel(muteBtn, video.muted ? "تشغيل الصوت" : "كتم الصوت");
    muteBtn.classList.toggle("active", video.muted);
  }

  function revealHud() {
    stage.classList.remove("hud-hidden");
    clearTimeout(hudTimer);
    if (!stage.classList.contains("has-stream") || !displayMenu.hidden) return;
    hudTimer = setTimeout(() => {
      stage.classList.add("hud-hidden");
    }, 3000);
  }

  function applyDisplayMode(mode) {
    stage.dataset.fit = mode;
    setBtnLabel(displayMenuBtn, `العرض: ${MODE_LABELS[mode] || mode}`);
    modeOpts.forEach((btn) => btn.classList.toggle("active", btn.dataset.mode === mode));
    zoomWrap.hidden = mode !== "cover";
    video.style.transform = mode === "cover" ? `scale(${zoomRange.value})` : "";
  }

  async function fetchIceServers() {
    const res = await fetch(`${apiBase}${icePath}`, { method: "GET" });
    if (!res.ok) throw new Error(`فشل جلب إعدادات ICE (${res.status})`);
    const data = await res.json();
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

  function disconnect() {
    clearTimeout(hudTimer);
    stage.classList.remove("hud-hidden", "has-stream");
    if (window.PX_GAMEPAD) window.PX_GAMEPAD.setDataChannel(null);
    if (pc) {
      pc.close();
      pc = null;
    }
    video.srcObject = null;
    setState("disconnected", "غير متصل");
  }

  async function connect() {
    showError("");
    setState("connecting", "جاري الاتصال");

    try {
      const iceServers = await fetchIceServers();
      pc = new RTCPeerConnection({ iceServers });

      pc.addTransceiver("video", { direction: "recvonly" });
      pc.addTransceiver("audio", { direction: "recvonly" });

      const dc = pc.createDataChannel("gamepad", { ordered: false, maxRetransmits: 0 });
      if (window.PX_GAMEPAD) window.PX_GAMEPAD.setDataChannel(dc);

      pc.ontrack = async (event) => {
        if (!video.srcObject) {
          video.srcObject = event.streams[0] || new MediaStream([event.track]);
        } else if (!event.streams[0]) {
          video.srcObject.addTrack(event.track);
        }
        stage.classList.add("has-stream");
        revealHud();

        try {
          await video.play();
        } catch (_) {
          // Safari blocks unmuted autoplay without gesture; mute briefly so video starts
          video.muted = true;
          syncMuteBtn();
          video.play().catch(() => {});
        }
      };

      pc.onconnectionstatechange = () => {
        if (!pc) return;
        const s = pc.connectionState;
        if (s === "connected") {
          setState("connected", "متصل");
          revealHud();
        } else if (s === "failed" || s === "disconnected" || s === "closed") {
          if (s === "failed") showError("فشل اتصال WebRTC");
          disconnect();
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
        }),
      });
      if (!res.ok) throw new Error(`فشل إرسال Offer (${res.status})`);

      const answer = await res.json();
      await pc.setRemoteDescription(new RTCSessionDescription(answer));
    } catch (err) {
      showError(err && err.message ? err.message : "تعذر الاتصال");
      disconnect();
      setState("error", "خطأ");
    }
  }

  // Events
  startBtn.addEventListener("click", connect);
  sessionBtn.addEventListener("click", () => (pc ? disconnect() : connect()));

  muteBtn.addEventListener("click", () => {
    video.muted = !video.muted;
    syncMuteBtn();
    if (!video.muted) video.play().catch(() => {});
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
      revealHud();
    });
  });

  zoomRange.addEventListener("input", () => {
    zoomVal.textContent = `${Number(zoomRange.value).toFixed(2)}x`;
    if (stage.dataset.fit === "cover") {
      video.style.transform = `scale(${zoomRange.value})`;
    }
    revealHud();
  });

  fullscreenBtn.addEventListener("click", async () => {
    const fsEl = document.fullscreenElement || document.webkitFullscreenElement;
    if (fsEl) {
      if (document.exitFullscreen) await document.exitFullscreen();
      else if (document.webkitExitFullscreen) document.webkitExitFullscreen();
      return;
    }

    try {
      if (stage.requestFullscreen) {
        await stage.requestFullscreen();
        revealHud();
        return;
      }
      if (stage.webkitRequestFullscreen) {
        stage.webkitRequestFullscreen();
        revealHud();
        return;
      }
    } catch (_) {
      // Fallback for iOS Safari
    }

    if (typeof video.webkitEnterFullscreen === "function") {
      video.webkitEnterFullscreen();
    } else {
      showError("ملء الشاشة غير مدعوم في هذا المتصفح");
    }
  });

  stage.addEventListener("pointerdown", (e) => {
    if (!displayMenu.contains(e.target) && e.target !== displayMenuBtn) {
      displayMenu.hidden = true;
      displayMenuBtn.setAttribute("aria-expanded", "false");
    }
    revealHud();
  });
  stage.addEventListener("pointermove", revealHud);
  window.addEventListener("keydown", revealHud);

  syncMuteBtn();
  applyDisplayMode("fit");
})();
