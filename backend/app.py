"""
RoadWatch inference backend — FastAPI + YOLO (best.pt)

Run:
    pip install -r requirements.txt
    python app.py

Optional environment variables:
    ROADWATCH_MODEL      detection weights     (default best.pt)
    ROADWATCH_SEG_MODEL  segmentation weights  (default rfdetr_seg.pth if present and the rfdetr
                         package is installed, otherwise seg.pt; a .pth file means RF-DETR)
    ROADWATCH_SEG_EXTRA_CONF  min confidence for outlines that match no detection (default 0.5)
    ROADWATCH_CONF   confidence cut-off  (default 0.25)
    ROADWATCH_IOU    NMS IoU threshold   (default 0.5)
    ROADWATCH_SEG_CONF  confidence cut-off for the segmentation model (default 0.15;
                        its outlines are only kept where they overlap a detection)
    ROADWATCH_IMGSZ  inference size in pixels (default 640; try 960 or 1280 for close-ups)
    ROADWATCH_AUGMENT  1 = test-time augmentation (flips/scales, slower, often finds more)
    ROADWATCH_LIVE_IMGSZ  inference size for live camera frames (default 480: faster; photos use ROADWATCH_IMGSZ)

Accounts, email verification and sign-in codes: see .env.example (copy it to backend/.env).

Frontend env: VITE_API_BASE_URL=http://localhost:8000
"""

import envfile
ENV_LOADED = envfile.load()   # backend/.env -> environment (real env vars win). Must run before db/api import.

from fastapi import FastAPI, File, UploadFile, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from ultralytics import YOLO
from PIL import Image, ImageOps
import asyncio, io, logging, os, time
from collections import defaultdict, deque
from starlette.concurrency import run_in_threadpool

from scoring import assess, canonical, detection_severity, SCORING_VERSION
from segmentation import attach, box_from_polygon, polygon_area, simplify
from rfdetr_seg import CLASS_NAMES as RFDETR_CLASSES
CLASS_IDS = {n: i for i, n in enumerate(RFDETR_CLASSES)}
import live
from api import api_app, serve_upload   # accounts, reports, road history (PostgreSQL)

logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(message)s")
log = logging.getLogger("roadwatch")

# Where sign-in codes and verification emails go (no secrets are printed). Shown once at start-up so a
# missing backend/.env, a missing SMTP host or the development "file" outbox is obvious in the terminal.
import mailer
AUTH_FLOW = "email-otp-v1"     # also in GET / : lets you confirm this backend version is the one running
log.info("RoadWatch accounts: email verification + emailed sign-in codes (%s).", AUTH_FLOW)
for _level, _line in mailer.startup_report(ENV_LOADED):
    (log.warning if _level == "warning" else log.info)(_line)

MODEL_PATH = os.getenv("ROADWATCH_MODEL", "best.pt")
# Optional YOLO segmentation model: adds each defect's outline and measures its real area.
def _default_seg():
    if os.path.exists("rfdetr_seg.pth"):
        return "rfdetr_seg.pth"
    return "seg.pt" if os.path.exists("seg.pt") else None
