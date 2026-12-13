(() => {
  const cfg = window.PX_CONFIG || {};
  const apiBase = (cfg.API_BASE_URL || "").replace(/\/$/, "");
  const icePath = cfg.ICE_CONFIG_PATH || "/ice-config";
  const offerPath = cfg.OFFER_PATH || "/offer";

  const stage = document.getElementById("stage");
  const video = document.getElementById("remoteVideo");
  const connBadge = document.getElementById("connBadge");
  const connLabel = document.getElementById("connLabel");
  const metricsEl = document.getElementById("metrics");
  const errorBanner = document.getElementById("errorBanner");
  const connectBtn = document.getElementById("connectBtn");
  const muteBtn = document.getElementById("muteBtn");
  const fullscreenBtn = document.getElementById("fullscreenBtn");

  let pc = null;
  let statsTimer = null;

  function setState(state, label) {
    connBadge.dataset.state = state;
    connLabel.textContent = label;
    const active = state === "connecting" || state === "connected";
    connectBtn.textContent = active ? "Disconnect" : "Connect";
    connectBtn.classList.toggle("primary", !active);
  }

  function showError(msg) {
    errorBanner.textContent = msg || "";
    errorBanner.classList.toggle("visible", Boolean(msg));
  }

  async function fetchIceServers() {
    const res = await fetch(`${apiBase}${icePath}`, { method: "GET" });
    if (!res.ok) throw new Error(`ICE config failed (${res.status})`);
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

  async function pollStats() {
    if (!pc) return;
    try {
      const stats = await pc.getStats();
      let ping = "--";
      let fps = "--";
      stats.forEach((report) => {
        if (report.type === "candidate-pair" && report.state === "succeeded" && report.currentRoundTripTime != null) {
          ping = Math.round(report.currentRoundTripTime * 1000);
        }
        if (report.type === "inbound-rtp" && report.kind === "video" && report.framesPerSecond != null) {
          fps = Math.round(report.framesPerSecond);
        }
      });
      metricsEl.textContent = `Ping: ${ping} ms · FPS: ${fps}`;
    } catch (_) {
      // Ignore transient stats errors during teardown
    }
  }

  function disconnect() {
    if (statsTimer) {
      clearInterval(statsTimer);
      statsTimer = null;
    }
    if (window.PX_GAMEPAD) window.PX_GAMEPAD.setDataChannel(null);
    if (pc) {
      pc.close();
      pc = null;
    }
    video.srcObject = null;
    stage.classList.remove("has-stream");
    metricsEl.textContent = "Ping: -- ms · FPS: --";
    setState("disconnected", "Disconnected");
  }

  async function connect() {
    showError("");
    setState("connecting", "Connecting");

    try {
      const iceServers = await fetchIceServers();
      pc = new RTCPeerConnection({ iceServers });

      pc.addTransceiver("video", { direction: "recvonly" });
      pc.addTransceiver("audio", { direction: "recvonly" });

      const dc = pc.createDataChannel("gamepad", { ordered: false, maxRetransmits: 0 });
      if (window.PX_GAMEPAD) window.PX_GAMEPAD.setDataChannel(dc);

      pc.ontrack = (event) => {
        if (!video.srcObject) {
          video.srcObject = event.streams[0] || new MediaStream([event.track]);
        } else if (!event.streams[0]) {
          video.srcObject.addTrack(event.track);
        }
        stage.classList.add("has-stream");
        video.play().catch(() => {});
      };

      pc.onconnectionstatechange = () => {
        if (!pc) return;
        const s = pc.connectionState;
        if (s === "connected") {
          setState("connected", "Connected");
          if (!statsTimer) statsTimer = setInterval(pollStats, 1000);
        } else if (s === "failed" || s === "disconnected" || s === "closed") {
          if (s === "failed") showError("WebRTC connection failed.");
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
      if (!res.ok) throw new Error(`Offer failed (${res.status})`);

      const answer = await res.json();
      await pc.setRemoteDescription(new RTCSessionDescription(answer));
    } catch (err) {
      showError(err && err.message ? err.message : "Failed to connect.");
      disconnect();
      setState("error", "Error");
    }
  }

  connectBtn.addEventListener("click", () => {
    if (pc) disconnect();
    else connect();
  });

  muteBtn.addEventListener("click", () => {
    video.muted = !video.muted;
    const unmuted = !video.muted;
    muteBtn.textContent = unmuted ? "Mute" : "Unmute";
    muteBtn.classList.toggle("active", unmuted);
    if (unmuted) video.play().catch(() => {});
  });

  fullscreenBtn.addEventListener("click", async () => {
    const fsEl = document.fullscreenElement || document.webkitFullscreenElement;
    if (fsEl) {
      if (document.exitFullscreen) await document.exitFullscreen();
      else if (document.webkitExitFullscreen) document.webkitExitFullscreen();
      return;
    }

    // iOS Safari only supports native fullscreen on <video> via webkitEnterFullscreen
    try {
      if (stage.requestFullscreen) {
        await stage.requestFullscreen();
        return;
      }
      if (stage.webkitRequestFullscreen) {
        stage.webkitRequestFullscreen();
        return;
      }
    } catch (_) {
      // Fall through to iOS video fullscreen
    }

    if (typeof video.webkitEnterFullscreen === "function") {
      video.webkitEnterFullscreen();
    } else {
      showError("Fullscreen is not supported in this browser.");
    }
  });
})();
