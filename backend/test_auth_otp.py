"""
Tests for email verification, sign-in codes (OTP), sessions, report persistence and per-user isolation.
Run:  cd backend && python -m pytest -q
Shares the temporary database / email outbox set up by test_api.py (imported below).
"""

import asyncio
import hashlib
import json
import os
import uuid

import pytest

from test_api import (  # noqa: F401  (importing test_api sets up the temporary database and memory mailer)
    CRACK, POTHOLE, call, code_in, jpeg_bytes, last_email, link_token_in, login_token, register_verified,
)

import api  # noqa: E402
import auth  # noqa: E402
import db  # noqa: E402
import mailer  # noqa: E402


def rows(sql, *args):
    with db.connect() as conn:
        return conn.execute(sql, args).fetchall()


@pytest.fixture(autouse=True)
def fresh_rate_limits():
    """Each test starts with an empty rate-limit log (the limits themselves are tested explicitly below)."""
    with db.connect() as conn:
        conn.execute("DELETE FROM auth_events")
    yield


@pytest.fixture
def clock(monkeypatch):
    """Move auth's clock forward: clock.advance(seconds)."""
    state = {"offset": 0.0}
    real = auth.time.time
    monkeypatch.setattr(auth, "clock", lambda: real() + state["offset"])

    class C:
        @staticmethod
        def advance(seconds):
            state["offset"] += seconds
    return C


def start_login(email, password):
    s, body = call("POST", "/auth/login", json_body={"email": email, "password": password})
    assert s == 200, body
    return body["challenge_id"]


def verify(challenge, code):
    return call("POST", "/auth/login/verify", json_body={"challenge_id": challenge, "code": code})


def wrong(code):
    return f"{(int(code) + 1) % 1000000:06d}"


# ── registration + email verification ─────────────────────────────────────

def test_registration_saves_unverified_user_and_emails_a_code():
    mailer.OUTBOX.clear()
    s, body = call("POST", "/auth/register",
                   json_body={"email": "Reg.One@Example.com", "password": "Road2024x", "full_name": "  Reg   One "})
    assert s == 201
    assert body["status"] == "verification_required" and body["email_sent"] is True
    assert "token" not in body and "code" not in json.dumps(body).lower().replace("verification_required", "")
    (u,) = rows("SELECT * FROM users WHERE email = ?", "reg.one@example.com")
    uuid.UUID(u["id"])                                           # unique id
    assert u["full_name"] == "Reg One" and u["created_at"] and u["email_verified"] == 0
    assert u["password_hash"].startswith("pbkdf2_sha256$") and "Road2024x" not in u["password_hash"]
    msg = last_email("reg.one@example.com")
    code = code_in(msg)
    # only a keyed hash of the code is stored
    stored = rows("SELECT code_hash, link_hash FROM auth_codes WHERE user_id = ?", u["id"])
    assert stored and all(code not in (r["code_hash"] + (r["link_hash"] or "")) for r in stored)
    # not verified yet: cannot sign in, and no token is ever issued
    s, err = call("POST", "/auth/login", json_body={"email": "reg.one@example.com", "password": "Road2024x"})
    assert s == 403 and err["code"] == "email_not_verified" and "token" not in err and "challenge_id" not in err


@pytest.mark.parametrize("payload,code", [
    ({"email": "bad-email", "password": "Road2024x", "full_name": "A"}, "invalid_email"),
    ({"email": "a@b.co", "password": "short1", "full_name": "A"}, "weak_password"),
    ({"email": "a@b.co", "password": "onlyletters", "full_name": "A"}, "weak_password"),
    ({"email": "a@b.co", "password": "Road2024x", "full_name": "   "}, "invalid_name"),
])
def test_registration_validation(payload, code):
    s, body = call("POST", "/auth/register", json_body=payload)
    assert s == 400 and body["code"] == code


def test_existing_verified_email_is_refused():
    register_verified("taken@example.com", "Road2024x", "Taken")
    s, body = call("POST", "/auth/register",
                   json_body={"email": "TAKEN@example.com", "password": "Other2024x", "full_name": "Thief"})
    assert s == 409 and body["code"] == "email_taken"
    (u,) = rows("SELECT full_name FROM users WHERE email = 'taken@example.com'")
    assert u["full_name"] == "Taken"                             # nothing overwritten


def test_verify_email_code_wrong_right_and_already_used():
    call("POST", "/auth/register", json_body={"email": "codev@example.com", "password": "Road2024x", "full_name": "C"})
    code = code_in(last_email("codev@example.com"))
    s, body = call("POST", "/auth/verify-email", json_body={"email": "codev@example.com", "code": wrong(code)})
    assert s == 400 and body["code"] == "otp_incorrect" and body["attempts_left"] == auth.MAX_ATTEMPTS - 1
    s, body = call("POST", "/auth/verify-email", json_body={"email": "codev@example.com", "code": "12ab"})
    assert s == 400 and body["code"] == "invalid_code_format"
    s, body = call("POST", "/auth/verify-email", json_body={"email": "codev@example.com", "code": code})
    assert s == 200 and body == {"verified": True}
    assert rows("SELECT email_verified FROM users WHERE email='codev@example.com'")[0][0] == 1
    s, body = call("POST", "/auth/verify-email", json_body={"email": "codev@example.com", "code": code})
    assert s == 409 and body["code"] == "already_verified"


