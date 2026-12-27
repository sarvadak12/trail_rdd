"""
RoadWatch REST API (accounts, reports, road history) — mounted at /api by app.py.

Written with Starlette (the framework FastAPI is built on) so it can be tested
without loading the YOLO model. Every response is JSON.

Auth (see auth.py):
  POST /api/auth/register              -> account created unverified, verification email sent (no token)
  POST /api/auth/verify-email          -> {email, code} or {token} (the emailed link)
  POST /api/auth/verify-email/resend   -> {email}
  POST /api/auth/login                 -> {email, password}; emails a 6-digit code, returns {challenge_id}
  POST /api/auth/login/verify          -> {challenge_id, code}; returns {token, user}  (the only way to get a token)
  POST /api/auth/login/resend          -> {challenge_id}
  POST /api/auth/logout                -> ends the session on the server
Send the token as  Authorization: Bearer <token>

Stored photos are served from /uploads/... only with a signed, expiring link (absolute() adds it), and the API
only hands those links out for reports the viewer is allowed to see.
"""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import logging
import os
import time
import uuid
from urllib.parse import urlencode

from PIL import Image, ImageOps
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route

import auth
import db
import deterioration
import osm_match
import pg
from scoring import assess

log = logging.getLogger("roadwatch.api")

# Photos live here for good, so in production this must be a persistent disk (see check_settings below).
UPLOAD_DIR = os.getenv("ROADWATCH_UPLOADS") or os.path.join(db.HERE, "uploads")
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_IMAGE_SIDE = 2560


def ok(data, status: int = 200) -> JSONResponse:
    return JSONResponse(data, status_code=status)


def fail(message: str, status: int = 400, code: str | None = None, extra: dict | None = None) -> JSONResponse:
    body = {"detail": message}
    if code:
        body["code"] = code
    if extra:
        body.update(extra)
    headers = {"Retry-After": str(int(extra["retry_after"]))} if extra and extra.get("retry_after") else None
    return JSONResponse(body, status_code=status, headers=headers)


def _bearer(request: Request) -> str | None:
    header = request.headers.get("authorization", "")
    return header[7:].strip() if header.lower().startswith("bearer ") else None


# The database is on the network, so every call to it runs in a worker thread (run_in_threadpool):
# one slow query must not hold up everyone else's requests.

async def current_session(request: Request) -> dict | None:
    """{"uid", "sid"} for a live session (created only after a correct sign-in code), else None."""
    token = _bearer(request)
    return await run_in_threadpool(db.read_session, token) if token else None


async def current_user(request: Request) -> dict | None:
    session = await current_session(request)
    return await run_in_threadpool(db.get_user, session["uid"]) if session else None


# ── signed photo links ─────────────────────────────────────────────────────
# A link is valid for 6–12 hours: the expiry is rounded up to a 6-hour step, so the same photo keeps the same
# URL for a while (browser caching) while a copied link still stops working.
IMAGE_LINK_STEP = 6 * 3600


def _image_sig(path: str, exp: int) -> str:
    return hmac.new(db._secret(), f"img:{path}:{exp}".encode(), hashlib.sha256).hexdigest()[:32]


