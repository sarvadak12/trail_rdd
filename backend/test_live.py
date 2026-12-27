"""Tests for live detection (live.py): tracking, photo priority and the WebSocket. No model is needed."""

import asyncio
import io
import json

import pytest
from fastapi import FastAPI
from PIL import Image

import live


def det(x, y=0.4, w=0.2, h=0.15, name="D40_pothole", conf=0.7):
    return {"box": [x, y, x + w, y + h], "class_name": name, "confidence": conf}


# ── tracker ────────────────────────────────────────────────────────────────

def test_moving_defect_keeps_its_number_and_gets_confirmed():
    t, seen = live.Tracker(), []
    for i in range(5):                                        # moves half its own height per frame
        seen += t.update([det(0.3, 0.1 + i * 0.08, conf=0.4)], i * 0.25)
    assert {d["track_id"] for d in seen} == {1}
    assert [d["confirmed"] for d in seen] == [False, False, True, True, True]


def test_fast_movement_without_overlap_is_still_followed():
    t = live.Tracker()
    ids = {t.update([det(0.4, 0.05 + i * 0.18, h=0.12)], i * 0.3)[0]["track_id"] for i in range(5)}
    assert ids == {1}


def test_confident_defect_is_confirmed_on_the_second_frame():
    t = live.Tracker()
    assert not t.update([det(0.3, conf=0.8)], 0)[0]["confirmed"]
    assert t.update([det(0.3, conf=0.6)], 0.2)[0]["confirmed"]


def test_two_defects_do_not_swap_and_a_new_one_gets_a_new_number():
    t = live.Tracker()
    a, b = t.update([det(0.1), det(0.6)], 0)
    out = t.update([det(0.62), det(0.12), det(0.3, y=0.8)], 0.2)          # other order, plus a new one
    assert [d["track_id"] for d in out] == [b["track_id"], a["track_id"], 3]


def test_missed_frames_are_bridged_but_old_defects_are_forgotten():
    t = live.Tracker()
    first = t.update([det(0.3)], 0)[0]["track_id"]
    t.update([], 0.4)
    assert t.update([det(0.3)], 0.8)[0]["track_id"] == first
    assert t.update([det(0.3)], 10)[0]["track_id"] != first


def test_label_follows_the_majority():
    t = live.Tracker()
    for i, name in enumerate(["D20_alligator_crack", "D20_alligator_crack", "D40_pothole"]):
        out = t.update([det(0.3, name=name)], i * 0.2)
    assert out[0]["track_id"] == 1 and out[0]["class_name"] == "D20_alligator_crack"


# ── photos before live frames ──────────────────────────────────────────────

def test_waiting_photos_go_before_live_frames():
    async def main():
        gate, order = live.Gate(1), []

        async def use(kind, name):
            async with getattr(gate, kind)(5):
                order.append(name)
                await asyncio.sleep(0.05)
        first = asyncio.create_task(use("photo", "p1"))
        await asyncio.sleep(0.01)
        frame = asyncio.create_task(use("live", "frame"))
        await asyncio.sleep(0.01)
        rest = [asyncio.create_task(use("photo", n)) for n in ("p2", "p3")]
        await asyncio.gather(first, frame, *rest)
        assert order == ["p1", "p2", "p3", "frame"]

        async with gate.photo(1):
            with pytest.raises(asyncio.TimeoutError):
                async with gate.live(0.05):
                    pass
            with pytest.raises(asyncio.TimeoutError):
                async with gate.photo(0.05):
                    pass
        async with gate.live(0.1):          # nothing leaked: the slot is free again
            pass
    asyncio.run(main())


# ── WebSocket (driven directly through ASGI, so no extra packages) ─────────

def frame(size=(64, 48)):
    buf = io.BytesIO()
    Image.new("RGB", size, (90, 90, 90)).save(buf, "JPEG")
    return buf.getvalue()