def test_verify_link_valid_invalid_used_replaced_expired(clock):
    call("POST", "/auth/register", json_body={"email": "link@example.com", "password": "Road2024x", "full_name": "L"})
    first = link_token_in(last_email("link@example.com"))
    assert last_email("link@example.com")["text"].count("http://localhost:5173/verify-email?token=") == 1
    # invalid link
    s, body = call("POST", "/auth/verify-email", json_body={"token": "not-a-real-token"})
    assert s == 400 and body["code"] == "invalid_link"
    # a resend replaces the first link
    clock.advance(auth.RESEND_COOLDOWN + 1)
    assert call("POST", "/auth/verify-email/resend", json_body={"email": "link@example.com"})[0] == 200
    second = link_token_in(last_email("link@example.com"))
    s, body = call("POST", "/auth/verify-email", json_body={"token": first})
    assert s == 410 and body["code"] == "link_replaced"
    # expired
    clock.advance(auth.VERIFY_CODE_TTL + 5)
    s, body = call("POST", "/auth/verify-email", json_body={"token": second})
    assert s == 410 and body["code"] == "link_expired"
    # fresh link works once
    assert call("POST", "/auth/verify-email/resend", json_body={"email": "link@example.com"})[0] == 200
    third = link_token_in(last_email("link@example.com"))
    assert call("POST", "/auth/verify-email", json_body={"token": third}) == (200, {"verified": True})
    s, body = call("POST", "/auth/verify-email", json_body={"token": third})
    assert s == 409 and body["code"] == "link_used"


def test_verification_resend_cooldown_and_no_account_probing(clock):
    call("POST", "/auth/register", json_body={"email": "cool@example.com", "password": "Road2024x", "full_name": "C"})
    s, body = call("POST", "/auth/verify-email/resend", json_body={"email": "cool@example.com"})
    assert s == 429 and body["code"] == "resend_cooldown" and 0 < body["retry_after"] <= auth.RESEND_COOLDOWN
    # unknown and already-verified emails get the same neutral answer, and no email is sent
    before = len(mailer.OUTBOX)
    assert call("POST", "/auth/verify-email/resend", json_body={"email": "nobody@example.com"})[0] == 200
    assert call("POST", "/auth/verify-email/resend", json_body={"email": "taken@example.com"})[0] == 200
    assert len(mailer.OUTBOX) == before


# ── sign-in with an emailed code ──────────────────────────────────────────

@pytest.fixture(scope="module")
def otp_user():
    register_verified("otp@example.com", "Road2024x", "Otp User")
    return "otp@example.com", "Road2024x"


def test_login_requires_the_emailed_code(otp_user):
    email, pw = otp_user
    mailer.OUTBOX.clear()
    s, ch = call("POST", "/auth/login", json_body={"email": email, "password": pw})
    assert s == 200 and ch["otp_required"] and ch["expires_in"] == 300 and 30 <= ch["resend_in"] <= 60
    assert "token" not in ch and ch["email"] != email and ch["email"].endswith("@example.com")   # masked
    code = code_in(last_email(email))
    assert code not in json.dumps(ch)                          # the code is never in the response
    # without the code there is no session: protected APIs refuse the challenge id as a token
    assert call("GET", "/auth/me", token=ch["challenge_id"])[0] == 401
    assert call("GET", "/auth/me")[0] == 401
    s, body = verify(ch["challenge_id"], wrong(code))
    assert s == 400 and body["code"] == "otp_incorrect" and body["attempts_left"] == auth.MAX_ATTEMPTS - 1
    s, body = verify(ch["challenge_id"], code)
    assert s == 200 and body["token"] and body["user"]["email"] == email
    assert call("GET", "/auth/me", token=body["token"])[0] == 200
    # single use
    s, again = verify(ch["challenge_id"], code)
    assert s == 409 and again["code"] == "code_used"


def test_login_wrong_password_gives_no_challenge(otp_user):
    email, _ = otp_user
    before = len(mailer.OUTBOX)
    s, body = call("POST", "/auth/login", json_body={"email": email, "password": "Wrong2024x"})
    assert s == 401 and "challenge_id" not in body
    s, body = call("POST", "/auth/login", json_body={"email": "ghost@example.com", "password": "Wrong2024x"})
    assert s == 401 and body["detail"] == "Invalid email or password."
    assert len(mailer.OUTBOX) == before


