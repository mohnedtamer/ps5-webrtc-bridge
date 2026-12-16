(() => {
  const cfg = window.PX_CONFIG || {};
  const deadzone = typeof cfg.GAMEPAD_DEADZONE === "number" ? cfg.GAMEPAD_DEADZONE : 0.08;
  const isHostTest = Boolean(cfg.IS_HOST_TEST);

  const padBadge = document.getElementById("padBadge");
  const padLabel = document.getElementById("padLabel");
  const dcBadge = document.getElementById("dcBadge");
  const touchLayer = document.getElementById("touchPadLayer");
  const touchToggleBtn = document.getElementById("touchToggleBtn");

  let dataChannel = null;
  let dcAbort = null;
  let pollTimer = null;
  let padSyncTick = 0;
  let lastPayload = "";
  let lastSentAt = 0;
  let releaseBurstTimer = null;
  let seq = 0;
  let touchEnabled = false;
  let touchOverride = null;

  const touchBtns = new Array(18).fill(0);
  const touchAxes = { lx: 0, ly: 0, rx: 0, ry: 0, l2: 0, r2: 0 };
  const touchBtnElements = [];
  const touchKnobElements = [];

  const dz = (v) => (Math.abs(v) < deadzone ? 0 : Math.round(v * 1000) / 1000);
  const round2 = (v) => Math.round(v * 100) / 100;

  function isTouchDevice() {
    return (
      "ontouchstart" in window ||
      (navigator.maxTouchPoints || 0) > 0 ||
      Boolean(window.matchMedia && window.matchMedia("(pointer: coarse)").matches)
    );
  }

  function getActiveGamepad() {
    if (!navigator.getGamepads) return null;
    const pads = navigator.getGamepads();
    for (let i = 0; i < pads.length; i++) {
      if (pads[i] && pads[i].connected) return pads[i];
    }
    return null;
  }

  function resetTouchState() {
    touchBtns.fill(0);
    touchAxes.lx = 0;
    touchAxes.ly = 0;
    touchAxes.rx = 0;
    touchAxes.ry = 0;
    touchAxes.l2 = 0;
    touchAxes.r2 = 0;
    for (const el of touchBtnElements) {
      el.classList.remove("pressed");
    }
    for (const knob of touchKnobElements) {
      knob.style.transform = "";
    }
  }

  function syncTouchVisibility(pad) {
    if (!touchLayer) return;
    const prevEnabled = touchEnabled;
    const shouldShow = touchOverride !== null ? touchOverride : (isTouchDevice() && !pad);
    touchEnabled = shouldShow;
    touchLayer.hidden = !shouldShow;
    if (touchToggleBtn) {
      touchToggleBtn.classList.toggle("active", shouldShow);
      touchToggleBtn.setAttribute("aria-pressed", String(shouldShow));
    }
    if (prevEnabled && !shouldShow) {
      resetTouchState();
      sendNow(true);
    }
  }

  function updatePadBadge(pad) {
    const connected = Boolean(pad);
    padBadge.dataset.connected = String(connected);
    padLabel.textContent = connected ? "يد التحكم متصلة" : "لا توجد يد تحكم";
    syncTouchVisibility(pad);
  }

  function buildCombinedState(pad) {
    const btns = new Array(18).fill(0);
    for (let i = 0; i < 18; i++) {
      const phys = pad && pad.buttons[i] && pad.buttons[i].pressed ? 1 : 0;
      const virt = touchEnabled && touchBtns[i] ? 1 : 0;
      btns[i] = phys || virt ? 1 : 0;
    }
    // Always block Share (8) and block PS (16) for renters
    btns[8] = 0;
    if (!isHostTest) btns[16] = 0;

    const physLx = pad ? dz(pad.axes[0] || 0) : 0;
    const physLy = pad ? dz(pad.axes[1] || 0) : 0;
    const physRx = pad ? dz(pad.axes[2] || 0) : 0;
    const physRy = pad ? dz(pad.axes[3] || 0) : 0;
    const physL2 = pad ? round2(pad.buttons[6] ? pad.buttons[6].value : 0) : 0;
    const physR2 = pad ? round2(pad.buttons[7] ? pad.buttons[7].value : 0) : 0;

    const virtLx = touchEnabled ? touchAxes.lx : 0;
    const virtLy = touchEnabled ? touchAxes.ly : 0;
    const virtRx = touchEnabled ? touchAxes.rx : 0;
    const virtRy = touchEnabled ? touchAxes.ry : 0;
    const virtL2 = touchEnabled ? touchAxes.l2 : 0;
    const virtR2 = touchEnabled ? touchAxes.r2 : 0;

    return {
      btns,
      lx: Math.abs(virtLx) > Math.abs(physLx) ? virtLx : physLx,
      ly: Math.abs(virtLy) > Math.abs(physLy) ? virtLy : physLy,
      rx: Math.abs(virtRx) > Math.abs(physRx) ? virtRx : physRx,
      ry: Math.abs(virtRy) > Math.abs(physRy) ? virtRy : physRy,
      l2: Math.max(physL2, virtL2),
      r2: Math.max(physR2, virtR2),
    };
  }

  function isNeutralState(state) {
    for (let i = 0; i < state.btns.length; i++) {
      if (state.btns[i]) return false;
    }
    return (
      state.lx === 0 &&
      state.ly === 0 &&
      state.rx === 0 &&
      state.ry === 0 &&
      state.l2 === 0 &&
      state.r2 === 0
    );
  }

  function sendStatePacket(state) {
    if (!dataChannel || dataChannel.readyState !== "open") return;
    seq += 1;
    try {
      dataChannel.send(JSON.stringify({ seq, ...state }));
      lastSentAt = performance.now();
    } catch (_) {}
  }

  function sendNow(forceNeutral = false) {
    if (!dataChannel || dataChannel.readyState !== "open") return;
    const pad = getActiveGamepad();
    if (!pad && !touchEnabled) {
      if (forceNeutral && lastPayload !== "") {
        const neutral = buildCombinedState(null);
        lastPayload = JSON.stringify(neutral);
        sendStatePacket(neutral);
      }
      return;
    }

    const state = buildCombinedState(pad);
    const sig = JSON.stringify(state);
    const now = performance.now();
    const neutral = isNeutralState(state);

    // Resend active non-neutral state every ~80ms so unreliable DataChannel drops never stick inputs.
    const shouldHeartbeat = !neutral && (now - lastSentAt) >= 80;
    if (sig !== lastPayload || shouldHeartbeat) {
      const transitionedToNeutral = sig !== lastPayload && neutral;
      lastPayload = sig;
      sendStatePacket(state);
      if (transitionedToNeutral) {
        clearTimeout(releaseBurstTimer);
        releaseBurstTimer = setTimeout(() => {
          if (dataChannel && dataChannel.readyState === "open" && lastPayload === sig) {
            sendStatePacket(state);
          }
        }, 32);
      }
    }
  }

  function tick() {
    if (!dataChannel || dataChannel.readyState !== "open") {
      stopLoop();
      return;
    }
    if (document.hidden) return;
    const pad = getActiveGamepad();
    padSyncTick = (padSyncTick + 1) & 7;
    if (padSyncTick === 0) updatePadBadge(pad);
    if (pad || touchEnabled) sendNow();
  }

  function stopLoop() {
    if (pollTimer !== null) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
    clearTimeout(releaseBurstTimer);
    releaseBurstTimer = null;
  }

  function ensureLoop() {
    if (pollTimer === null && dataChannel && dataChannel.readyState === "open") {
      updatePadBadge(getActiveGamepad());
      pollTimer = setInterval(tick, 8);
    }
  }

  function buildTouchController() {
    if (!touchLayer) return;
    const makeBtn = (label, idx, analogKey = null, extraClass = "", ariaLabel = "") => {
      const el = document.createElement("button");
      el.type = "button";
      el.className = extraClass ? `touch-btn ${extraClass}` : "touch-btn";
      el.textContent = label;
      el.setAttribute("aria-label", ariaLabel || label);
      touchBtnElements.push(el);
      const pointers = new Set();
      const setState = (on) => {
        touchBtns[idx] = on ? 1 : 0;
        if (analogKey) touchAxes[analogKey] = on ? 1 : 0;
        el.classList.toggle("pressed", on);
        sendNow();
      };
      el.addEventListener("pointerdown", (e) => {
        e.preventDefault();
        el.setPointerCapture?.(e.pointerId);
        pointers.add(e.pointerId);
        setState(true);
      });
      const up = (e) => {
        pointers.delete(e.pointerId);
        if (pointers.size === 0) setState(false);
      };
      el.addEventListener("pointerup", up);
      el.addEventListener("pointercancel", up);
      el.addEventListener("lostpointercapture", up);
      return el;
    };

    const makeStick = (axisX, axisY) => {
      const wrap = document.createElement("div");
      wrap.className = "touch-stick";
      const knob = document.createElement("div");
      knob.className = "touch-stick-knob";
      wrap.appendChild(knob);
      touchKnobElements.push(knob);
      let activeId = null;
      let moveRaf = 0;
      let pendingX = 0;
      let pendingY = 0;

      const applyStick = (clientX, clientY, immediate) => {
        const rect = wrap.getBoundingClientRect();
        if (!rect.width) return;
        const cx = rect.left + rect.width / 2;
        const cy = rect.top + rect.height / 2;
        const maxR = rect.width * 0.36;
        let dx = clientX - cx;
        let dy = clientY - cy;
        const dist = Math.hypot(dx, dy);
        if (dist > maxR) {
          dx = (dx / dist) * maxR;
          dy = (dy / dist) * maxR;
        }
        knob.style.transform = `translate(${dx}px, ${dy}px)`;
        touchAxes[axisX] = dz(dx / maxR);
        touchAxes[axisY] = dz(dy / maxR);
        if (immediate) sendNow();
      };

      wrap.addEventListener("pointerdown", (e) => {
        e.preventDefault();
        if (activeId !== null) return;
        activeId = e.pointerId;
        wrap.setPointerCapture?.(e.pointerId);
        applyStick(e.clientX, e.clientY, true);
      });
      wrap.addEventListener("pointermove", (e) => {
        if (e.pointerId !== activeId) return;
        pendingX = e.clientX;
        pendingY = e.clientY;
        if (!moveRaf) {
          moveRaf = requestAnimationFrame(() => {
            moveRaf = 0;
            if (activeId !== null) applyStick(pendingX, pendingY, true);
          });
        }
      });
      const reset = (e) => {
        if (e.pointerId !== activeId) return;
        activeId = null;
        if (moveRaf) {
          cancelAnimationFrame(moveRaf);
          moveRaf = 0;
        }
        knob.style.transform = "";
        touchAxes[axisX] = 0;
        touchAxes[axisY] = 0;
        sendNow();
      };
      wrap.addEventListener("pointerup", reset);
      wrap.addEventListener("pointercancel", reset);
      wrap.addEventListener("lostpointercapture", reset);
      return wrap;
    };

    const left = document.createElement("div");
    left.className = "touch-cluster left";
    const leftTop = document.createElement("div");
    leftTop.className = "touch-row";
    leftTop.append(
      makeBtn("L2", 6, "l2", "touch-util"),
      makeBtn("L1", 4, null, "touch-util"),
      makeBtn("L3", 10, null, "touch-util")
    );
    const dpad = document.createElement("div");
    dpad.className = "touch-row";
    dpad.append(
      makeBtn("▲", 12, null, "", "أعلى"),
      makeBtn("▼", 13, null, "", "أسفل"),
      makeBtn("◀", 14, null, "", "يسار"),
      makeBtn("▶", 15, null, "", "يمين")
    );
    left.append(leftTop, dpad, makeStick("lx", "ly"));

    const center = document.createElement("div");
    center.className = "touch-cluster center";
    center.append(
      makeBtn("اللمس", 17, null, "touch-util", "لوحة اللمس"),
      makeBtn("خيارات", 9, null, "touch-util", "خيارات")
    );
    if (isHostTest) {
      center.append(makeBtn("PS", 16, null, "touch-util", "زر PlayStation"));
    }

    const right = document.createElement("div");
    right.className = "touch-cluster right";
    const rightTop = document.createElement("div");
    rightTop.className = "touch-row";
    rightTop.append(
      makeBtn("R3", 11, null, "touch-util"),
      makeBtn("R1", 5, null, "touch-util"),
      makeBtn("R2", 7, "r2", "touch-util")
    );
    const face = document.createElement("div");
    face.className = "touch-row";
    face.append(
      makeBtn("△", 3, null, "", "مثلث"),
      makeBtn("○", 1, null, "", "دائرة"),
      makeBtn("×", 0, null, "", "إكس"),
      makeBtn("□", 2, null, "", "مربع")
    );
    right.append(rightTop, face, makeStick("rx", "ry"));

    touchLayer.append(left, center, right);
  }

  buildTouchController();

  if (touchToggleBtn) {
    touchToggleBtn.addEventListener("click", () => {
      touchOverride = !touchEnabled;
      syncTouchVisibility(getActiveGamepad());
    });
  }

  const DC_LABELS = {
    connecting: "التحكم: يتصل",
    open: "التحكم: متصل",
    closing: "التحكم: يغلق",
    closed: "التحكم: مغلق",
  };

  window.addEventListener("gamepadconnected", (e) => {
    updatePadBadge(e.gamepad);
    ensureLoop();
  });

  window.addEventListener("gamepaddisconnected", () => {
    const pad = getActiveGamepad();
    updatePadBadge(pad);
    if (!pad && !touchEnabled) {
      sendNow(true);
    }
  });

  window.addEventListener("blur", () => {
    resetTouchState();
    sendNow(true);
  });

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      resetTouchState();
      sendNow(true);
    } else if (dataChannel && dataChannel.readyState === "open") {
      updatePadBadge(getActiveGamepad());
    }
  });

  updatePadBadge(getActiveGamepad());

  window.PX_GAMEPAD = {
    setDataChannel(dc) {
      if (dcAbort) {
        dcAbort.abort();
        dcAbort = null;
      }
      dataChannel = dc;
      lastPayload = "";
      lastSentAt = 0;
      if (!dc) {
        stopLoop();
        dcBadge.textContent = "التحكم: --";
        return;
      }
      dcAbort = new AbortController();
      const { signal } = dcAbort;
      const sync = () => {
        if (dc !== dataChannel) return;
        dcBadge.textContent = DC_LABELS[dc.readyState] || "التحكم: --";
        if (dc.readyState === "open") {
          ensureLoop();
        } else {
          stopLoop();
        }
      };
      dc.addEventListener("open", sync, { signal });
      dc.addEventListener("close", sync, { signal });
      dc.addEventListener("error", sync, { signal });
      sync();
    },
  };
})();
