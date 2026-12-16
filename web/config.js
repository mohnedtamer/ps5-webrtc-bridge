// PX Raid — WebRTC Bridge Frontend Config
(() => {
  const params = new URLSearchParams(window.location.search);
  const hashParams = new URLSearchParams(
    window.location.hash.startsWith("#") ? window.location.hash.slice(1) : window.location.hash
  );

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

  function decodeJwtPayload(token) {
    const parts = String(token || "").split(".");
    if (parts.length !== 3) return null;
    try {
      const b64 = parts[1].replace(/-/g, "+").replace(/_/g, "/");
      const pad = b64 + "=".repeat((4 - (b64.length % 4)) % 4);
      const bin = atob(pad);
      const bytes = Uint8Array.from(bin, (c) => c.charCodeAt(0));
      const text = new TextDecoder().decode(bytes);
      const parsed = JSON.parse(text);
      return parsed && typeof parsed === "object" ? parsed : null;
    } catch (_) {
      return null;
    }
  }

  const prev = window.PX_CONFIG && typeof window.PX_CONFIG === "object" ? window.PX_CONFIG : {};
  const rawToken =
    String(
      prev.STREAM_TOKEN ||
      hashParams.get("token") ||
      hashParams.get("stream_token") ||
      params.get("token") ||
      params.get("stream_token") ||
      ""
    ).trim();

  // Remove sensitive token from URL hash/query history after capture.
  if (hashParams.has("token") || hashParams.has("stream_token")) {
    hashParams.delete("token");
    hashParams.delete("stream_token");
    const cleanHash = hashParams.toString();
    const cleanUrl = window.location.pathname + window.location.search + (cleanHash ? `#${cleanHash}` : "");
    try {
      window.history.replaceState(null, "", cleanUrl);
    } catch (_) {}
  }

  const claims = decodeJwtPayload(rawToken) || {};

  window.PX_CONFIG = {
    // Base URL of the backend API ("" for same-origin, or e.g. "https://bridge.pxraid.com")
    API_BASE_URL: normalizeBaseUrl(rawApi) || normalizeBaseUrl(prev.API_BASE_URL || ""),

    // Signaling endpoints (HTTP)
    ICE_CONFIG_PATH: prev.ICE_CONFIG_PATH || "/ice-config", // GET
    OFFER_PATH: prev.OFFER_PATH || "/offer",                // POST

    // Booking-scoped HS256 JWT & resolved scope identifiers
    STREAM_TOKEN: rawToken,
    BOOKING_ID: String(prev.BOOKING_ID || params.get("booking_id") || claims.bookingId || "").trim(),
    CONSOLE_ID: String(prev.CONSOLE_ID || params.get("console_id") || claims.consoleId || "").trim(),
    IS_HOST_TEST: Boolean(
      prev.IS_HOST_TEST === true ||
      claims.isHostTest === true ||
      params.get("host_test") === "1"
    ),
    TOKEN_EXP: typeof claims.exp === "number" ? claims.exp : null,

    // Optional booking window (ISO string or epoch ms; empty = active immediately)
    SESSION_START: prev.SESSION_START || "",
    SESSION_END: prev.SESSION_END || "",

    // Gamepad analog stick deadzone (0.0 - 0.5)
    GAMEPAD_DEADZONE: typeof prev.GAMEPAD_DEADZONE === "number" ? prev.GAMEPAD_DEADZONE : 0.08,
  };
})();
