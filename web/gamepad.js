(() => {
  const cfg = window.PX_CONFIG || {};
  const deadzone = typeof cfg.GAMEPAD_DEADZONE === "number" ? cfg.GAMEPAD_DEADZONE : 0.08;
  const isHostTest = new URLSearchParams(window.location.search).get("host_test") === "1";

  const padBadge = document.getElementById("padBadge");
  const padLabel = document.getElementById("padLabel");
  const dcBadge = document.getElementById("dcBadge");
  const touchLayer = document.getElementById("touchPadLayer");
  const touchToggleBtn = document.getElementById("touchToggleBtn");

  let dataChannel = null;
  let pollTimer = null;
  let padSyncTick = 0;
  let lastPayload = "";
  let touchEnabled = false;
  let touchOverride = null;

  const touchBtns = new Array(18).fill(0);
  const touchAxes = { lx: 0, ly: 0, rx: 0, ry: 0, l2: 0, r2: 0 };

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

  function syncTouchVisibility(pad) {
    if (!touchLayer) return;
    const shouldShow = touchOverride !== null ? touchOverride : (isTouchDevice() && !pad);
    touchEnabled = shouldShow;
    touchLayer.hidden = !shouldShow;
    if (touchToggleBtn) {
      touchToggleBtn.classList.toggle("active", shouldShow);
      touchToggleBtn.setAttribute("aria-pressed", String(shouldShow));
    }
  }

  function updatePadBadge(pad) {
    const connected = Boolean(pad);
    padBadge.dataset.connected = String(connected);
    padLabel.textContent = connected ? "الدراع متصل" : "لا يوجد دراع";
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

    return {
      btns,
      lx: Math.abs(touchAxes.lx) > Math.abs(physLx) ? touchAxes.lx : physLx,
      ly: Math.abs(touchAxes.ly) > Math.abs(physLy) ? touchAxes.ly : physLy,
      rx: Math.abs(touchAxes.rx) > Math.abs(physRx) ? touchAxes.rx : physRx,
      ry: Math.abs(touchAxes.ry) > Math.abs(physRy) ? touchAxes.ry : physRy,
      l2: Math.max(physL2, touchEnabled ? touchAxes.l2 : 0),
      r2: Math.max(physR2, touchEnabled ? touchAxes.r2 : 0),
    };
  }

  function sendNow() {
    if (!dataChannel || dataChannel.readyState !== "open") return;
    const pad = getActiveGamepad();
    if (!pad && !touchEnabled) return;
    const payload = JSON.stringify(buildCombinedState(pad));
    if (payload !== lastPayload) {
      lastPayload = payload;
      try {
        dataChannel.send(payload);
      } catch (_) {}
    }
  }

  function tick() {
    if (!dataChannel || dataChannel.readyState !== "open") {
      stopLoop();
      return;
    }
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
  }

  function ensureLoop() {
    if (pollTimer === null && dataChannel && dataChannel.readyState === "open") {
      updatePadBadge(getActiveGamepad());
      pollTimer = setInterval(tick, 8);
    }
  }

  function buildTouchController() {
    if (!touchLayer) return;
    const makeBtn = (label, idx, analogKey = null) => {
      const el = document.createElement("button");
      el.type = "button";
      el.className = "touch-btn";
      el.textContent = label;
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
      let activeId = null;
      const update = (clientX, clientY) => {
        const rect = wrap.getBoundingClientRect();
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
        sendNow();
      };
      wrap.addEventListener("pointerdown", (e) => {
        e.preventDefault();
        if (activeId !== null) return;
        activeId = e.pointerId;
        wrap.setPointerCapture?.(e.pointerId);
        update(e.clientX, e.clientY);
      });
      wrap.addEventListener("pointermove", (e) => {
        if (e.pointerId === activeId) update(e.clientX, e.clientY);
      });
      const reset = (e) => {
        if (e.pointerId !== activeId) return;
        activeId = null;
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
    leftTop.style.display = "flex";
    leftTop.style.gap = "6px";
    leftTop.append(makeBtn("L2", 6, "l2"), makeBtn("L1", 4), makeBtn("L3", 10));
    const dpad = document.createElement("div");
    dpad.style.display = "flex";
    dpad.style.gap = "6px";
    dpad.append(makeBtn("▲", 12), makeBtn("▼", 13), makeBtn("◀", 14), makeBtn("▶", 15));
    left.append(leftTop, dpad, makeStick("lx", "ly"));

    const center = document.createElement("div");
    center.className = "touch-cluster center";
    center.append(makeBtn("Touch", 17), makeBtn("Opt", 9));

    const right = document.createElement("div");
    right.className = "touch-cluster right";
    const rightTop = document.createElement("div");
    rightTop.style.display = "flex";
    rightTop.style.gap = "6px";
    rightTop.append(makeBtn("R3", 11), makeBtn("R1", 5), makeBtn("R2", 7, "r2"));
    const face = document.createElement("div");
    face.style.display = "flex";
    face.style.gap = "6px";
    face.append(makeBtn("△", 3), makeBtn("○", 1), makeBtn("×", 0), makeBtn("□", 2));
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
    updatePadBadge(getActiveGamepad());
  });

  updatePadBadge(getActiveGamepad());

  window.PX_GAMEPAD = {
    setDataChannel(dc) {
      dataChannel = dc;
      lastPayload = "";
      if (!dc) {
        stopLoop();
        dcBadge.textContent = "التحكم: --";
        return;
      }
      const sync = () => {
        dcBadge.textContent = DC_LABELS[dc.readyState] || "التحكم: --";
        if (dc.readyState === "open") {
          ensureLoop();
        } else {
          stopLoop();
        }
      };
      dc.addEventListener("open", sync);
      dc.addEventListener("close", sync);
      dc.addEventListener("error", sync);
      sync();
    },
  };
})();