class Socket:
    def __init__(self, app, origin=None, host="1.2.3.4"):
        self.inbox, self.outbox = asyncio.Queue(), asyncio.Queue()
        scope = {"type": "websocket", "path": "/ws/detect", "raw_path": b"/ws/detect", "query_string": b"",
                 "root_path": "", "headers": [(b"origin", origin.encode())] if origin else [],
                 "client": (host, 1), "server": ("test", 80), "scheme": "ws", "subprotocols": [],
                 "asgi": {"version": "3.0"}}
        self.inbox.put_nowait({"type": "websocket.connect"})
        self.task = asyncio.create_task(app(scope, self.inbox.get, self.outbox.put))

    async def read(self):
        m = await asyncio.wait_for(self.outbox.get(), 5)
        return json.loads(m["text"]) if m["type"] == "websocket.send" else m

    async def send(self, data):
        await self.inbox.put({"type": "websocket.receive", **({"bytes": data} if isinstance(data, bytes) else {"text": data})})

    async def leave(self):
        await self.inbox.put({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(self.task, 5)


def make_app(detect=lambda img: [det(0.3)], origins=("*",)):
    app = FastAPI()
    live.register(app, detect, live.Gate(1), list(origins))
    return app


def test_frames_are_answered_with_tracked_detections(monkeypatch):
    monkeypatch.setattr(live, "MAX_FPS", 100)

    async def main():
        ws = Socket(make_app())
        assert (await ws.read())["type"] == "websocket.accept"
        assert (await ws.read())["type"] == "ready"
        for n in (1, 2, 3):
            await ws.send(frame())
            out = await ws.read()
            assert (out["type"], out["frame"], out["image_width"]) == ("result", n, 64)
        d = out["detections"][0]
        assert d["track_id"] == 1 and d["confirmed"] and d["severity"] == "high"
        assert d["bbox"] == [0.4, 0.475, 0.2, 0.15] and d["affected_area_ratio"] == 0.03
        await ws.leave()
    asyncio.run(main())


def test_bad_frames_do_not_end_the_connection(monkeypatch):
    monkeypatch.setattr(live, "MAX_FPS", 100)
    calls = []

    def detect(img):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("model error")
        return []

    async def main():
        ws = Socket(make_app(detect))
        await ws.read(), await ws.read()
        for bad in (b"not a picture", "text", b"x" * (live.MAX_FRAME_BYTES + 1), frame((3000, 10))):
            await ws.send(bad)
            assert (await ws.read())["code"] == "bad_frame"
        await ws.send(frame())
        failed = await ws.read()
        assert failed["code"] == "detect_failed" and "model error" not in failed["message"]
        await ws.send(frame())
        assert (await ws.read())["type"] == "result"
        await ws.leave()
    asyncio.run(main())


def test_other_websites_are_refused():
    async def main():
        app = make_app(origins=("https://roadwatch.example",))
        assert (await Socket(app, "https://evil.example").read())["type"] == "websocket.close"
        ok = Socket(app, "https://roadwatch.example")
        assert (await ok.read())["type"] == "websocket.accept"
        await ok.leave()
    asyncio.run(main())


def test_session_limit_and_places_are_given_back(monkeypatch):
    monkeypatch.setattr(live, "MAX_SESSIONS", 2)

    async def main():
        app = make_app()
        a, b = Socket(app, host="a"), Socket(app, host="b")
        for s in (a, b):
            await s.read()
            assert (await s.read())["type"] == "ready"
        c = Socket(app, host="c")
        await c.read()
        assert (await c.read())["code"] == "live_full"
        await a.leave()
        d = Socket(app, host="d")
        await d.read()
        assert (await d.read())["type"] == "ready"
        await b.leave(), await d.leave()
    asyncio.run(main())


def test_idle_connection_is_closed(monkeypatch):
    monkeypatch.setattr(live, "IDLE_SECONDS", 0.05)

    async def main():
        ws = Socket(make_app())
        await ws.read(), await ws.read()
        assert (await ws.read())["type"] == "websocket.close"
        await asyncio.wait_for(ws.task, 5)
    asyncio.run(main())