def test_expired_code_then_resend(otp_user, clock):
    email, pw = otp_user
    ch = start_login(email, pw)
    code = code_in(last_email(email))
    clock.advance(auth.LOGIN_CODE_TTL + 1)
    s, body = verify(ch, code)
    assert s == 410 and body["code"] == "otp_expired"
    s, body = call("POST", "/auth/login/resend", json_body={"challenge_id": ch})
    assert s == 200
    s, body = verify(ch, code_in(last_email(email)))
    assert s == 200 and body["token"]


def test_resend_cooldown_and_new_code_replaces_old(otp_user, clock):
    email, pw = otp_user
    ch = start_login(email, pw)
    old = code_in(last_email(email))
    s, body = call("POST", "/auth/login/resend", json_body={"challenge_id": ch})
    assert s == 429 and body["code"] == "resend_cooldown" and body["retry_after"] > 0
    clock.advance(auth.RESEND_COOLDOWN + 1)
    assert call("POST", "/auth/login/resend", json_body={"challenge_id": ch})[0] == 200
    new = code_in(last_email(email))
    if new != old:                                             # (1 in a million they are equal)
        s, body = verify(ch, old)
        assert s == 400 and body["code"] == "otp_incorrect"    # previous code no longer works
    assert verify(ch, new)[0] == 200


def test_too_many_wrong_codes_locks_the_challenge(otp_user):
    email, pw = otp_user
    ch = start_login(email, pw)
    code = code_in(last_email(email))
    for i in range(auth.MAX_ATTEMPTS - 1):
        assert verify(ch, wrong(code))[0] == 400
    s, body = verify(ch, wrong(code))
    assert s == 429 and body["code"] == "too_many_attempts"
    s, body = verify(ch, code)                                 # even the right code is refused now
    assert s == 429 and body["code"] == "too_many_attempts"
    assert call("POST", "/auth/login/resend", json_body={"challenge_id": ch})[0] == 410


def test_every_login_needs_a_fresh_code(otp_user):
    email, pw = otp_user
    ch1 = start_login(email, pw)
    code1 = code_in(last_email(email))
    ch2 = start_login(email, pw)                               # a new sign-in closes the older one
    assert ch1 != ch2
    s, body = verify(ch1, code1)
    assert s == 410 and body["code"] == "code_replaced"
    assert verify(ch2, code_in(last_email(email)))[0] == 200


def test_resend_limit_per_challenge(otp_user, clock):
    email, pw = otp_user
    ch = start_login(email, pw)
    for _ in range(auth.MAX_RESENDS):
        clock.advance(auth.RESEND_COOLDOWN + 1)
        assert call("POST", "/auth/login/resend", json_body={"challenge_id": ch})[0] == 200
    clock.advance(auth.RESEND_COOLDOWN + 1)
    s, body = call("POST", "/auth/login/resend", json_body={"challenge_id": ch})
    assert s == 429 and body["code"] in ("too_many_resends", "email_quota")


def test_hourly_email_quota(clock):
    register_verified("quota@example.com", "Road2024x", "Q")
    for _ in range(auth.HOURLY_EMAIL_LIMIT):
        start_login("quota@example.com", "Road2024x")
    s, body = call("POST", "/auth/login", json_body={"email": "quota@example.com", "password": "Road2024x"})
    assert s == 429 and body["code"] == "email_quota"
    clock.advance(3601)
    assert call("POST", "/auth/login", json_body={"email": "quota@example.com", "password": "Road2024x"})[0] == 200


def test_repeated_wrong_passwords_are_slowed_down():
    register_verified("brute@example.com", "Road2024x", "B")
    for _ in range(auth.FAILED_LOGIN_LIMIT):
        assert call("POST", "/auth/login", json_body={"email": "brute@example.com", "password": "Nope2024x"})[0] == 401
    s, body = call("POST", "/auth/login", json_body={"email": "brute@example.com", "password": "Road2024x"})
    assert s == 429 and body["code"] == "login_locked"


def test_malformed_challenge_and_code():
    assert verify("no-such-challenge", "123456")[1]["code"] == "invalid_challenge"
    assert verify("x" * 500, "123456")[0] == 400
    assert verify("anything", "12345")[1]["code"] == "invalid_code_format"


# ── sessions: logout, expiry, old tokens ──────────────────────────────────

def test_logout_ends_the_session_on_the_server(otp_user):
    token, _ = login_token(*otp_user)
    assert call("GET", "/auth/me", token=token)[0] == 200
    assert call("POST", "/auth/logout", token=token)[0] == 200
    assert call("GET", "/auth/me", token=token)[0] == 401
    assert call("GET", "/reports", query="mine=1", token=token)[1]["total"] == 0     # treated as anonymous


