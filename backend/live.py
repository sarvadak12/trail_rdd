"""
Live road damage detection: the WebSocket /ws/detect used by the live camera page.

One connection = one phone. The browser sends one JPEG frame (binary message) and waits for the answer before
sending the next one, so results never fall behind the video:

    server -> {"type": "ready", "max_fps": 6}
    client -> <JPEG bytes>
    server -> {"type": "result", "frame": 1, "detections": [...], "image_width": ..., "image_height": ...}
              {"type": "busy", "retry_ms": 1000}          photos are being analysed first; send a newer frame later
              {"type": "error", "code": ..., "message": ...}

Detections have the same fields as POST /predict, plus "track_id" (the same defect keeps its number from frame to
frame) and "confirmed" (seen often enough not to be a one-frame mistake). Only best.pt runs here, for speed. Nothing
is stored: a report is saved through /predict and POST /api/reports, after the person has reviewed it.

No GPS position is sent over this connection. app.py passes in the model call; this file does not load any model.
"""

from __future__ import annotations

import asyncio
import io
import logging
import math
import os
import time
from collections import Counter
from contextlib import asynccontextmanager

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from PIL import Image, ImageOps
from starlette.concurrency import run_in_threadpool

from scoring import canonical, detection_severity

log = logging.getLogger("roadwatch.live")

MAX_FPS = max(0.2, float(os.getenv("ROADWATCH_LIVE_MAX_FPS", "6")))         # per phone
MAX_SESSIONS = max(1, int(os.getenv("ROADWATCH_LIVE_MAX_SESSIONS", "6")))   # phones at once, per server process
MAX_PER_CLIENT = 3                 # connections from one address
MAX_FRAME_BYTES = 1024 * 1024
MAX_FRAME_SIDE = 2000              # pixels
IDLE_SECONDS = 60                  # a connection that sends nothing is closed
SLOT_WAIT_SECONDS = 5              # a frame that waited longer is out of date anyway


# ── sharing the model between photos and live frames ────────────────────────

class Gate:
    """At most `slots` model runs at once. Uploaded photos go first: a live frame waits while any photo is waiting."""

    def __init__(self, slots: int):
        self._slots = asyncio.Semaphore(slots)
        self._photos_waiting = 0

    @asynccontextmanager
    async def photo(self, timeout: float):
        self._photos_waiting += 1
        try:
            await asyncio.wait_for(self._slots.acquire(), timeout)
        finally:
            self._photos_waiting -= 1
        try:
            yield
        finally:
            self._slots.release()

    @asynccontextmanager
    async def live(self, timeout: float):
        deadline = time.monotonic() + timeout
        while self._photos_waiting or self._slots.locked():
            if time.monotonic() >= deadline:
                raise asyncio.TimeoutError
            await asyncio.sleep(0.02)
        await self._slots.acquire()          # free at this moment, so this does not wait
        try:
            yield
        finally:
            self._slots.release()


# ── tracking ────────────────────────────────────────────────────────────────