SEG_MODEL_PATH = os.getenv("ROADWATCH_SEG_MODEL") or _default_seg()
# The detector decides what is damage; segmentation adds the outline. An outline that overlaps no
# detection is only shown when the segmentation model is at least this confident on its own.
SEG_EXTRA_CONF = float(os.getenv("ROADWATCH_SEG_EXTRA_CONF", "0.5"))  # mask with no YOLO box: needs this confidence
# Detections below this confidence are ignored. 0.25 is the Ultralytics default;
# tune it with the F1-confidence curve (F1_curve.png) from your training run.
# 0.10 (the old value) let through many false positives that dragged scores down.
CONF_THRESHOLD = float(os.getenv("ROADWATCH_CONF", "0.25"))
IOU_THRESHOLD = float(os.getenv("ROADWATCH_IOU", "0.5"))
# The segmentation model is weaker (mask mAP50 ~0.29), so it gets a lower cut-off; its outlines
# only attach to detections that overlap them, so this lets more real outlines through safely.
# RF-DETR (mask mAP50 0.475) is stronger and its scores run lower than YOLO's, so it gets its own default.
_SEG_IS_RFDETR = bool(SEG_MODEL_PATH and SEG_MODEL_PATH.endswith(".pth"))
# 0.4 = best-F1 confidence for rfdetr-model-v2 on the validation split.
SEG_CONF = float(os.getenv("ROADWATCH_SEG_CONF", "0.4" if _SEG_IS_RFDETR else "0.15"))
# With RF-DETR Seg loaded, it alone gives each defect its box AND its mask, so every box has
# exactly its own outline (no mixing of two models). Set ROADWATCH_SEG_ONLY=0 for the old
# YOLO-boxes + RF-DETR-outlines behaviour.
SEG_ONLY = os.getenv("ROADWATCH_SEG_ONLY", "0").strip().lower() not in {"0", "false", "no"}
# Default with both models: YOLOv8 detects (boxes), RF-DETR segments (masks), and pairing.py makes
# sure every box has a mask inside it and every mask has a box around it.
# RF-DETR runs at this lower threshold to find a mask for each YOLO box; a mask with no YOLO box
# becomes its own defect only when RF-DETR is at least SEG_EXTRA_CONF sure (default 0.5).
PAIR_SEG_CONF = float(os.getenv("ROADWATCH_PAIR_SEG_CONF", "0.15"))
CROP_SEG_CONF = float(os.getenv("ROADWATCH_CROP_SEG_CONF", "0.10"))
CROP_DET_CONF = float(os.getenv("ROADWATCH_CROP_DET_CONF", "0.05"))
# "Other corruption" is the least precise class (test AP50 0.27), so it needs more confidence.
OTHER_MIN_CONF = float(os.getenv("ROADWATCH_OTHER_MIN_CONF", "0.40"))
# Non-road filter: a standard COCO YOLOv8 model finds vehicles and people; damage found mostly on
# them (a truck body, a person) is dropped. Downloaded by ultralytics on first use; set to "" to switch off.
OBJECT_MODEL_PATH = os.getenv("ROADWATCH_OBJECT_MODEL", "yolov8n.pt")
OBJECT_CLASSES = {0, 1, 2, 3, 5, 7}   # person, bicycle, car, motorcycle, bus, truck
_object_model = None


def _non_road_objects(pil):
    """Pixel boxes of vehicles / people in the photo (empty if the object model is unavailable)."""
    global _object_model
    if not OBJECT_MODEL_PATH:
        return []
    if _object_model is None:
        try:
            _object_model = YOLO(OBJECT_MODEL_PATH)
        except Exception as exc:
            log.warning("Object model %s unavailable (%s); non-road filter off.", OBJECT_MODEL_PATH, exc)
            _object_model = False
    if _object_model is False:
        return []
    r = _object_model.predict(source=pil, conf=0.35, imgsz=640, verbose=False)[0]
    return [b.xyxy[0].tolist() for b in r.boxes if int(b.cls[0]) in OBJECT_CLASSES]


def _min_conf(name):
    return OTHER_MIN_CONF if canonical(name) == "other_corruption" else 0.0
IMGSZ = int(os.getenv("ROADWATCH_IMGSZ", "640"))
AUGMENT = os.getenv("ROADWATCH_AUGMENT", "0").strip().lower() in {"1", "true", "yes"}