def test_expired_session_and_pre_otp_tokens_are_refused(otp_user, monkeypatch):
    monkeypatch.setattr(db, "TOKEN_TTL_S", -5)
    token, user = login_token(*otp_user)
    assert call("GET", "/auth/me", token=token)[0] == 401
    # a token in the old format (no session id) — what logged-in browsers held before this change
    body = db._b64(json.dumps({"uid": user["id"], "exp": 9999999999}).encode())
    legacy = f"{body}.{db._sign(body)}"
    assert call("GET", "/auth/me", token=legacy)[0] == 401
    # a forged signature
    assert call("GET", "/auth/me", token=legacy[:-3] + "abc")[0] == 401


def test_password_change_signs_out_other_sessions():
    register_verified("pw@example.com", "Road2024x", "P")
    a, _ = login_token("pw@example.com", "Road2024x")
    b, _ = login_token("pw@example.com", "Road2024x")
    s, body = call("POST", "/auth/password", json_body={"current_password": "Road2024x", "new_password": "weak"}, token=a)
    assert s == 400 and body["code"] == "weak_password"
    assert call("POST", "/auth/password", json_body={"current_password": "Road2024x",
                                                     "new_password": "Better2025y"}, token=a)[0] == 200
    assert call("GET", "/auth/me", token=a)[0] == 200
    assert call("GET", "/auth/me", token=b)[0] == 401
    login_token("pw@example.com", "Better2025y")


# ── accounts that existed before verification; email failures ─────────────

def test_old_unverified_account_with_reports_is_kept_and_verified_on_login():
    legacy = db.create_user("legacy@example.com", "Legacy2024", "Legacy User", verified=False)
    rid = db.save_report({"kind": "analysis", "id": str(uuid.uuid4())}, legacy, None, None)
    s, body = call("POST", "/auth/register",
                   json_body={"email": "legacy@example.com", "password": "Takeover2024", "full_name": "X"})
    assert s == 409 and body["code"] == "email_not_verified"
    s, body = call("POST", "/auth/login", json_body={"email": "legacy@example.com", "password": "Legacy2024"})
    assert s == 403 and body["code"] == "email_not_verified" and body["email_sent"] is True
    code = code_in(last_email("legacy@example.com"))
    assert call("POST", "/auth/verify-email", json_body={"email": "legacy@example.com", "code": code})[0] == 200
    token, user = login_token("legacy@example.com", "Legacy2024")
    assert user["id"] == legacy["id"] and user["full_name"] == "Legacy User"
    s, mine = call("GET", "/reports", query="mine=1", token=token)
    assert [r["id"] for r in mine["items"]] == [rid]


def test_email_delivery_failure(monkeypatch):
    register_verified("mailfail@example.com", "Road2024x", "M")
    monkeypatch.setenv("ROADWATCH_EMAIL_BACKEND", "smtp")
    monkeypatch.delenv("ROADWATCH_SMTP_HOST", raising=False)
    s, body = call("POST", "/auth/register",
                   json_body={"email": "nomail@example.com", "password": "Road2024x", "full_name": "N"})
    assert s == 201 and body["email_sent"] is False and body["resend_in"] == 0        # can retry at once
    s, body = call("POST", "/auth/verify-email/resend", json_body={"email": "nomail@example.com"})
    assert s == 503 and body["code"] == "email_failed"
    s, body = call("POST", "/auth/login", json_body={"email": "mailfail@example.com", "password": "Road2024x"})
    assert s == 503 and body["code"] == "email_failed" and "challenge_id" not in body
    open_challenges = rows("SELECT * FROM auth_codes a JOIN users u ON u.id = a.user_id WHERE u.email = ?"
                           " AND a.purpose = 'login' AND a.invalidated_at IS NULL AND a.consumed_at IS NULL",
                           "mailfail@example.com")
    assert open_challenges == []


def test_codes_never_reach_logs(otp_user, caplog):
    caplog.set_level("DEBUG")
    start_login(*otp_user)
    code = code_in(last_email(otp_user[0]))
    assert code not in caplog.text


# ── reports: persistence, photo storage, isolation ────────────────────────

def save(token, dets, image=None, public=False, rid=None, place="Persist Road"):
    data = {"kind": "analysis", "id": rid or str(uuid.uuid4()), "latitude": 18.61, "longitude": 73.79,
            "location": place, "location_source": "exif_gps", "is_public": public, "detections": dets,
            "road": place, "city": "Pune", "locality": "Aundh"}
    return call("POST", "/reports", form={"data": json.dumps(data)},
                files={"image": ("road.jpg", image or jpeg_bytes(), "image/jpeg")}, token=token)


