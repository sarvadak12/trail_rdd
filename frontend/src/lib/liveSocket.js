// Connection to the live detection WebSocket (backend/live.py). Sends one frame at a time and waits for its answer,
// so results never fall behind the video. Reconnects by itself.
// No imports, so it runs under Node: node --test src/lib/liveSocket.test.mjs

const ANSWER_TIMEOUT_MS = 12000;
const MAX_RETRY_MS = 10000;

/** http(s)://server -> ws(s)://server/ws/detect */
export const liveSocketUrl = (apiBase) => `${String(apiBase).replace(/^http/i, "ws")}/ws/detect`;

/**
 * onStatus("connecting" | "open" | "reconnecting" | "full" | "unavailable")
 *   full:        the server has no free place; it is tried again
 *   unavailable: the connection never worked (older server, or a network that blocks WebSockets);
 *                the page then uses POST /predict instead
 */
export function createLiveSocket(url, { onStatus = () => {}, onOpen = () => {}, Socket = globalThis.WebSocket, retryMs = 1000 } = {}) {
  let ws = null, waiting = null, timer = null;
  let closed = false, everOpen = false, failures = 0, maxFps = 6, full = false;

  const settle = (value) => {
    if (!waiting) return;
    clearTimeout(waiting.timer);
    const { resolve } = waiting;
    waiting = null;
    resolve(value);
  };

  function connect() {
    if (closed) return;
    onStatus(everOpen ? "reconnecting" : "connecting");
    let ready = false;
    full = false;
    let socket;
    try {
      socket = new Socket(url);
    } catch {
      closed = true;
      onStatus("unavailable");
      return;
    }
    ws = socket;
    socket.onmessage = (event) => {
      if (socket !== ws) return;
      let msg;
      try { msg = JSON.parse(event.data); } catch { return; }
      if (msg.type === "ready") {
        ready = everOpen = true;
        failures = 0;
        maxFps = Number(msg.max_fps) || maxFps;
        onOpen();
        onStatus("open");
      } else if (msg.code === "live_full") {
        full = true;
        onStatus("full");
      } else settle(msg);
    };
    socket.onclose = () => {
      if (socket !== ws) return;
      ws = null;
      settle(null);
      if (closed) return;
      if (!ready && !full) failures += 1;
      if (!everOpen && failures >= 2) {
        closed = true;
        onStatus("unavailable");
        return;
      }
      if (!full) onStatus(everOpen ? "reconnecting" : "connecting");
      timer = setTimeout(connect, full ? MAX_RETRY_MS : Math.min(MAX_RETRY_MS, retryMs * 2 ** Math.max(0, failures - 1)));
    };
    socket.onerror = () => {};            // onclose always follows
  }

  connect();
  return {
    get isOpen() { return Boolean(ws) && everOpen && !full && ws.readyState === 1; },
    get minInterval() { return 1000 / maxFps; },
    /** Sends one JPEG Blob. Resolves with the server's message, or null when the connection was lost. */
    detect(blob) {
      if (waiting || !ws || ws.readyState !== 1) return Promise.resolve(null);
      return new Promise((resolve) => {
        const socket = ws;
        waiting = { resolve, timer: setTimeout(() => socket.close(), ANSWER_TIMEOUT_MS) };
        socket.send(blob);
      });
    },
    close() {
      closed = true;
      clearTimeout(timer);
      const socket = ws;
      ws = null;
      settle(null);
      socket?.close();
    },
  };
}
