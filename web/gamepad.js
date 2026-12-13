(() => {
  const BUTTON_LABELS = [
    "✕", "○", "□", "△",
    "L1", "R1", "L2", "R2",
    "Share", "Opts", "L3", "R3",
    "↑", "↓", "←", "→", "PS",
  ];

  const cfg = window.PX_CONFIG || {};
  const deadzone = typeof cfg.GAMEPAD_DEADZONE === "number" ? cfg.GAMEPAD_DEADZONE : 0.08;

  const panel = document.getElementById("testerPanel");
  const toggleBtn = document.getElementById("testerToggleBtn");
  const padName = document.getElementById("padName");
  const padHint = document.getElementById("padHint");
  const deadzoneVal = document.getElementById("deadzoneVal");
  const lsDot = document.getElementById("lsDot");
  const rsDot = document.getElementById("rsDot");
  const lsVal = document.getElementById("lsVal");
  const rsVal = document.getElementById("rsVal");
  const l2Fill = document.getElementById("l2Fill");
  const r2Fill = document.getElementById("r2Fill");
  const l2Val = document.getElementById("l2Val");
  const r2Val = document.getElementById("r2Val");
  const btnMap = document.getElementById("btnMap");
  const dcStatus = document.getElementById("dcStatus");

  deadzoneVal.textContent = deadzone.toFixed(2);

  // Build button pills once
  const btnEls = BUTTON_LABELS.map((label) => {
    const el = document.createElement("span");
    el.className = "pad-btn";
    el.textContent = label;
    btnMap.appendChild(el);
    return el;
  });

  let dataChannel = null;
  let rafId = null;
  let lastSentPayload = "";

  const applyDeadzone = (v) => (Math.abs(v) < deadzone ? 0 : Math.round(v * 1000) / 1000);
  const round2 = (v) => Math.round(v * 100) / 100;

  function getActiveGamepad() {
    if (!navigator.getGamepads) return null;
    const pads = navigator.getGamepads();
    for (let i = 0; i < pads.length; i++) {
      if (pads[i] && pads[i].connected) return pads[i];
    }
    return null;
  }

  function buildState(pad) {
    return {
      axes: [
        applyDeadzone(pad.axes[0] || 0),
        applyDeadzone(pad.axes[1] || 0),
        applyDeadzone(pad.axes[2] || 0),
        applyDeadzone(pad.axes[3] || 0),
      ],
      buttons: pad.buttons.slice(0, BUTTON_LABELS.length).map((b) => (b.pressed ? 1 : 0)),
      triggers: [
        round2(pad.buttons[6] ? pad.buttons[6].value : 0),
        round2(pad.buttons[7] ? pad.buttons[7].value : 0),
      ],
    };
  }

  function sendGamepadState(state) {
    if (!dataChannel || dataChannel.readyState !== "open") return;
    const payload = JSON.stringify(state);
    if (payload === lastSentPayload) return;
    lastSentPayload = payload;
    try {
      dataChannel.send(payload);
    } catch (_) {
      // Channel closing/closed; state listener will update status
    }
  }

  function renderTester(pad, state) {
    if (panel.hidden) return;
    if (!pad) {
      padName.textContent = "No controller detected";
      padHint.textContent = "Press any button on DualSense / GameSir to wake";
      return;
    }

    padName.textContent = pad.id;
    padHint.textContent = `${pad.buttons.length} buttons · ${pad.axes.length} axes`;

    const [lx, ly, rx, ry] = state.axes;
    lsDot.style.transform = `translate(${lx * 28}px, ${ly * 28}px)`;
    rsDot.style.transform = `translate(${rx * 28}px, ${ry * 28}px)`;
    lsVal.textContent = `L: ${lx.toFixed(2)}, ${ly.toFixed(2)}`;
    rsVal.textContent = `R: ${rx.toFixed(2)}, ${ry.toFixed(2)}`;

    const [l2, r2] = state.triggers;
    l2Fill.style.width = `${l2 * 100}%`;
    r2Fill.style.width = `${r2 * 100}%`;
    l2Val.textContent = l2.toFixed(2);
    r2Val.textContent = r2.toFixed(2);

    btnEls.forEach((el, i) => {
      el.classList.toggle("pressed", Boolean(state.buttons[i]));
    });
  }

  function tick() {
    const pad = getActiveGamepad();
    if (pad) {
      const state = buildState(pad);
      sendGamepadState(state);
      renderTester(pad, state);
    } else {
      renderTester(null, null);
    }

    const shouldRun = !panel.hidden || (dataChannel && dataChannel.readyState === "open");
    rafId = shouldRun ? requestAnimationFrame(tick) : null;
  }

  function ensureLoop() {
    if (!rafId) rafId = requestAnimationFrame(tick);
  }

  toggleBtn.addEventListener("click", () => {
    const open = panel.hidden;
    panel.hidden = !open;
    toggleBtn.classList.toggle("active", open);
    toggleBtn.setAttribute("aria-expanded", String(open));
    if (open) ensureLoop();
  });

  window.addEventListener("gamepadconnected", ensureLoop);
  window.addEventListener("gamepaddisconnected", () => renderTester(getActiveGamepad(), null));

  // Exposed for webrtc.js to bind/unbind the "gamepad" DataChannel
  window.PX_GAMEPAD = {
    setDataChannel(dc) {
      dataChannel = dc;
      lastSentPayload = "";
      if (!dc) {
        dcStatus.textContent = 'Channel "gamepad": idle';
        return;
      }
      const updateStatus = () => {
        dcStatus.textContent = `Channel "gamepad": ${dc.readyState}`;
        if (dc.readyState === "open") ensureLoop();
      };
      dc.addEventListener("open", updateStatus);
      dc.addEventListener("close", updateStatus);
      dc.addEventListener("error", updateStatus);
      updateStatus();
    },
  };
})();