def fetch_upload(url):
    """GET a photo URL through the real /uploads mount (signature check included)."""
    from urllib.parse import urlsplit
    from starlette.applications import Starlette
    from starlette.routing import Mount
    app = Starlette(routes=[Mount("/uploads", app=api.serve_upload)])
    parts = urlsplit(url)
    scope = {"type": "http", "http_version": "1.1", "method": "GET", "path": parts.path,
             "raw_path": parts.path.encode(), "root_path": "", "scheme": "http",
             "query_string": parts.query.encode(), "headers": [(b"host", b"testserver")],
             "server": ("testserver", 80), "client": ("127.0.0.1", 1)}
    out = {"status": None, "body": b""}

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(msg):
        if msg["type"] == "http.response.start":
            out["status"] = msg["status"]
        elif msg["type"] == "http.response.body":
            out["body"] += msg.get("body", b"")
    asyncio.run(app(scope, receive, send))
    return out["status"], out["body"]


@pytest.fixture(scope="module")
def two_users():
    register_verified("alice@example.com", "Alice2024x", "Alice")
    register_verified("bob@example.com", "Bobby2024x", "Bob")
    return ("alice@example.com", "Alice2024x"), ("bob@example.com", "Bobby2024x")


def test_report_is_saved_with_owner_photo_and_survives_logout(two_users):
    (ae, ap), _ = two_users
    a, alice = login_token(ae, ap)
    s, r = save(a, [POTHOLE, CRACK])
    assert s == 201, r
    (row,) = rows("SELECT * FROM road_reports WHERE id = ?", r["id"])
    assert row["user_id"] == alice["id"] and row["image_url"] == f"/uploads/reports/{r['id']}.jpg"
    assert row["road_area_id"] and row["latitude"] == 18.61 and row["quality_category"] and row["confidence"]
    assert row["damage_type"] == "pothole" and row["created_at"] and row["image_hash"]
    path = os.path.join(api.UPLOAD_DIR, "reports", f"{r['id']}.jpg")
    assert os.path.isfile(path) and not path.startswith(os.path.join(os.sep, "tmp", "roadwatch_upload"))
    assert len(rows("SELECT * FROM damage_detections WHERE report_id = ?", r["id"])) == 2
    # log out, log back in (new OTP): the report is still there with photo and analysis
    call("POST", "/auth/logout", token=a)
    a2, _ = login_token(ae, ap)
    s, mine = call("GET", "/reports", query="mine=1", token=a2)
    assert r["id"] in [x["id"] for x in mine["items"]]
    s, detail = call("GET", f"/reports/{r['id']}", token=a2)
    assert s == 200 and detail["is_owner"] is True and detail["road_quality_score"] is not None
    assert {d["damage_type"] for d in detail["damage_detections"]} == {"pothole", "longitudinal_crack"}
    assert detail["address"]["locality"] == "Aundh" and detail["email"] == ae
    status, photo = fetch_upload(detail["image_url"])
    assert status == 200 and photo[:2] == b"\xff\xd8"


def test_users_cannot_see_or_change_each_others_private_reports(two_users):
    (ae, ap), (be, bp) = two_users
    a, _ = login_token(ae, ap)
    b, _ = login_token(be, bp)
    s, r = save(a, [CRACK], public=False, place="Alice Private Rd")
    assert s == 201
    s, mine_b = call("GET", "/reports", query="mine=1", token=b)
    assert r["id"] not in [x["id"] for x in mine_b["items"]]
    s, all_b = call("GET", "/reports", query="limit=500", token=b)
    assert r["id"] not in [x["id"] for x in all_b["items"]]
    assert call("GET", f"/reports/{r['id']}", token=b)[0] == 404
    assert call("PATCH", f"/reports/{r['id']}", json_body={"is_public": True}, token=b)[0] == 403
    assert call("DELETE", f"/reports/{r['id']}", token=b)[0] == 403
    assert call("POST", f"/reports/{r['id']}/vote", json_body={"value": 1}, token=b)[0] == 404
    assert call("GET", f"/reports/{r['id']}")[0] == 404                      # anonymous
    assert r["id"] not in [d["report_id"] for d in call("GET", "/detections", token=b)[1]]
    # Bob cannot overwrite Alice's photo by re-using her report id
    path = os.path.join(api.UPLOAD_DIR, "reports", f"{r['id']}.jpg")
    before = hashlib.sha256(open(path, "rb").read()).hexdigest()
    s, body = save(b, [POTHOLE], rid=r["id"])
    assert s == 409 and body["code"] == "id_taken"
    assert hashlib.sha256(open(path, "rb").read()).hexdigest() == before
    assert rows("SELECT user_id FROM road_reports WHERE id = ?", r["id"])[0][0] != login_token(be, bp)[1]["id"]


def test_public_reports_hide_the_reporters_email(two_users):
    (ae, ap), (be, bp) = two_users
    a, _ = login_token(ae, ap)
    b, _ = login_token(be, bp)
    s, r = save(a, [CRACK], public=True, place="Alice Public Rd")
    for token in (b, None):
        s, seen = call("GET", f"/reports/{r['id']}", token=token)
        assert s == 200 and "email" not in seen and "image_hash" not in seen and seen["is_owner"] is False
        listing = call("GET", "/reports", query="search=Alice%20Public", token=token)[1]["items"]
        assert listing and all("email" not in x for x in listing)