app = FastAPI(title="RoadWatch Inference API")
# Comma-separated list of website addresses allowed to call the API, e.g.
# ROADWATCH_CORS_ORIGINS=https://roadwatch.vercel.app . Default "*" (any site) is for development.
CORS_ORIGINS = [o.strip() for o in os.getenv("ROADWATCH_CORS_ORIGINS", "*").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS or ["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Database API (/api/...) and stored photos (/uploads/...)
app.mount("/api", api_app)
# Photos are served only through signed, expiring links handed out by the API (see api.serve_upload).
app.mount("/uploads", serve_upload, name="uploads")

log.info("Loading YOLO model from %s …", MODEL_PATH)
try:
    model = YOLO(MODEL_PATH)
    log.info("Model loaded. Classes: %s", list(model.names.values()))
except Exception as exc:
    log.error("Failed to load model: %s", exc)
    raise

seg_model = None
if SEG_MODEL_PATH and _SEG_IS_RFDETR:
    try:
        from rfdetr_seg import RFDETRSegmenter
        seg_model = RFDETRSegmenter(SEG_MODEL_PATH)
        log.info("RF-DETR segmentation model loaded from %s.", SEG_MODEL_PATH)
    except Exception as exc:
        log.warning("RF-DETR model %s could not be loaded (%s). Install it with: pip install rfdetr", SEG_MODEL_PATH, exc)
        seg_model = None
        if os.path.exists("seg.pt") and not os.getenv("ROADWATCH_SEG_MODEL"):
            SEG_MODEL_PATH, _SEG_IS_RFDETR, SEG_CONF = "seg.pt", False, float(os.getenv("ROADWATCH_SEG_CONF", "0.15"))
            log.info("Falling back to seg.pt for outlines.")
if SEG_MODEL_PATH and not _SEG_IS_RFDETR:
    try:
        seg_model = YOLO(SEG_MODEL_PATH)
        log.info("Segmentation model loaded from %s. Classes: %s", SEG_MODEL_PATH, list(seg_model.names.values()))
    except Exception as exc:
        log.warning("Segmentation model %s could not be loaded (%s); continuing with boxes only.", SEG_MODEL_PATH, exc)
        seg_model = None


def _polygons(result):
    """Normalised outlines from a YOLO segmentation result (empty when it has no masks)."""
    masks = getattr(result, "masks", None)
    if masks is None:
        return []
    return [simplify(p.tolist() if hasattr(p, "tolist") else p) for p in masks.xyn]

def _yolo_boxes(img, conf, dx=0.0, dy=0.0):
    """YOLOv8 boxes as {"xyxy" (pixels in the full image), "class_name", "confidence", "class_id"}."""
    r = model.predict(source=img, conf=conf, iou=IOU_THRESHOLD, imgsz=IMGSZ, augment=AUGMENT, verbose=False)[0]
    out = []
    for box in r.boxes:
        x1, y1, x2, y2 = box.xyxy[0].tolist()
        cid = int(box.cls[0])
        out.append({"xyxy": [x1 + dx, y1 + dy, x2 + dx, y2 + dy], "class_name": model.names[cid],
                    "class_id": cid, "confidence": round(float(box.conf[0]), 4)})
    return out


def _paired_detections(pil, W, H):
    """YOLOv8 boxes + RF-DETR masks, paired so every defect has both (see pairing.py)."""
    import numpy as np
    from pairing import pad_box, pair

    from pairing import drop_on_objects

    rgb = np.asarray(pil)
    boxes = [b for b in _yolo_boxes(pil, CONF_THRESHOLD) if b["confidence"] >= _min_conf(b["class_name"])]
    masks = seg_model.predict(pil, threshold=PAIR_SEG_CONF, return_masks=True)
    objects = _non_road_objects(pil)
    boxes, n1 = drop_on_objects(boxes, objects, "xyxy")
    masks, n2 = drop_on_objects(masks, objects, "xyxy")
    if n1 or n2:
        log.info("Non-road filter: %d vehicle/person boxes, dropped %d boxes and %d masks on them", len(objects), n1, n2)

    def seg_on_crop(box):
        x1, y1, x2, y2 = pad_box(box, W, H)
        if x2 - x1 < 8 or y2 - y1 < 8:
            return []
        out = []
        for m in seg_model.predict(pil.crop((x1, y1, x2, y2)), threshold=CROP_SEG_CONF, return_masks=True):
            full = np.zeros((H, W), bool)
            full[y1:y2, x1:x2] = m["mask"][: y2 - y1, : x2 - x1]
            out.append(full)
        return out

    def det_on_crop(box):
        x1, y1, x2, y2 = pad_box(box, W, H, pad=0.3)
        if x2 - x1 < 8 or y2 - y1 < 8:
            return []
        return _yolo_boxes(pil.crop((x1, y1, x2, y2)), CROP_DET_CONF, x1, y1)

    defects = pair(rgb, boxes, masks, seg_on_crop, det_on_crop, extra_conf=SEG_EXTRA_CONF)
    defects = [d for d in defects if d["confidence"] >= _min_conf(d["class_name"])]
    detections = []
    for d in defects:
        x1, y1, x2, y2 = d["xyxy"]
        x1, x2 = max(0.0, x1), min(float(W), x2)
        y1, y2 = max(0.0, y1), min(float(H), y2)
        bw, bh = (x2 - x1) / W, (y2 - y1) / H
        name = d["class_name"]
        detections.append({
            "bbox_area_ratio":     round(bw * bh, 4),
            "class_id":            d.get("class_id", CLASS_IDS.get(name, 0)),
            "class_name":          name,
            "confidence":          d["confidence"],
            "affected_area_ratio": round(bw * bh, 4),
            "bbox":                [round(v, 4) for v in ((x1 + x2) / 2 / W, (y1 + y2) / 2 / H, bw, bh)],
            "bbox_pixel":          [round(v, 1) for v in (x1, y1, x2, y2)],
            "polygon":             d["polygon"],
            "box_source":          d["box_source"],
            "mask_source":         d["mask_source"],
            "merged_count":        d.get("merged_count", 1),
        })
    log.info("Paired: %d YOLO boxes, %d RF-DETR masks -> %d defects (each with box + mask); sources %s",
             len(boxes), len(masks), len(detections),
             sorted({(d["box_source"], d["mask_source"]) for d in detections}))
    return detections

PIPELINE_VERSION = "2026-12-11b (merge + vehicle filter in every mode)"


def _post_process(detections, pil, W, H):
    """Applied in EVERY mode, right before scoring:
       1. 'other corruption' needs OTHER_MIN_CONF,
       2. damage lying mostly on a vehicle / person is dropped,
       3. overlapping or nested defects are merged into one (pairing.merge_overlapping)."""
    import numpy as np
    import cv2
    from pairing import drop_on_objects, merge_overlapping
    from rfdetr_seg import mask_to_polygon

    dets = [d for d in detections if d["confidence"] >= _min_conf(d["class_name"])]
    objects = _non_road_objects(pil)
    for d in dets:
        d["xyxy"] = list(d["bbox_pixel"])
    dets, dropped = drop_on_objects(dets, objects, "xyxy")
    if not dets:
        return []
    items = []
    for d in dets:
        m = np.zeros((H, W), np.uint8)
        if d.get("polygon"):
            pts = np.array([[x * W, y * H] for x, y in d["polygon"]], np.int32)
            cv2.fillPoly(m, [pts], 1)
        if not m.any():
            x1, y1, x2, y2 = [int(round(v)) for v in d["xyxy"]]
            m[max(0, y1):max(0, y2), max(0, x1):max(0, x2)] = 1
        items.append({**d, "mask": m.astype(bool), "box_source": d.get("box_source", "model"),
                      "mask_source": d.get("mask_source", "model")})
    merged = merge_overlapping(items, W, H)
    out = []
    for d in merged:
        mask = d.pop("mask")
        x1, y1, x2, y2 = d.pop("xyxy")
        bw, bh = (x2 - x1) / W, (y2 - y1) / H
        poly = mask_to_polygon(mask) or d.get("polygon")
        d.update({
            "bbox": [round(v, 4) for v in ((x1 + x2) / 2 / W, (y1 + y2) / 2 / H, bw, bh)],
            "bbox_pixel": [round(v, 1) for v in (x1, y1, x2, y2)],
            "bbox_area_ratio": round(bw * bh, 4),
            "affected_area_ratio": round(bw * bh, 4),
            "polygon": poly,
        })
        out.append(d)
    log.info("Post-process: %d -> %d defects (%d on vehicles/people dropped, merged overlaps)",
             len(detections), len(out), dropped)
    return out

# Scoring (quality score, category, severity) lives in scoring.py.

# ── endpoints ───────────────────────────────────────────────────────────────

@app.get("/")
def health():
    return {
        "status": "ok",
        "auth_flow": AUTH_FLOW,
        "model": MODEL_PATH,
        "classes": list(model.names.values()),
        "conf_threshold": CONF_THRESHOLD,
        "seg_conf_threshold": SEG_CONF,
        "imgsz": IMGSZ,
        "augment": AUGMENT,
        "scoring_version": SCORING_VERSION,
        "pipeline_version": PIPELINE_VERSION,
        "object_filter": OBJECT_MODEL_PATH or None,
        "segmentation_model": SEG_MODEL_PATH if seg_model is not None else None,
        "seg_only": bool(SEG_ONLY and seg_model is not None and _SEG_IS_RFDETR),
        "mode": ("rfdetr_only" if SEG_ONLY else "yolo_boxes+rfdetr_masks (paired)") if (seg_model is not None and _SEG_IS_RFDETR) else "yolo_only",
    }

# ── Serving many users ───────────────────────────────────────────────────────
# Inference is CPU-heavy and blocking. It runs in a worker thread so the server keeps answering
# other requests (map, reports, login) meanwhile, and at most INFER_CONCURRENCY photos are analysed
# at once per process; the rest wait their turn instead of overloading the CPU.
INFER_CONCURRENCY = max(1, int(os.getenv("ROADWATCH_INFER_CONCURRENCY", "1")))
INFER_QUEUE_TIMEOUT = float(os.getenv("ROADWATCH_INFER_QUEUE_TIMEOUT", "60"))   # seconds a request may wait
MAX_UPLOAD_MB = float(os.getenv("ROADWATCH_MAX_UPLOAD_MB", "15"))
_gate = live.Gate(INFER_CONCURRENCY)      # photos go before live camera frames

# Fair use: each address may ask for this many analyses per minute (per server process), so one
# client looping requests cannot fill the queue for everyone. 0 switches the limit off.
PREDICT_PER_MINUTE = int(os.getenv("ROADWATCH_PREDICT_PER_MINUTE", "90"))
_recent_predicts = defaultdict(deque)


def _rate_limited(client: str) -> bool:
    if PREDICT_PER_MINUTE <= 0:
        return False
    now = time.monotonic()
    times = _recent_predicts[client]
    while times and now - times[0] > 60:
        times.popleft()
    if len(times) >= PREDICT_PER_MINUTE:
        return True
    times.append(now)
    if len(_recent_predicts) > 10000:   # forget idle clients so memory stays small
        for key in [k for k, v in _recent_predicts.items() if not v or now - v[-1] > 60]:
            _recent_predicts.pop(key, None)
    return False


@app.post("/predict")
async def predict(request: Request, image: UploadFile = File(...)):
    log.info("Received image: %s  size=%s", image.filename, image.size)
    client = request.client.host if request.client else "unknown"
    if _rate_limited(client):
        raise HTTPException(status_code=429, detail="Too many analyses from this device. Please wait a minute and try again.")
    raw = await image.read()
    if len(raw) > MAX_UPLOAD_MB * 1024 * 1024:
        raise HTTPException(status_code=413, detail=f"Image is larger than {MAX_UPLOAD_MB:g} MB.")
    try:
        async with _gate.photo(INFER_QUEUE_TIMEOUT):
            return await run_in_threadpool(_predict_sync, raw)
    except asyncio.TimeoutError:
        raise HTTPException(status_code=503, detail="The server is busy analysing other photos. Please try again in a minute.")


# ── Live camera (WebSocket /ws/detect, see live.py) ─────────────────────────
LIVE_IMGSZ = int(os.getenv("ROADWATCH_LIVE_IMGSZ", "480"))


def _detect_live(pil):
    """Boxes from the same best.pt and the same confidence rules as photos, without outlines, for speed."""
    r = model.predict(source=pil, conf=CONF_THRESHOLD, iou=IOU_THRESHOLD, imgsz=LIVE_IMGSZ, verbose=False)[0]
    found = [{"box": [min(1.0, max(0.0, v)) for v in box.xyxyn[0].tolist()],
              "class_name": model.names[int(box.cls[0])], "confidence": round(float(box.conf[0]), 4)} for box in r.boxes]
    return [d for d in found if d["confidence"] >= _min_conf(d["class_name"])]


live.register(app, _detect_live, _gate, CORS_ORIGINS or ["*"])


def _predict_sync(raw: bytes):
    try:
        pil = Image.open(io.BytesIO(raw))
        pil = ImageOps.exif_transpose(pil).convert("RGB")   # respect phone rotation
    except Exception:
        raise HTTPException(status_code=400, detail="Could not decode image.")

    orig_w, orig_h = pil.size
    log.info("Running inference (conf=%.2f, imgsz=%d, augment=%s) …", CONF_THRESHOLD, IMGSZ, AUGMENT)
    # YOLO letterboxes to imgsz itself; passing the full image keeps thin cracks sharp.
    detections = []
    use_seg_only = SEG_ONLY and seg_model is not None and _SEG_IS_RFDETR
    if use_seg_only:
        # One model, one source of truth: each RF-DETR prediction is a defect with its box and mask.
        for s_ in seg_model.predict(pil, threshold=SEG_CONF):
            x1, y1, x2, y2 = s_.get("xyxy") or [
                v * (orig_w if k % 2 == 0 else orig_h) for k, v in enumerate(box_from_polygon(s_["polygon"]))]
            x1, x2 = max(0.0, x1), min(float(orig_w), x2)
            y1, y2 = max(0.0, y1), min(float(orig_h), y2)
            w, h = (x2 - x1) / orig_w, (y2 - y1) / orig_h
            xywhn = [(x1 + x2) / 2 / orig_w, (y1 + y2) / 2 / orig_h, w, h]
            name = s_["class_name"]
            detections.append({
                "bbox_area_ratio":     round(w * h, 4),
                "class_id":            CLASS_IDS.get(name, 0),
                "class_name":          name,
                "confidence":          s_["confidence"],
                "affected_area_ratio": round(w * h, 4),
                "bbox":                [round(v, 4) for v in xywhn],
                "bbox_pixel":          [round(v, 1) for v in (x1, y1, x2, y2)],
                "polygon":             s_["polygon"],
            })
        log.info("RF-DETR Seg: %d defects (box + mask from the same prediction)", len(detections))
    use_pair = (not use_seg_only) and seg_model is not None and _SEG_IS_RFDETR
    if use_pair:
        detections = _paired_detections(pil, orig_w, orig_h)
    results = [] if (use_seg_only or use_pair) else model.predict(source=pil, conf=CONF_THRESHOLD, iou=IOU_THRESHOLD,
                                                    imgsz=IMGSZ, augment=AUGMENT, verbose=False)
    r = results[0] if results else None
    own_polygons = _polygons(r) if r is not None else []   # set when the detection model is itself a segmentation model

    for box in (r.boxes if r is not None else []):
        cls_id  = int(box.cls[0])
        name    = model.names[cls_id]
        conf    = float(box.conf[0])
        xywhn   = box.xywhn[0].tolist()          # [x_c, y_c, w, h] normalised
        xyxy    = box.xyxy[0].tolist()            # pixel coords on the original image
        area    = (xywhn[2] * xywhn[3])          # fraction of image area

        detections.append({
            "bbox_area_ratio":   round(area, 4),
            "class_id":          cls_id,
            "class_name":        name,
            "confidence":        round(conf, 4),
            "affected_area_ratio": round(area, 4),
            "bbox":              [round(v, 4) for v in xywhn],   # normalised
            "bbox_pixel":        [round(v, 1) for v in xyxy],    # pixel
        })
        if len(own_polygons) == len(r.boxes):
            detections[-1]["polygon"] = own_polygons[len(detections) - 1]

    # Separate segmentation model: run it and give each detection the outline that overlaps it.
    segments = []
    if use_seg_only or use_pair:
        pass
    elif seg_model is not None and _SEG_IS_RFDETR:
        segments = seg_model.predict(pil, threshold=SEG_CONF)
    elif seg_model is not None:
        rs = seg_model.predict(source=pil, conf=SEG_CONF, iou=IOU_THRESHOLD, imgsz=IMGSZ, verbose=False)[0]
        polys = _polygons(rs)
        for k, box in enumerate(rs.boxes):
            if k >= len(polys) or len(polys[k]) < 3:
                continue
            segments.append({
                "class_name": seg_model.names[int(box.cls[0])],
                "confidence": round(float(box.conf[0]), 4),
                "polygon": polys[k],
            })
    if seg_model is not None and not (use_seg_only or use_pair):
        found = len(segments)
        extra = attach(detections, segments)
        matched = sum(1 for d in detections if d.get("polygon"))
        # Keep box and outline in step: a box with no outline is dropped, and an outline with no
        # box becomes a defect of its own with the box around its outline.
        detections = [d for d in detections if d.get("polygon")]
        for s_ in extra:
            x1, y1, x2, y2 = box_from_polygon(s_["polygon"])
            w, h = x2 - x1, y2 - y1
            detections.append({
                "bbox_area_ratio":     round(w * h, 4),
                "class_id":            CLASS_IDS.get(s_["class_name"], 0),
                "class_name":          s_["class_name"],
                "confidence":          s_["confidence"],
                "affected_area_ratio": round(w * h, 4),
                "bbox":                [round(v, 4) for v in ((x1 + x2) / 2, (y1 + y2) / 2, w, h)],
                "bbox_pixel":          [round(v, 1) for v in (x1 * orig_w, y1 * orig_h, x2 * orig_w, y2 * orig_h)],
                "polygon":             s_["polygon"],
            })
        segments = []
        log.info("Segmentation: %d outlines, %d matched a box, %d defects with box + outline",
                 found, matched, len(detections))

    detections = _post_process(detections, pil, orig_w, orig_h)

    # With an outline, the damaged area is the outline's area, not the (larger) box area.
    for d in detections:
        if d.get("polygon"):
            d["affected_area_ratio"] = round(min(polygon_area(d["polygon"]), d["bbox_area_ratio"]), 4)
    for seg in segments:
        seg["affected_area_ratio"] = round(polygon_area(seg["polygon"]), 4)
        seg["severity"] = detection_severity(seg["class_name"], seg["affected_area_ratio"])

    assessment = assess(detections)
    for d, sev in zip(detections, assessment["severities"]):
        d["severity"] = sev                      # from damage type x size, not confidence
    quality_score    = assessment["quality_score"]
    quality_category = assessment["quality_category"]

    # severity summary
    sev_counts = {"high": 0, "medium": 0, "low": 0}
    for d in detections:
        sev_counts[d["severity"]] += 1

    # damage-type summary
    type_counts: dict[str, int] = {}
    for d in detections:
        type_counts[d["class_name"]] = type_counts.get(d["class_name"], 0) + 1

    # human-readable summary
    if detections:
        # "Primary" = the defect that took the most off the score, not just the most confident one.
        worst = max(assessment["breakdown"], key=lambda b: b["deduct"])
        top = detections[worst["index"]]
        summary = (
            f"Detected {len(detections)} road defect{'s' if len(detections)>1 else ''}. "
            f"Most serious: {worst['size']} {worst['damage_type'].replace('_',' ')} "
            f"({top['severity']} severity, {top['confidence']*100:.0f}% confidence). "
            f"Road quality score: {quality_score}/100 — {quality_category}."
        )
    else:
        summary = "No road damage was detected above the confidence threshold."

    log.info(
        "Done. detections=%d  quality=%.1f  category=%s",
        len(detections), quality_score, quality_category
    )

    return {
        "detections":      detections,
        "count":           len(detections),
        "quality_score":   quality_score,
        "quality_category": quality_category,
        "quality_color":   assessment["quality_color"],
        "scoring_version": assessment["scoring_version"],
        "score_breakdown": {
            "total_deduct": assessment["total_deduct"],
            "coverage":     assessment["coverage"],
            "coverage_deduct": assessment["coverage_deduct"],
            "cap":          assessment["cap"],
            "cap_reason":   assessment["cap_reason"],
            "detections":   assessment["breakdown"],
        },
        "severity_summary": sev_counts,
        "damage_type_summary": type_counts,
        "summary":         summary,
        "recommendations": assessment["recommendations"],
        "segments":        segments,              # outlines that matched no detection box
        "pipeline_version": PIPELINE_VERSION,
        "segmentation_model": SEG_MODEL_PATH if seg_model is not None else None,
        "image_width":     orig_w,
        "image_height":    orig_h,
    }


if __name__ == "__main__":
    import uvicorn
    import socket
    host = os.getenv("ROADWATCH_HOST", "0.0.0.0")   # 0.0.0.0 = phones on the same Wi-Fi can connect
    lan_ip = "your-laptop-ip"
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.connect(("8.8.8.8", 80))
        lan_ip = s.getsockname()[0]; s.close()
    except OSError:
        pass
    print("\n  RoadWatch backend:  http://localhost:8000      (API test page: http://localhost:8000/docs)")
    if host == "0.0.0.0":
        print(f"  On your phone (same Wi-Fi), open the website at:  http://{lan_ip}:5173\n")
    uvicorn.run(app, host=host, port=8000, reload=False)
