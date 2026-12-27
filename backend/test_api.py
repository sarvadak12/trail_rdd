"""
End-to-end tests for the database API (no model needed).
Run:  cd backend && python -m pytest -q
Uses a temporary PostgreSQL database (created by conftest.py) and a temporary upload folder.
"""

import asyncio
import io
import json
import os
import sys
import tempfile
import uuid

import pytest

TMP = tempfile.mkdtemp(prefix="roadwatch_test_")
os.environ["ROADWATCH_UPLOADS"] = os.path.join(TMP, "uploads")
os.environ["ROADWATCH_SECRET"] = "test-secret"
os.environ["ROADWATCH_OSM"] = "0"          # no network in tests; OSM logic is tested with fixtures
os.environ["ROADWATCH_EMAIL_BACKEND"] = "memory"   # verification / sign-in emails are captured in mailer.OUTBOX
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PIL import Image  # noqa: E402

import mailer  # noqa: E402
from api import api_app  # noqa: E402


# ── a tiny ASGI client (so tests need no extra packages) ───────────────────

def call(method, path, *, json_body=None, form=None, files=None, token=None, query="", device=None):
    headers = [(b"host", b"testserver")]
    if device:
        headers.append((b"x-roadwatch-device", device.encode()))
    body = b""
    if token:
        headers.append((b"authorization", f"Bearer {token}".encode()))
    if json_body is not None:
        body = json.dumps(json_body).encode()
        headers.append((b"content-type", b"application/json"))
    elif form is not None or files is not None:
        boundary = uuid.uuid4().hex
        parts = []
        for k, v in (form or {}).items():
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
        for k, (fname, data, ctype) in (files or {}).items():
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; filename="{fname}"\r\n'
                         f'Content-Type: {ctype}\r\n\r\n'.encode() + data + b"\r\n")
        body = b"".join(parts) + f"--{boundary}--\r\n".encode()
        headers.append((b"content-type", f"multipart/form-data; boundary={boundary}".encode()))
    headers.append((b"content-length", str(len(body)).encode()))
    scope = {"type": "http", "http_version": "1.1", "method": method, "path": path, "raw_path": path.encode(),
             "root_path": "", "scheme": "http", "query_string": query.encode(), "headers": headers,
             "server": ("testserver", 80), "client": ("127.0.0.1", 1234)}
    sent = {"done": False}
    out = {"status": None, "body": b""}

    async def receive():
        if not sent["done"]:
            sent["done"] = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(msg):
        if msg["type"] == "http.response.start":
            out["status"] = msg["status"]
        elif msg["type"] == "http.response.body":
            out["body"] += msg.get("body", b"")

    asyncio.run(api_app(scope, receive, send))
    return out["status"], (json.loads(out["body"]) if out["body"] else None)


_shade = iter(range(10 ** 6))


def jpeg_bytes(w=800, h=600, unique=True):
    """A small JPEG. Each call gives a different photo (a duplicate photo of the same user is refused)."""
    img = Image.new("RGB", (w, h), (90, 90, 90))
    if unique:
        n = next(_shade)
        for i in range(24):                       # a few pixels encode a counter -> different bytes / hash
            img.putpixel((i, 0), (255, 255, 255) if (n >> i) & 1 else (0, 0, 0))
    buf = io.BytesIO()
    img.save(buf, "JPEG")
    return buf.getvalue()


# ── accounts: register -> verify email -> sign in with password + emailed code ──

def last_email(to):
    for m in reversed(mailer.OUTBOX):
        if m["to"] == to.lower():
            return m
    raise AssertionError(f"no email to {to}")


def code_in(message):
    import re
    return re.search(r"\b(\d{6})\b", message["text"]).group(1)


def link_token_in(message):
    import re
    from urllib.parse import unquote
    return unquote(re.search(r"verify-email\?token=([^\s]+)", message["text"]).group(1))


def register_verified(email, password, name):
    s, body = call("POST", "/auth/register", json_body={"email": email, "password": password, "full_name": name})
    assert s == 201 and body["status"] == "verification_required" and "token" not in body, body
    s, body = call("POST", "/auth/verify-email", json_body={"email": email, "code": code_in(last_email(email))})
    assert s == 200 and body == {"verified": True}, body


def login_token(email, password):
    s, ch = call("POST", "/auth/login", json_body={"email": email, "password": password})
    assert s == 200 and ch["otp_required"] and "token" not in ch, ch
    s, body = call("POST", "/auth/login/verify",
                   json_body={"challenge_id": ch["challenge_id"], "code": code_in(last_email(email))})
    assert s == 200 and body["token"], body
    return body["token"], body["user"]