def test_photo_links_need_a_valid_signature(two_users):
    (ae, ap), _ = two_users
    a, _ = login_token(ae, ap)
    s, r = save(a, [CRACK])
    url = r["image_url"]
    assert fetch_upload(url)[0] == 200
    bare = url.split("?")[0]
    assert fetch_upload(bare)[0] == 404                                      # no signature
    assert fetch_upload(url.replace("sig=", "sig=0"))[0] == 404              # tampered
    other = bare.replace(r["id"], str(uuid.uuid4())) + "?" + url.split("?")[1]
    assert fetch_upload(other)[0] == 404                                     # signature is per file
    assert fetch_upload("http://testserver/uploads/../roadwatch.db?exp=9999999999&sig=x")[0] == 404


def test_duplicate_photo_is_refused_and_leaves_no_file(two_users):
    (ae, ap), (be, bp) = two_users
    a, _ = login_token(ae, ap)
    photo = jpeg_bytes()
    s, first = save(a, [CRACK], image=photo)
    assert s == 201
    rid = str(uuid.uuid4())
    s, body = save(a, [CRACK], image=photo, rid=rid)
    assert s == 409 and body["code"] == "duplicate_report" and body["existing_report_id"] == first["id"]
    assert not os.path.exists(os.path.join(api.UPLOAD_DIR, "reports", f"{rid}.jpg"))
    assert rows("SELECT 1 FROM road_reports WHERE id = ?", rid) == []
    # another user may report the same photo
    b, _ = login_token(be, bp)
    assert save(b, [CRACK], image=photo)[0] == 201
    # retrying the very same save (same id) is still safe
    s, again = save(a, [CRACK], image=photo, rid=first["id"])
    assert s == 201 and again["id"] == first["id"]


def test_failed_database_write_removes_the_photo(two_users, monkeypatch):
    (ae, ap), _ = two_users
    a, _ = login_token(ae, ap)

    def boom(*args, **kwargs):
        raise db.DBError("Database is busy.", 503)
    monkeypatch.setattr(db, "save_report", boom)
    rid = str(uuid.uuid4())
    s, body = save(a, [CRACK], rid=rid)
    assert s == 503
    assert not os.path.exists(os.path.join(api.UPLOAD_DIR, "reports", f"{rid}.jpg"))


def test_unauthenticated_and_unverified_cannot_save_analysis():
    s, body = save(None, [CRACK])
    assert s == 401
    db.create_user("unver@example.com", "Unver2024x", "U", verified=False)
    # even a correctly signed session token is refused while the account is unverified
    uid = db.get_user_row_by_email("unver@example.com")["id"]
    token = db.create_session(uid)
    assert call("GET", "/auth/me", token=token)[0] == 401
    assert save(token, [CRACK])[0] == 401


def test_migration_is_repeatable_and_keeps_users():
    before = rows("SELECT id, email, password_hash FROM users ORDER BY id")
    db.init_db()
    db.init_db()
    assert rows("SELECT id, email, password_hash FROM users ORDER BY id") == before
    cols = {r[0] for r in rows("SELECT column_name FROM information_schema.columns WHERE table_name = 'users'")}
    assert {"email_verified", "email_verified_at"} <= cols
    tables = {r[0] for r in rows("SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'")}
    assert {"auth_codes", "auth_sessions", "auth_events"} <= tables


# ── configuration helpers ─────────────────────────────────────────────────

class FakeSMTP:
    """A small SMTP server on localhost (several connections) that records every message it accepts.
    auth_ok=False answers AUTH with 535 like Gmail does for a wrong / non-app password."""

    def __init__(self, auth_ok=True):
        import socket
        import threading
        self.auth_ok = auth_ok
        self.messages, self.cmds = [], []
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(5)
        self.port = self.srv.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.srv.accept()
            except OSError:
                return
            try:
                self._session(conn)
            except OSError:
                pass
            finally:
                conn.close()

    def _session(self, conn):
        f = conn.makefile("rb")
        conn.sendall(b"220 fake ESMTP\r\n")
        while True:
            line = f.readline()
            if not line:
                return
            cmd = line.strip().upper()
            self.cmds.append(cmd.split(b" ")[0])
            if cmd.startswith(b"EHLO"):
                conn.sendall(b"250-fake\r\n250 AUTH PLAIN LOGIN\r\n")
            elif cmd.startswith(b"AUTH"):
                conn.sendall(b"235 ok\r\n" if self.auth_ok else b"535 5.7.8 Username and Password not accepted\r\n")
            elif cmd == b"DATA":
                conn.sendall(b"354 go\r\n")
                data = b""
                while True:
                    d = f.readline()
                    if d in (b".\r\n", b""):
                        break
                    data += d
                import email as _email
                import email.policy as _policy
                self.messages.append(_email.message_from_bytes(data, policy=_policy.default))
                conn.sendall(b"250 queued\r\n")
            elif cmd == b"QUIT":
                conn.sendall(b"221 bye\r\n")
                return
            else:
                conn.sendall(b"250 ok\r\n")

    def last_code(self):
        import re
        return re.search(r"\b(\d{6})\b", self.messages[-1].get_body(("plain",)).get_content()).group(1)

    def close(self):
        self.srv.close()


