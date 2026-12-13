// PX Raid — WebRTC Bridge Frontend Config
window.PX_CONFIG = {
  // Base URL of the backend API (leave "" for same-origin, or e.g. "http://192.168.1.10:8000")
  API_BASE_URL: "",

  // Signaling endpoints
  ICE_CONFIG_PATH: "/ice-config", // GET
  OFFER_PATH: "/offer",           // POST

  // Gamepad analog stick deadzone (0.0 - 0.5)
  GAMEPAD_DEADZONE: 0.08,
};