def save_analysis(token, lat, lng, dets, place="MG Road", public=True, rid=None):
    data = {"kind": "analysis", "id": rid or str(uuid.uuid4()), "latitude": lat, "longitude": lng,
            "location": place, "location_source": "exif_gps", "is_public": public, "detections": dets}
    return call("POST", "/reports", form={"data": json.dumps(data)},
                files={"image": ("road.jpg", jpeg_bytes(), "image/jpeg")}, token=token)


POTHOLE = {"class_name": "D40_pothole", "confidence": 0.8, "affected_area_ratio": 0.15, "bbox": [0.1, 0.1, 0.4, 0.3]}
CRACK = {"class_name": "D00_longitudinal_crack", "confidence": 0.6, "affected_area_ratio": 0.003, "bbox": [0.5, 0.5, 0.1, 0.1]}


@pytest.fixture(scope="module")
def tokens():
    register_verified("admin@x.com", "secret123", "Admin")
    admin, admin_user = login_token("Admin@x.com", "secret123")
    assert admin_user["role"] == "admin"                          # first account = admin
    register_verified("u@x.com", "secret234", "Sarva")
    user, user_row = login_token("u@x.com", "secret234")
    assert user_row["role"] == "user"
    return admin, user


def test_auth(tokens):
    _, user = tokens
    assert call("POST", "/auth/register", json_body={"email": "u@x.com", "password": "secret234",
                                                     "full_name": "X"})[0] == 409
    assert call("POST", "/auth/login", json_body={"email": "u@x.com", "password": "wrong"})[0] == 401
    s, body = call("POST", "/auth/login", json_body={"email": "U@X.com", "password": "secret234"})
    assert s == 200 and body["otp_required"] and "token" not in body
    s, me = call("GET", "/auth/me", token=user)
    assert s == 200 and me["email"] == "u@x.com" and me["full_name"] == "Sarva"
    assert call("GET", "/auth/me", token="garbage")[0] == 401
    s, me = call("PATCH", "/auth/me", json_body={"full_name": "Sarvada"}, token=user)
    assert me["full_name"] == "Sarvada"


def test_save_requires_login_for_analysis():
    s, _ = save_analysis(None, 18.52, 73.85, [POTHOLE])
    assert s == 401


def test_analysis_report_grouping_history_and_trend(tokens):
    admin, user = tokens
    # 1st report: one small crack -> good score
    s, r1 = save_analysis(user, 18.520000, 73.856700, [CRACK])
    assert s == 201, r1
    assert r1["road_quality_score"] > 90 and r1["quality_category"] == "Good"
    assert r1["image_url"].startswith("http://testserver/uploads/reports/") and "sig=" in r1["image_url"]
    assert r1["road_areas"]["road_name"] == "MG Road"
    assert r1["damage_detections"][0]["damage_type"] == "longitudinal_crack"
    assert r1["profiles"]["full_name"] == "Sarvada"
    area = r1["road_area_id"]

    # 2nd report ~30 m away: big pothole -> same patch, score recomputed by server
    s, r2 = save_analysis(admin, 18.520270, 73.856700, [POTHOLE, CRACK])
    assert s == 201
    assert r2["road_area_id"] == area
    assert r2["quality_category"] in ("Poor", "Critical")   # 15 % pothole + crack (RCI-v3 is stricter)
    assert r2["damage_type"] == "pothole"

    # 3rd report ~500 m away -> new patch
    s, r3 = save_analysis(user, 18.524500, 73.856700, [CRACK], place="FC Road")
    assert r3["road_area_id"] != area

    s, a = call("GET", f"/road-areas/{area}")
    assert a["report_count"] == 2 and a["contributor_count"] == 2
    assert a["trend_status"] == "Deteriorating"
    assert a["current_quality_score"] == r2["road_quality_score"]
    assert [h["quality_score"] for h in a["history"]] == [r1["road_quality_score"], r2["road_quality_score"]]

    s, roads = call("GET", "/road-areas", query="with_reports=1")
    assert {x["road_name"] for x in roads} >= {"MG Road", "FC Road"}