def use_smtp(monkeypatch, server, password="mailer-pass"):
    monkeypatch.setenv("ROADWATCH_EMAIL_BACKEND", "smtp")
    monkeypatch.setenv("ROADWATCH_SMTP_HOST", "127.0.0.1")
    monkeypatch.setenv("ROADWATCH_SMTP_PORT", str(server.port))
    monkeypatch.setenv("ROADWATCH_SMTP_SECURITY", "none")
    monkeypatch.setenv("ROADWATCH_SMTP_USER", "mailer-user")
    monkeypatch.setenv("ROADWATCH_SMTP_PASSWORD", password)
    monkeypatch.setenv("ROADWATCH_EMAIL_FROM", "RoadWatch <no-reply@roadwatch.test>")


def test_smtp_backend_sends_through_a_server(monkeypatch):
    server = FakeSMTP()
    use_smtp(monkeypatch, server)
    subject, text, html = mailer.login_code_email("Asha", "123456", 5)
    mailer.send("asha@example.com", subject, text, html)
    server.close()
    msg = server.messages[-1]
    assert b"AUTH" in server.cmds and b"RCPT" in server.cmds
    assert msg["Subject"] == "Your RoadWatch sign-in code" and msg["To"] == "asha@example.com"
    assert "no-reply@roadwatch.test" in msg["From"]


def test_login_and_resend_deliver_codes_over_smtp(monkeypatch, clock):
    """Issue 1 + 2 end to end: every code reaches the SMTP server; resend replaces the code; cooldown enforced."""
    register_verified("smtpflow@example.com", "Road2024x", "Smtp Flow")
    server = FakeSMTP()
    use_smtp(monkeypatch, server)
    s, ch = call("POST", "/auth/login", json_body={"email": "smtpflow@example.com", "password": "Road2024x"})
    assert s == 200 and ch["otp_required"] and ch["expires_in"] == 300
    assert len(server.messages) == 1 and server.messages[0]["To"] == "smtpflow@example.com"
    first = server.last_code()
    assert first not in json.dumps(ch)
    # resend: cooldown first, then a new code by email; the old one stops working
    s, body = call("POST", "/auth/login/resend", json_body={"challenge_id": ch["challenge_id"]})
    assert s == 429 and body["code"] == "resend_cooldown" and body["retry_after"] == auth.RESEND_COOLDOWN
    clock.advance(auth.RESEND_COOLDOWN + 1)
    s, body = call("POST", "/auth/login/resend", json_body={"challenge_id": ch["challenge_id"]})
    assert s == 200 and body == {"ok": True, "expires_in": 300, "resend_in": auth.RESEND_COOLDOWN}
    assert len(server.messages) == 2
    second = server.last_code()
    if second != first:
        s, body = verify(ch["challenge_id"], first)
        assert s == 400 and body["code"] == "otp_incorrect"
    # expired code -> 410, a new code after another resend works
    clock.advance(auth.LOGIN_CODE_TTL + 1)
    s, body = verify(ch["challenge_id"], second)
    assert s == 410 and body["code"] == "otp_expired"
    s, _ = call("POST", "/auth/login/resend", json_body={"challenge_id": ch["challenge_id"]})
    assert s == 200 and len(server.messages) == 3
    s, body = verify(ch["challenge_id"], server.last_code())
    assert s == 200 and body["token"]
    server.close()


def test_smtp_login_rejected_gives_503_no_session_and_a_clear_log(monkeypatch, caplog):
    register_verified("badsmtp@example.com", "Road2024x", "Bad Smtp")
    server = FakeSMTP(auth_ok=False)
    use_smtp(monkeypatch, server, password="s3cret-app-pass")
    caplog.set_level("INFO")
    s, body = call("POST", "/auth/login", json_body={"email": "badsmtp@example.com", "password": "Road2024x"})
    server.close()
    assert s == 503 and body["code"] == "email_failed" and "challenge_id" not in body and "token" not in body
    assert "SMTP login rejected" in caplog.text and "535" in caplog.text and "App Password" in caplog.text
    assert "s3cret-app-pass" not in caplog.text
    assert rows("SELECT 1 FROM auth_codes a JOIN users u ON u.id = a.user_id WHERE u.email = 'badsmtp@example.com'"
                " AND a.purpose = 'login' AND a.invalidated_at IS NULL AND a.consumed_at IS NULL") == []
    assert rows("SELECT 1 FROM auth_sessions s JOIN users u ON u.id = s.user_id"
                " WHERE u.email = 'badsmtp@example.com'") == []