def sign_image_path(path: str) -> str:
    exp = (int(time.time()) // IMAGE_LINK_STEP + 2) * IMAGE_LINK_STEP
    return f"{path}?{urlencode({'exp': exp, 'sig': _image_sig(path, exp)})}"


def absolute(request: Request, path: str | None) -> str | None:
    """Stored image paths are relative (/uploads/...); hand out full, signed URLs."""
    if not path or path.startswith("http"):
        return path
    if path.startswith("/uploads/"):
        path = sign_image_path(path)
    return str(request.base_url).rstrip("/") + path


def with_urls(request: Request, report: dict) -> dict:
    report["image_url"] = absolute(request, report.get("image_url"))
    report["annotated_image_url"] = absolute(request, report.get("annotated_image_url"))
    return report


def guarded(handler):
    """Turn DBError / bad input into clean JSON errors."""
    async def wrapper(request: Request):
        try:
            return await handler(request)
        except db.DBError as exc:
            return fail(str(exc), exc.status, getattr(exc, "code", None), getattr(exc, "extra", None))
        except (ValueError, json.JSONDecodeError) as exc:
            return fail(f"Invalid request: {exc}", 400)
    return wrapper


async def body_json(request: Request) -> dict:
    try:
        data = await request.json()
    except Exception:
        raise db.DBError("Send a JSON body.")
    if not isinstance(data, dict):
        raise db.DBError("Send a JSON object.")
    return data


# ── auth ────────────────────────────────────────────────────────────────────

@guarded
async def register(request: Request):
    """Creates an UNVERIFIED account and emails a verification code + link. No token is issued here."""
    data = await body_json(request)
    result = await run_in_threadpool(auth.register, data.get("email"), data.get("password"), data.get("full_name"))
    return ok(result, 201)


@guarded
async def verify_email(request: Request):
    data = await body_json(request)
    return ok(await run_in_threadpool(auth.verify_email, data.get("email"), data.get("code"), data.get("token")))


@guarded
async def resend_verification(request: Request):
    data = await body_json(request)
    return ok(await run_in_threadpool(auth.resend_verification, data.get("email")))


@guarded
async def login(request: Request):
    """Step 1: email + password. Emails a sign-in code and returns a challenge id (not a session)."""
    data = await body_json(request)
    return ok(await run_in_threadpool(auth.start_login, data.get("email"), data.get("password")))


@guarded
async def login_verify(request: Request):
    """Step 2: challenge id + code. The only place a session token is created."""
    data = await body_json(request)
    return ok(await run_in_threadpool(auth.verify_login, data.get("challenge_id"), data.get("code"),
                                      request.headers.get("user-agent")))


@guarded
async def login_resend(request: Request):
    data = await body_json(request)
    return ok(await run_in_threadpool(auth.resend_login, data.get("challenge_id")))


@guarded
async def logout(request: Request):
    session = await current_session(request)
    if session:
        await run_in_threadpool(db.revoke_session, session["sid"])
    return ok({"ok": True})


@guarded
async def me(request: Request):
    user = await current_user(request)
    if not user:
        return fail("Not signed in.", 401)
    if request.method == "PATCH":
        data = await body_json(request)
        name = data.get("full_name")
        user = await run_in_threadpool(db.update_user, user["id"],
                                       db.validate_full_name(name) if name is not None else None,
                                       data.get("avatar_url"))
    return ok({**user, **await run_in_threadpool(db.user_stats, user["id"])})


@guarded
async def password(request: Request):
    session = await current_session(request)
    if not session:
        return fail("Not signed in.", 401)
    data = await body_json(request)
    await run_in_threadpool(db.change_password, session["uid"], data.get("current_password"), data.get("new_password"),
                            session["sid"])
    return ok({"ok": True})


# ── reports ────────────────────────────────────────────────────────────────

def _store_image(raw: bytes, report_id: str) -> str:
    if len(raw) > MAX_IMAGE_BYTES * 3:
        raise db.DBError("Image is too large (limit about 24 MB before compression).", 413)
    try:
        img = Image.open(io.BytesIO(raw))
        img = ImageOps.exif_transpose(img).convert("RGB")
    except Exception:
        raise db.DBError("The uploaded file is not a readable image.")
    img.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
    folder = os.path.join(UPLOAD_DIR, "reports")
    os.makedirs(folder, exist_ok=True)
    name = f"{report_id}.jpg"
    # Written completely (and flushed to disk) under a temporary name first: a crash never leaves half a photo.
    partial = os.path.join(folder, f".{name}.{uuid.uuid4().hex}.part")
    try:
        with open(partial, "wb") as f:
            img.save(f, "JPEG", quality=85)
            f.flush()
            os.fsync(f.fileno())
        os.replace(partial, os.path.join(folder, name))
    except OSError as exc:
        if os.path.exists(partial):
            os.remove(partial)
        log.error("Could not store a photo in %s: %s", folder, exc)
        raise db.DBError("The photo could not be stored. Please try again in a moment.", 503, code="storage_failed")
    return f"/uploads/reports/{name}"


def _upload_file(path: str | None) -> str | None:
    """Absolute file path for a stored "/uploads/..." path, or None if it points outside the upload folder."""
    if not path or not path.startswith("/uploads/"):
        return None
    root = os.path.realpath(UPLOAD_DIR)
    target = os.path.realpath(os.path.join(root, path[len("/uploads/"):].split("?", 1)[0].replace("/", os.sep)))
    return target if target.startswith(root + os.sep) else None


def _remove_upload(path: str | None) -> None:
    target = _upload_file(path)
    if target and os.path.isfile(target):
        try:
            os.remove(target)
        except OSError:
            pass


def voter_key(request: Request, viewer: dict | None) -> str | None:
    """Signed-in users vote as themselves; visitors by a random device id the browser keeps."""
    if viewer:
        return f"u:{viewer['id']}"
    device = (request.headers.get("x-roadwatch-device") or "").strip()
    return f"d:{device[:64]}" if len(device) >= 16 else None


def _flag(value) -> bool:
    return str(value).lower() in ("1", "true", "yes")


@guarded
async def reports(request: Request):
    viewer = await current_user(request)

    if request.method == "GET":
        q = request.query_params
        filters = {k: q.get(k) for k in ("quality_category", "status", "road_area_id", "search",
                                          "damage_type", "page", "limit", "sort", "order")}
        filters["has_location"] = _flag(q.get("has_location"))
        filters["mine"] = _flag(q.get("mine"))
        filters["voter"] = voter_key(request, viewer)
        items, total = await run_in_threadpool(db.list_reports, viewer, filters)
        return ok({"items": [with_urls(request, r) for r in items], "total": total})

    # POST: multipart form with a "data" JSON field and an optional "image" file.
    form = await request.form()
    try:
        data = json.loads(form.get("data") or "{}")
    except json.JSONDecodeError:
        raise db.DBError("The 'data' field must be JSON.")
    if not isinstance(data, dict):
        raise db.DBError("The 'data' field must be a JSON object.")

    kind = data.get("kind", "manual")
    scored = None
    if kind == "analysis":
        if not viewer:
            return fail("Sign in to save this report to Road History.", 401)
        dets = data.get("detections") if isinstance(data.get("detections"), list) else []
        clean = []
        for d in dets:
            if not isinstance(d, dict):
                continue
            name = d.get("class_name") or d.get("damage_type") or d.get("type")
            if not name:
                continue
            item = {"class_name": str(name), "confidence": float(d.get("confidence") or 0),
                    "affected_area_ratio": float(d.get("affected_area_ratio") or 0),
                    "bbox": d.get("bbox")}
            poly = d.get("polygon")
            if isinstance(poly, list) and len(poly) >= 3 and all(
                    isinstance(p, (list, tuple)) and len(p) == 2 and all(isinstance(v, (int, float)) for v in p) for p in poly):
                item["polygon"] = [[float(x), float(y)] for x, y in poly[:200]]   # for the damaged-area coverage
            clean.append(item)
        data["detections"] = clean
        # Score is recomputed here from the detections, so it always follows scoring.py.
        scored = assess(clean)

    rid = str(data.get("id") or db.new_id())
    data["id"] = rid
    uid = (viewer or {}).get("id")

    # Ownership first, before anything is written: an existing id that belongs to someone else is refused
    # (otherwise their stored photo could be overwritten), and a retry of one's own save returns the saved report.
    exists, owner = await run_in_threadpool(db.report_owner, rid)
    if exists:
        if owner != uid:
            return fail("A report with this id already exists.", 409, "id_taken")
        return ok(with_urls(request, await run_in_threadpool(db.get_report, rid, viewer)), 201)

    raw = b""
    upload = form.get("image")
    if upload is not None and hasattr(upload, "read"):
        raw = await upload.read()
    if raw and not db._text(data.get("image_hash")):
        data["image_hash"] = hashlib.sha256(raw).hexdigest()
    if uid:
        dup = await run_in_threadpool(db.find_duplicate_report, uid, db._text(data.get("image_hash")))
        if dup:
            return fail("You have already saved a report for this photo.", 409, "duplicate_report",
                        {"existing_report_id": dup})
    image_path = await run_in_threadpool(_store_image, raw, rid) if raw else None

    # Road + address are resolved on the server (OSM road-segment match, then address lookup, then the
    # name the app sent). Done before the database write so slow lookups never hold the database lock.
    resolved = None
    lat, lng = db._num(data.get("latitude")), db._num(data.get("longitude"))
    if db.valid_coords(lat, lng):
        hints = {k: data[k] for k in ("road", "road_name_source", "locality", "city", "district", "state",
                                       "postcode", "full_address", "location") if k in data}
        resolved = await run_in_threadpool(osm_match.resolve_location, lat, lng, hints)

    try:
        rid = await run_in_threadpool(db.save_report, data, viewer, image_path, scored, resolved)
    except Exception:
        _remove_upload(image_path)      # the database write failed: do not leave an orphaned photo behind
        raise
    return ok(with_urls(request, await run_in_threadpool(db.get_report, rid, viewer)), 201)


@guarded
async def report_detail(request: Request):
    viewer = await current_user(request)
    rid = request.path_params["report_id"]
    if request.method == "DELETE":
        _remove_upload(await run_in_threadpool(db.delete_report, rid, viewer))
        return ok({"ok": True})
    if request.method == "PATCH":
        changes = await body_json(request)
        return ok(with_urls(request, await run_in_threadpool(db.update_report, rid, viewer, changes)))
    return ok(with_urls(request, await run_in_threadpool(db.get_report, rid, viewer, voter_key(request, viewer))))


@guarded
async def report_vote(request: Request):
    viewer = await current_user(request)
    body = await body_json(request)
    votes = await run_in_threadpool(db.vote_report, request.path_params["report_id"], viewer,
                                    voter_key(request, viewer), body.get("value"))
    return ok(votes)


@guarded
async def deterioration_view(request: Request):
    """Every road segment with its report history, trend and forecast (see deterioration.py)."""
    viewer = await current_user(request)
    return ok({"segments": await run_in_threadpool(deterioration.segments, viewer, lambda p: absolute(request, p)),
               "repair_line": deterioration.REPAIR_LINE})


@guarded
async def detections(request: Request):
    q = request.query_params
    filters = {"damage_type": q.get("damage_type"), "severity": q.get("severity"), "limit": q.get("limit")}
    return ok(await run_in_threadpool(db.list_detections, await current_user(request), filters))


# ── road patches ───────────────────────────────────────────────────────────

@guarded
async def areas(request: Request):
    q = request.query_params
    items = await run_in_threadpool(db.list_areas, _flag(q.get("with_reports")), int(q.get("limit") or 200))
    viewer = await current_user(request)
    if not viewer or viewer.get("role") != "admin":
        for a in items:
            a.pop("renamed_by", None)          # internal user id: admins only
    return ok(items)


async def require_admin(request: Request) -> dict:
    """Server-side admin check (hiding a button in React is not security)."""
    viewer = await current_user(request)
    if not viewer:
        raise db.DBError("Sign in first.", 401)
    if viewer.get("role") != "admin":
        raise db.DBError("Admins only.", 403)
    return viewer


@guarded
async def area_detail(request: Request):
    aid = request.path_params["area_id"]
    if request.method == "PATCH":
        # Admin rename: {"road_name": "..."} (locks the name), optional "city", or {"name_locked": false} to unlock.
        viewer = await require_admin(request)
        body = await body_json(request)
        locked = body.get("name_locked")
        return ok(await run_in_threadpool(db.rename_area, aid, viewer, body.get("road_name"), body.get("city"),
                                          None if locked is None else bool(locked)))
    return ok({**await run_in_threadpool(db.get_area, aid),
               "history": await run_in_threadpool(db.area_history, aid)})


@guarded
async def area_rematch(request: Request):
    """Admin: run the OpenStreetMap road match again for a patch (a locked name is kept)."""
    viewer = await require_admin(request)
    return ok(await run_in_threadpool(db.rematch_area, request.path_params["area_id"], viewer))


# ── misc ───────────────────────────────────────────────────────────────────

@guarded
async def notifications(request: Request):
    return ok(await run_in_threadpool(db.list_notifications, await current_user(request)))


@guarded
async def users(request: Request):
    viewer = await current_user(request)
    if not viewer or viewer.get("role") != "admin":
        return fail("Admins only.", 403)
    return ok(await run_in_threadpool(db.list_users))


async def serve_upload(scope, receive, send):
    """ASGI app mounted at /uploads by app.py: serves a stored photo only with a valid, unexpired signature."""
    request = Request(scope, receive)
    if request.method not in ("GET", "HEAD"):
        await Response(status_code=405)(scope, receive, send)
        return
    # Starlette versions differ on whether a mounted app sees the full path or the part after the mount point.
    raw_path, root = scope.get("path") or "", scope.get("root_path") or ""
    rel = raw_path[len(root):] if root and raw_path.startswith(root) else raw_path
    path = "/uploads" + rel
    q = request.query_params
    try:
        exp = int(q.get("exp") or 0)
    except ValueError:
        exp = 0
    sig = q.get("sig") or ""
    valid = exp > time.time() and hmac.compare_digest(sig, _image_sig(path, exp))
    target = _upload_file(path) if valid else None
    if not target or not os.path.isfile(target):
        await JSONResponse({"detail": "Not found."}, status_code=404)(scope, receive, send)
        return
    response = FileResponse(target, headers={"Cache-Control": "private, max-age=3600",
                                             "X-Content-Type-Options": "nosniff"})
    await response(scope, receive, send)


routes = [
    Route("/auth/register", register, methods=["POST"]),
    Route("/auth/verify-email", verify_email, methods=["POST"]),
    Route("/auth/verify-email/resend", resend_verification, methods=["POST"]),
    Route("/auth/login", login, methods=["POST"]),
    Route("/auth/login/verify", login_verify, methods=["POST"]),
    Route("/auth/login/resend", login_resend, methods=["POST"]),
    Route("/auth/logout", logout, methods=["POST"]),
    Route("/auth/me", me, methods=["GET", "PATCH"]),
    Route("/auth/password", password, methods=["POST"]),
    Route("/reports", reports, methods=["GET", "POST"]),
    Route("/reports/{report_id}", report_detail, methods=["GET", "PATCH", "DELETE"]),
    Route("/reports/{report_id}/vote", report_vote, methods=["POST"]),
    Route("/detections", detections, methods=["GET"]),
    Route("/deterioration", deterioration_view, methods=["GET"]),
    Route("/road-areas", areas, methods=["GET"]),
    Route("/road-areas/{area_id}", area_detail, methods=["GET", "PATCH"]),
    Route("/road-areas/{area_id}/rematch", area_rematch, methods=["POST"]),
    Route("/notifications", notifications, methods=["GET"]),
    Route("/users", users, methods=["GET"]),
]


def check_settings() -> None:
    """Production must not start with settings that would lose photos or sign everyone out later."""
    if not pg.is_production():
        return
    missing = [name for name, why in (("ROADWATCH_SECRET", "signs sessions, codes and photo links"),
                                      ("ROADWATCH_UPLOADS", "persistent folder for photos"))
               if not (os.getenv(name) or "").strip()]
    if missing:
        raise pg.ConfigError(f"ROADWATCH_ENV=production also needs: {', '.join(missing)}. See backend/.env.example.")


check_settings()
db.check_ready()          # schema only checked here; it is changed only by: python db.py migrate
os.makedirs(UPLOAD_DIR, exist_ok=True)
api_app = Starlette(routes=routes)