def test_retry_same_id_is_safe(tokens):
    _, user = tokens
    rid = str(uuid.uuid4())
    s1, a = save_analysis(user, 19.0, 72.8, [CRACK], rid=rid, place="Retry Rd")
    s2, b = save_analysis(user, 19.0, 72.8, [CRACK], rid=rid, place="Retry Rd")
    assert s1 == s2 == 201 and a["id"] == b["id"] == rid
    s, area = call("GET", f"/road-areas/{a['road_area_id']}")
    assert area["report_count"] == 1


def test_private_reports_and_filters(tokens):
    admin, user = tokens
    s, priv = save_analysis(user, 20.0, 75.0, [POTHOLE], public=False, place="Private Ln")
    assert call("GET", f"/reports/{priv['id']}")[0] == 404                 # anonymous
    assert call("GET", f"/reports/{priv['id']}", token=user)[0] == 200     # owner
    assert call("GET", f"/reports/{priv['id']}", token=admin)[0] == 200    # admin

    s, res = call("GET", "/reports", query="damage_type=pothole&limit=100")
    assert all(any(d["damage_type"] == "pothole" for d in r["damage_detections"]) for r in res["items"])
    assert priv["id"] not in [r["id"] for r in res["items"]]
    s, res = call("GET", "/reports", query="search=FC")
    assert res["total"] >= 1 and all(r["road_areas"]["road_name"] == "FC Road" for r in res["items"])
    s, res = call("GET", "/reports", query="mine=1", token=user)
    assert res["total"] >= 3
    s, dets = call("GET", "/detections", query="severity=high")
    assert dets and all(d["severity"] == "high" for d in dets)


def test_manual_report_anonymous_unrated():
    data = {"kind": "manual", "name": "Visitor", "email": "v@x.com", "location": "Station Rd",
            "damage_type": "pothole", "description": "Deep hole near bus stop"}
    s, r = call("POST", "/reports", form={"data": json.dumps(data)})
    assert s == 201, r
    assert r["road_quality_score"] is None and r["quality_category"] is None
    assert r["is_public"] is True and r["latitude"] is None and r["image_url"] is None
    assert r["description"] == "Deep hole near bus stop"


def test_bad_image_rejected(tokens):
    _, user = tokens
    data = {"kind": "analysis", "detections": []}
    s, body = call("POST", "/reports", form={"data": json.dumps(data)},
                   files={"image": ("x.jpg", b"not an image", "image/jpeg")}, token=user)
    assert s == 400 and "image" in body["detail"]


def test_delete_permissions_and_stats(tokens):
    admin, user = tokens
    s, r = save_analysis(user, 21.0, 76.0, [CRACK], place="Delete Rd")
    register_verified("o@x.com", "secret345", "Other")
    other, _ = login_token("o@x.com", "secret345")
    assert call("DELETE", f"/reports/{r['id']}", token=other)[0] == 403
    assert call("DELETE", f"/reports/{r['id']}", token=user)[0] == 200
    assert call("GET", f"/reports/{r['id']}", token=admin)[0] == 404
    s, area = call("GET", f"/road-areas/{r['road_area_id']}")
    assert area["report_count"] == 0 and area["history"] == []


def test_users_admin_only(tokens):
    admin, user = tokens
    assert call("GET", "/users", token=user)[0] == 403
    s, users = call("GET", "/users", token=admin)
    assert s == 200 and all("password_hash" not in u for u in users)


def test_votes_confirm_dispute_and_sort(tokens):
    admin, user = tokens
    s, a = save_analysis(user, 18.52, 73.85, [POTHOLE], place="Vote Road A")
    s, b = save_analysis(user, 18.60, 73.95, [CRACK], place="Vote Road B")
    assert a["votes"] == {"confirms": 0, "disputes": 0, "mine": 0}
    dev1, dev2 = "device-aaaaaaaaaaaaaaaa", "device-bbbbbbbbbbbbbbbb"
    # signed-in user and two anonymous devices; one vote each, changing a vote replaces it
    assert call("POST", f"/reports/{a['id']}/vote", json_body={"value": 1}, token=admin) == (200, {"confirms": 1, "disputes": 0, "mine": 1})
    assert call("POST", f"/reports/{a['id']}/vote", json_body={"value": 1}, device=dev1)[1]["confirms"] == 2
    assert call("POST", f"/reports/{a['id']}/vote", json_body={"value": -1}, device=dev1)[1] == {"confirms": 1, "disputes": 1, "mine": -1}
    assert call("POST", f"/reports/{a['id']}/vote", json_body={"value": 1}, device=dev2)[1]["confirms"] == 2
    assert call("POST", f"/reports/{b['id']}/vote", json_body={"value": -1}, device=dev2)[1]["disputes"] == 1
    assert call("POST", f"/reports/{a['id']}/vote", json_body={"value": 0}, device=dev1)[1] == {"confirms": 2, "disputes": 0, "mine": 0}
    # bad input
    assert call("POST", f"/reports/{a['id']}/vote", json_body={"value": 5}, token=admin)[0] == 400
    assert call("POST", f"/reports/{a['id']}/vote", json_body={"value": 1})[0] == 400          # no identity
    assert call("POST", "/reports/nope/vote", json_body={"value": 1}, token=admin)[0] == 404
    # list shows counts and this viewer's own vote; sorting by votes puts A first
    s, page = call("GET", "/reports", query="sort=-votes&search=Vote%20Road", device=dev2)
    assert [r["location"] for r in page["items"]] == ["Vote Road A", "Vote Road B"]
    assert page["items"][0]["votes"] == {"confirms": 2, "disputes": 0, "mine": 1}
    assert page["items"][1]["votes"]["mine"] == -1


