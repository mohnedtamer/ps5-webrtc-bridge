(() => {
  const cfg = window.PX_CONFIG || {};
  const deadzone = typeof cfg.GAMEPAD_DEADZONE === "number" ? cfg.GAMEPAD_DEADZONE : 0.08;

  const padBadge = document.getElementById("padBadge");
  const padLabel = document.getElementById("padLabel");
  const dcBadge = document.getElementById("dcBadge");

  let dataChannel = null;
  let rafId = null;
  let lastPayload = "";

  const dz = (v) => (Math.abs(v) < deadzone ? 0 : Math.round(v * 1000) / 1000);
  const round2 = (v) => Math.round(v * 100) / 100;

  function getActiveGamepad() {
    if (!navigator.getGamepads) return null;
    const pads = navigator.getGamepads();
    for (let i = 0; i < pads.length; i++) {
      if (pads[i] && pads[i].connected) return pads[i];
    }
    return null;
  }

  function updatePadBadge(pad) {
    const connected = Boolean(pad);
    padBadge.dataset.connected = String(connected);
    padLabel.textContent = connected ? "الدراع متصل" : "لا يوجد دراع";
  }

  function buildState(pad) {
    return {
      btns: pad.buttons.slice(0, 17).map((b) => (b.pressed ? 1 : 0)),
      lx: dz(pad.axes[0] || 0),
      ly: dz(pad.axes[1] || 0),
      rx: dz(pad.axes[2] || 0),
      ry: dz(pad.axes[3] || 0),
      l2: round2(pad.buttons[6] ? pad.buttons[6].value : 0),
      r2: round2(pad.buttons[7] ? pad.buttons[7].value : 0),
    };
  }

  function tick() {
    const pad = getActiveGamepad();
    updatePadBadge(pad);

    if (pad && dataChannel && dataChannel.readyState === "open") {
      const payload = JSON.stringify(buildState(pad));
      if (payload !== lastPayload) {
        lastPayload = payload;
        try {
          dataChannel.send(payload);
        } catch (_) {
          // Channel closing; state listener updates badge
        }
      }
    }

    rafId = dataChannel && dataChannel.readyState === "open" ? requestAnimationFrame(tick) : null;
  }

  function ensureLoop() {
    if (!rafId) rafId = requestAnimationFrame(tick);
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
        dcBadge.textContent = "التحكم: --";
        return;
      }
      const sync = () => {
        dcBadge.textContent = DC_LABELS[dc.readyState] || "التحكم: --";
        if (dc.readyState === "open") ensureLoop();
      };
      dc.addEventListener("open", sync);
      dc.addEventListener("close", sync);
      dc.addEventListener("error", sync);
      sync();
    },
  };
})();