def test_smtp_unreachable_server_reason(monkeypatch):
    import socket
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()                                              # nothing listens there now
    monkeypatch.setenv("ROADWATCH_EMAIL_BACKEND", "smtp")
    monkeypatch.setenv("ROADWATCH_SMTP_HOST", "127.0.0.1")
    monkeypatch.setenv("ROADWATCH_SMTP_PORT", str(port))
    monkeypatch.setenv("ROADWATCH_SMTP_SECURITY", "none")
    with pytest.raises(mailer.MailError) as exc:
        mailer.send("x@example.com", "s", "t")
    assert "Connection refused" in exc.value.reason


def test_smtp_security_follows_the_port(monkeypatch):
    monkeypatch.delenv("ROADWATCH_SMTP_SECURITY", raising=False)
    monkeypatch.setenv("ROADWATCH_SMTP_PORT", "465")
    assert mailer.smtp_settings()["security"] == "ssl"
    monkeypatch.setenv("ROADWATCH_SMTP_PORT", "587")
    assert mailer.smtp_settings()["security"] == "starttls"
    monkeypatch.delenv("ROADWATCH_SMTP_PORT", raising=False)
    monkeypatch.setenv("ROADWATCH_SMTP_SECURITY", "ssl")
    assert mailer.smtp_settings()["port"] == 465


def test_startup_report_names_missing_settings_and_hides_the_password(monkeypatch, tmp_path):
    monkeypatch.setenv("ROADWATCH_EMAIL_BACKEND", "smtp")
    monkeypatch.delenv("ROADWATCH_SMTP_HOST", raising=False)
    lines = " ".join(line for _, line in mailer.startup_report([], str(tmp_path / "missing.env")))
    assert "ROADWATCH_SMTP_HOST is not set" in lines and "No settings file" in lines
    monkeypatch.setenv("ROADWATCH_SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("ROADWATCH_SMTP_USER", "me@example.com")
    monkeypatch.setenv("ROADWATCH_SMTP_PASSWORD", "top-secret-value")
    report = mailer.startup_report(["ROADWATCH_SMTP_HOST"], str(tmp_path / "missing.env"))
    text = " ".join(line for _, line in report)
    assert "top-secret-value" not in text and "password set" in text
    monkeypatch.setenv("ROADWATCH_EMAIL_BACKEND", "file")
    assert "NOT sent" in " ".join(line for _, line in mailer.startup_report([]))


def test_file_backend_logs_that_nothing_was_sent_without_the_code(monkeypatch, tmp_path, caplog):
    monkeypatch.setenv("ROADWATCH_EMAIL_BACKEND", "file")
    monkeypatch.setenv("ROADWATCH_DEV_OUTBOX", str(tmp_path))
    caplog.set_level("INFO")
    subject, text, html = mailer.login_code_email("A", "654321", 5)
    mailer.send("someone@example.com", subject, text, html)
    assert "NOT sent" in caplog.text and "654321" not in caplog.text and "someone@" not in caplog.text
    assert len(list(tmp_path.iterdir())) == 1


def test_auth_routes_exist_and_answer_json():
    """Issue 2 regression: every auth route the frontend calls is registered (no plain-text 404)."""
    for path in ("/auth/register", "/auth/verify-email", "/auth/verify-email/resend", "/auth/login",
                 "/auth/login/verify", "/auth/login/resend", "/auth/logout"):
        s, body = call("POST", path, json_body={})
        assert s != 404 and isinstance(body, dict), (path, s, body)
    s, body = call("POST", "/auth/login/resend", json_body={"challenge_id": None})
    assert s == 410 and body["code"] == "challenge_closed"


def test_envfile_loads_without_overriding(tmp_path, monkeypatch):
    import envfile
    p = tmp_path / ".env"
    p.write_text('# comment\nRW_TEST_A=1\nexport RW_TEST_B="two words"\nRW_TEST_C=x # note\nRW_TEST_KEEP=file\n')
    monkeypatch.setenv("RW_TEST_KEEP", "real")
    for k in ("RW_TEST_A", "RW_TEST_B", "RW_TEST_C"):
        monkeypatch.delenv(k, raising=False)
    assert envfile.load(str(p)) == ["RW_TEST_A", "RW_TEST_B", "RW_TEST_C"]
    assert (os.environ["RW_TEST_B"], os.environ["RW_TEST_C"], os.environ["RW_TEST_KEEP"]) == ("two words", "x", "real")
    for k in ("RW_TEST_A", "RW_TEST_B", "RW_TEST_C"):
        monkeypatch.delenv(k, raising=False)