def test_deterioration_endpoint_and_road_aware_grouping(tokens):
    admin, user = tokens
    # two reports 20 m apart on the same road -> one segment; a different road at the same spot -> its own segment
    s, a = save_analysis(user, 18.5001, 73.8001, [POTHOLE], place="Seg Test Road")
    s, b = save_analysis(user, 18.50028, 73.8001, [CRACK], place="Seg Test Rd")
    s, c = save_analysis(user, 18.5001, 73.8001, [CRACK], place="Other Cross Street")
    assert a["road_area_id"] == b["road_area_id"] != c["road_area_id"]
    s, body = call("GET", "/deterioration", token=user)
    assert s == 200 and body["repair_line"] == 40.0
    seg = next(x for x in body["segments"] if x["id"] == a["road_area_id"])
    assert seg["road"] == "Seg Test Road" and len(seg["reports"]) == 2
    assert seg["rate"] is None and seg["status"] == "Not enough data"       # only 2 reports, same day
    assert seg["reports"][0]["damage"] and seg["reports"][0]["image_url"].startswith("http")


# ── road identity, OSM fields and admin rename ─────────────────────────────

def test_road_aware_grouping_with_unnamed_and_legacy_names(tokens):
    admin, user = tokens
    # legacy-style place text: the locality must not split one road into two patches
    s, a = save_analysis(user, 18.6001, 73.9001, [POTHOLE], place="Ident Road, Nanded Fata, Pune")
    s, b = save_analysis(user, 18.60025, 73.9001, [CRACK], place="Ident Rd, Shivane, Pune")
    assert s == 201 and a["road_area_id"] == b["road_area_id"]
    assert a["road_areas"]["name_source"] == "place_text"
    # an unnamed photo next to only one road joins that road
    s, c = save_analysis(user, 18.60015, 73.9001, [CRACK], place="")
    assert c["road_area_id"] == a["road_area_id"]
    # a different road at the same spot -> its own patch; now an unnamed photo here is not guessed onto either
    s, d = save_analysis(user, 18.6001, 73.9001, [CRACK], place="Ident Cross Lane 4")
    assert d["road_area_id"] != a["road_area_id"]
    s, e = save_analysis(user, 18.6001, 73.9001, [CRACK], place="")
    assert e["road_area_id"] not in (a["road_area_id"], d["road_area_id"])
    assert e["road_areas"]["road_name"] == "Unknown Road" and e["road_areas"]["name_source"] == "unknown"
    # the unnamed patch learns a name from the next named report on it (no other road conflicting is needed)
    s, f = save_analysis(user, 18.6101, 73.9101, [CRACK], place="")
    s, g = save_analysis(user, 18.61012, 73.9101, [CRACK], place="Fresh Name Road")
    assert f["road_area_id"] == g["road_area_id"] and g["road_areas"]["road_name"] == "Fresh Name Road"


