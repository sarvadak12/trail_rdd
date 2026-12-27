import test from "node:test";
import assert from "node:assert/strict";
import { createLiveSocket, liveSocketUrl } from "./liveSocket.js";

const tick = (ms = 5) => new Promise((r) => setTimeout(r, ms));

function fakeSocket(script) {
  const made = [];
  class Fake {
    constructor(url) { this.url = url; this.readyState = 0; this.sent = []; made.push(this); setTimeout(() => script(this, made.length), 0); }
    open() { this.readyState = 1; this.say({ type: "ready", max_fps: 5 }); }
    say(msg) { this.onmessage?.({ data: JSON.stringify(msg) }); }
    send(data) { this.sent.push(data); }
    close() { if (this.readyState === 3) return; this.readyState = 3; setTimeout(() => this.onclose?.(), 0); }
  }
  return { Fake, made };
}

test("address follows the API address", () => {
  assert.equal(liveSocketUrl("https://api.example"), "wss://api.example/ws/detect");
  assert.equal(liveSocketUrl("http://127.0.0.1:8000"), "ws://127.0.0.1:8000/ws/detect");
});

test("one frame at a time, answered in order", async () => {
  const { Fake, made } = fakeSocket((s) => s.open());
  const s = createLiveSocket("ws://x", { Socket: Fake });
  assert.equal(await s.detect("early"), null);
  await tick();
  assert.equal(s.isOpen, true);
  assert.equal(s.minInterval, 200);
  const first = s.detect("f1");
  assert.equal(await s.detect("f2"), null);           // refused while one is on its way
  made[0].say({ type: "result", frame: 1, detections: [] });
  assert.equal((await first).frame, 1);
  assert.deepEqual(made[0].sent, ["f1"]);
  s.close();
});

test("a lost connection releases the frame and reconnects", async () => {
  const status = [];
  let opened = 0;
  const { Fake, made } = fakeSocket((s) => s.open());
  const s = createLiveSocket("ws://x", { Socket: Fake, retryMs: 1, onStatus: (v) => status.push(v), onOpen: () => { opened += 1; } });
  await tick();
  const waiting = s.detect("f1");
  made[0].close();
  assert.equal(await waiting, null);
  await tick(20);
  assert.equal(opened, 2);
  assert.deepEqual(status, ["connecting", "open", "reconnecting", "reconnecting", "open"]);
  s.close();
});

test("a server without live detection is reported, not retried forever", async () => {
  const status = [];
  const { Fake, made } = fakeSocket((s) => s.close());
  createLiveSocket("ws://x", { Socket: Fake, retryMs: 1, onStatus: (v) => status.push(v) });
  await tick(40);
  assert.equal(status.at(-1), "unavailable");
  assert.equal(made.length, 2);
});

test("closing stops everything", async () => {
  const { Fake, made } = fakeSocket((s) => s.open());
  const s = createLiveSocket("ws://x", { Socket: Fake, retryMs: 1 });
  await tick();
  const waiting = s.detect("f1");
  s.close();
  assert.equal(await waiting, null);
  await tick(20);
  assert.equal(made.length, 1);
});
