// PX Raid — WebRTC Bridge Frontend Config
(() => {
  const params = new URLSearchParams(window.location.search);
  const rawApi =
    params.get("api") ||
    params.get("signaling") ||
    params.get("bridge") ||
    "";

  function normalizeBaseUrl(input) {
    const trimmed = String(input || "").trim();
    if (!trimmed) return "";
    try {
      const parsed = new URL(trimmed, window.location.origin);
      // Convert ws/wss to http/https so fetch()-based signaling never throws a URL pattern error
      if (parsed.protocol === "ws:") parsed.protocol = "http:";
      if (parsed.protocol === "wss:") parsed.protocol = "https:";
      if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return "";
      return parsed.href.replace(/\/$/, "");
    } catch (_) {
      return "";
    }
  }

  window.PX_CONFIG = {
    // Base URL of the backend API (leave "" for same-origin, or e.g. "https://bridge.pxraid.com")
    API_BASE_URL: normalizeBaseUrl(rawApi),

    // Signaling endpoints (HTTP)
    ICE_CONFIG_PATH: "/ice-config", // GET
    OFFER_PATH: "/offer",           // POST

    // Optional booking window (ISO string or epoch ms; empty = active immediately)
    SESSION_START: "",
    SESSION_END: "",

    // Gamepad analog stick deadzone (0.0 - 0.5)
    GAMEPAD_DEADZONE: 0.08,
  };
})();