def test_rename_requires_admin_and_locks_the_name(tokens):
    admin, user = tokens
    s, r = save_analysis(user, 18.7001, 73.7001, [POTHOLE], place="")
    aid = r["road_area_id"]
    assert r["road_areas"]["road_name"] == "Unknown Road"
    # anonymous, normal user: rejected by the server whatever the frontend shows
    assert call("PATCH", f"/road-areas/{aid}", json_body={"road_name": "Hack Road"})[0] == 401
    assert call("PATCH", f"/road-areas/{aid}", json_body={"road_name": "Hack Road"}, token=user)[0] == 403
    assert call("POST", f"/road-areas/{aid}/rematch", token=user)[0] == 403
    assert call("GET", f"/road-areas/{aid}")[1]["road_name"] == "Unknown Road"
    # validation
    assert call("PATCH", f"/road-areas/{aid}", json_body={"road_name": " "}, token=admin)[0] == 400
    assert call("PATCH", "/road-areas/nope", json_body={"road_name": "X Road"}, token=admin)[0] == 404
    s, a = call("PATCH", f"/road-areas/{aid}", json_body={"road_name": "  Admin   Named Road "}, token=admin)
    assert s == 200 and a["road_name"] == "Admin Named Road" and a["name_source"] == "admin" and a["name_locked"] == 1
    assert a["renamed_by"] and a["renamed_at"]
    # a later report with another name at the same spot does not overwrite the locked name
    s, r2 = save_analysis(user, 18.70012, 73.7001, [CRACK], place="")
    assert r2["road_area_id"] == aid and r2["road_areas"]["road_name"] == "Admin Named Road"
    # renamed_by is only shown to admins
    s, items = call("GET", "/road-areas", query="limit=500")
    assert all("renamed_by" not in x for x in items)
    s, items = call("GET", "/road-areas", query="limit=500", token=admin)
    assert next(x for x in items if x["id"] == aid)["renamed_by"]
    # unlock hands the name back to automatic matching (the name itself stays)
    s, a = call("PATCH", f"/road-areas/{aid}", json_body={"name_locked": False}, token=admin)
    assert s == 200 and a["name_locked"] == 0 and a["road_name"] == "Admin Named Road"


def test_report_stores_resolved_address_fields(tokens):
    admin, user = tokens
    data = {"kind": "analysis", "id": str(uuid.uuid4()), "latitude": 18.8001, "longitude": 73.6001,
            "location": "Addr Road, Moshi, Pimpri-Chinchwad", "location_source": "exif_gps", "is_public": True,
            "detections": [POTHOLE], "road": "Addr Road", "road_name_source": "photo_stamp", "locality": "Moshi",
            "city": "Pimpri-Chinchwad", "state": "Maharashtra", "postcode": "412105",
            "full_address": "12, Addr Road, Moshi, Pimpri-Chinchwad, Maharashtra 412105, India"}
    s, r = call("POST", "/reports", form={"data": json.dumps(data)},
                files={"image": ("road.jpg", jpeg_bytes(), "image/jpeg")}, token=user)
    assert s == 201
    assert r["road_name"] == "Addr Road" and r["road_name_source"] == "photo_stamp" and r["osm_status"] == "disabled"
    assert r["address"]["postcode"] == "412105" and r["road_areas"]["city"] == "Pimpri-Chinchwad"
    s, area = call("GET", f"/road-areas/{r['road_area_id']}")
    assert area["locality"] == "Moshi" and area["state"] == "Maharashtra" and area["full_address"].startswith("12, Addr")
    assert area["name_source"] == "photo_stamp" and area["osm_status"] == "disabled"


def test_failed_osm_check_is_filled_by_a_later_report(tokens):
    import db
    base = {"kind": "analysis", "latitude": 18.9001, "longitude": 73.5001, "location_source": "exif_gps"}
    failed = {"road_name": None, "name_source": "unknown", "name_reason": "Overpass 502.", "osm_status": "unavailable",
              "osm_reason": "HTTP 502", "osm_way_id": None, "osm_highway": None, "osm_distance_m": None}
    rid1 = db.save_report({**base, "id": str(uuid.uuid4())}, None, None, None, failed)
    aid = db.get_report(rid1, {"role": "admin"})["road_area_id"]
    assert db.get_area(aid)["osm_status"] == "unavailable" and db.get_area(aid)["road_name"] == "Unknown Road"
    ok_ = {"road_name": "Later Road", "name_source": "osm", "name_reason": "Matched.", "osm_status": "confirmed",
           "osm_reason": "Matched way 5", "osm_way_id": "5", "osm_highway": "primary", "osm_distance_m": 4.0,
           "city": "Pune"}
    rid2 = db.save_report({**base, "id": str(uuid.uuid4()), "latitude": 18.90015}, None, None, None, ok_)
    assert db.get_report(rid2, {"role": "admin"})["road_area_id"] == aid
    a = db.get_area(aid)
    assert (a["road_name"], a["name_source"], a["osm_status"], a["osm_way_id"], a["city"]) == \
        ("Later Road", "osm", "confirmed", "5", "Pune")