def _iou(a, b) -> float:
    w = min(a[2], b[2]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[1], b[1])
    if w <= 0 or h <= 0:
        return 0.0
    inter = w * h
    return inter / ((a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter)


class _Track:
    def __init__(self, number: int, box, name: str, conf: float, t: float):
        self.id, self.box, self.seen = number, box, t
        self.vx = self.vy = 0.0
        self.hits, self.best = 1, conf
        self.votes: Counter = Counter({name: conf})

    def predict(self, t: float):
        dt = t - self.seen
        return [self.box[0] + self.vx * dt, self.box[1] + self.vy * dt,
                self.box[2] + self.vx * dt, self.box[3] + self.vy * dt]

    def update(self, box, name: str, conf: float, t: float):
        dt = max(t - self.seen, 1e-3)
        dx = ((box[0] + box[2]) - (self.box[0] + self.box[2])) / 2 / dt
        dy = ((box[1] + box[3]) - (self.box[1] + self.box[3])) / 2 / dt
        k = 1.0 if self.hits == 1 else 0.5            # smooth the speed, so one jumpy box does not throw it off
        self.vx, self.vy = self.vx + k * (dx - self.vx), self.vy + k * (dy - self.vy)
        self.box, self.seen = box, t
        self.hits += 1
        self.best = max(self.best, conf)
        self.votes[name] += conf

    @property
    def name(self) -> str:
        return self.votes.most_common(1)[0][0]         # the type seen most, so the label does not flicker

    @property
    def confirmed(self) -> bool:
        return self.hits >= 3 or (self.hits == 2 and self.best >= 0.5)


class Tracker:
    """
    Follows defects between frames that are 0.15-1 s apart while the camera moves: each defect's next position is
    predicted from its last movement, then matched by overlap or, for thin cracks and fast movement, by distance.
    Boxes are [x1, y1, x2, y2] as fractions of the frame.
    """

    LOST_SECONDS = 1.5

    def __init__(self):
        self._tracks: list[_Track] = []
        self._next = 1

    def update(self, detections: list[dict], t: float) -> list[dict]:
        """detections: [{"box", "class_name", "confidence"}]. Returns them with "track_id", "class_name", "confirmed"."""
        self._tracks = [k for k in self._tracks if t - k.seen <= self.LOST_SECONDS]
        pairs = []
        for i, d in enumerate(detections):
            for track in self._tracks:
                score = self._match(track, d, t)
                if score > 0:
                    pairs.append((score, i, track))
        pairs.sort(key=lambda p: p[0], reverse=True)
        used_dets, used_tracks, out = set(), set(), [None] * len(detections)
        for _, i, track in pairs:
            if i in used_dets or track.id in used_tracks:
                continue
            d = detections[i]
            track.update(d["box"], d["class_name"], d["confidence"], t)
            used_dets.add(i)
            used_tracks.add(track.id)
            out[i] = track
        for i, d in enumerate(detections):
            if out[i] is None:
                out[i] = _Track(self._next, d["box"], d["class_name"], d["confidence"], t)
                self._next += 1
                self._tracks.append(out[i])
        return [{**d, "track_id": k.id, "class_name": k.name, "confirmed": k.confirmed}
                for d, k in zip(detections, out)]

    @staticmethod
    def _match(track: _Track, d: dict, t: float) -> float:
        a, b = track.predict(t), d["box"]
        same = canonical(track.name) == canonical(d["class_name"])
        overlap = max(_iou(a, b), _iou(track.box, b))
        if overlap >= (0.1 if same else 0.4):
            return 1 + overlap + (0.2 if same else 0)
        if not same:
            return 0.0
        wa, ha, wb, hb = a[2] - a[0], a[3] - a[1], b[2] - b[0], b[3] - b[1]
        ratio = (wa * ha) / max(wb * hb, 1e-9)
        if not 0.33 < ratio < 3:
            return 0.0
        distance = math.hypot((a[0] + a[2] - b[0] - b[2]) / 2, (a[1] + a[3] - b[1] - b[3]) / 2)
        reach = min(0.25, max(math.hypot(wa, ha), math.hypot(wb, hb)))
        return 1 - distance / reach if distance < reach else 0.0


# ── the WebSocket ───────────────────────────────────────────────────────────

def _decode(raw: bytes) -> Image.Image:
    img = Image.open(io.BytesIO(raw))
    if img.format not in ("JPEG", "WEBP", "PNG") or max(img.size) > MAX_FRAME_SIDE:
        raise ValueError("unsupported frame")
    return ImageOps.exif_transpose(img).convert("RGB")


def _public(d: dict) -> dict:
    """The same fields as POST /predict. Without an outline, the damaged area is the box area."""
    x1, y1, x2, y2 = d["box"]
    w, h = x2 - x1, y2 - y1
    area = round(w * h, 4)
    return {"track_id": d["track_id"], "confirmed": d["confirmed"], "class_name": d["class_name"],
            "confidence": d["confidence"], "severity": detection_severity(d["class_name"], area),
            "bbox": [round(v, 4) for v in ((x1 + x2) / 2, (y1 + y2) / 2, w, h)],
            "bbox_area_ratio": area, "affected_area_ratio": area}


def register(app: FastAPI, detect, gate: Gate, origins: list[str]) -> None:
    """detect(PIL image) -> [{"box": [x1, y1, x2, y2] (0..1), "class_name", "confidence"}]; runs in a worker thread."""
    sessions: Counter = Counter()

    def work(raw: bytes):
        img = _decode(raw)
        return img.size, detect(img)

    @app.websocket("/ws/detect")
    async def live_detect(ws: WebSocket):
        # Browsers do not apply CORS to WebSockets, so the website address is checked here.
        origin = ws.headers.get("origin")
        if origin and "*" not in origins and origin.rstrip("/") not in {o.rstrip("/") for o in origins}:
            await ws.close(code=1008)
            return
        await ws.accept()
        client = ws.client.host if ws.client else "unknown"
        if sum(sessions.values()) >= MAX_SESSIONS or sessions[client] >= MAX_PER_CLIENT:
            await ws.send_json({"type": "error", "code": "live_full",
                                "message": "Many people are using live detection right now. Trying again shortly."})
            await ws.close(code=1013)
            return
        sessions[client] += 1
        try:
            await _serve(ws)
        except WebSocketDisconnect:
            pass
        except asyncio.TimeoutError:                       # nothing received for IDLE_SECONDS
            await _quietly(ws.close(code=1000))
        except RuntimeError as exc:                        # the browser left while an answer was being sent
            log.info("Live connection ended: %s", exc)
        finally:
            sessions[client] -= 1
            if sessions[client] <= 0:
                del sessions[client]

    async def _serve(ws: WebSocket):
        tracker, number = Tracker(), 0
        await ws.send_json({"type": "ready", "max_fps": MAX_FPS})
        while True:
            message = await asyncio.wait_for(ws.receive(), IDLE_SECONDS)
            if message["type"] == "websocket.disconnect":
                return
            raw = message.get("bytes")
            if not raw:
                await ws.send_json({"type": "error", "code": "bad_frame", "message": "Send a JPEG frame."})
                continue
            if len(raw) > MAX_FRAME_BYTES:
                await ws.send_json({"type": "error", "code": "bad_frame", "message": "The frame is too large."})
                continue
            started = time.monotonic()
            number += 1
            try:
                async with gate.live(SLOT_WAIT_SECONDS):
                    size, found = await run_in_threadpool(work, raw)
            except asyncio.TimeoutError:
                await ws.send_json({"type": "busy", "retry_ms": 1000})
                continue
            except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
                await ws.send_json({"type": "error", "code": "bad_frame", "message": "The frame could not be read."})
                continue
            except Exception:
                log.exception("Live detection failed")
                await ws.send_json({"type": "error", "code": "detect_failed", "message": "Live detection failed."})
                await asyncio.sleep(1)
                continue
            await ws.send_json({"type": "result", "frame": number, "image_width": size[0], "image_height": size[1],
                                "detections": [_public(d) for d in tracker.update(found, started)]})
            # Also holds back a client that ignores max_fps.
            await asyncio.sleep(max(0.0, started + 1 / MAX_FPS - time.monotonic()))


async def _quietly(awaitable) -> None:
    try:
        await awaitable
    except RuntimeError:
        pass
