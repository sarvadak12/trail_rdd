"""
RoadWatch sign-up email verification and sign-in codes (two-factor by email).

Two separate processes, both backed by the auth_codes table in db.py:

  1. Email verification (once, after registering)
       register()            -> account stored UNVERIFIED, email with a 6-digit code + one-click link
       verify_email()        -> code or link token; marks the account verified
       resend_verification() -> new code + link (the previous ones stop working)

  2. Sign-in code (every sign-in)
       start_login()   -> email + password checked; account must be verified; a 6-digit code is emailed and an
                          opaque challenge id is returned. NO session exists yet.
       verify_login()  -> challenge id + code; on success, and only then, a server-side session is created
       resend_login()  -> new code for the same challenge (the previous code stops working)

Security rules (all enforced here, on the server):
  * codes come from `secrets` (CSPRNG); only HMAC-SHA256(server secret, purpose:id:code) is stored
  * sign-in code: valid 5 minutes, one successful use, 5 wrong attempts then the challenge is locked
  * resend cooldown 45 s (configurable, kept within 30–60 s); at most 5 resends per challenge; a challenge
    lives at most 15 minutes; at most 10 code emails per account per hour
  * a new code always invalidates the previous one; a new sign-in invalidates older open sign-in challenges
  * codes never appear in API responses, logs or the frontend; generic errors for unknown emails
  * repeated wrong passwords for one email are slowed down (10 per 15 minutes)
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time
from urllib.parse import quote

import db
import mailer
import pg
from db import DBError


def _int_env(name: str, default: int, lo: int, hi: int) -> int:
    try:
        value = int(os.getenv(name) or default)
    except ValueError:
        value = default
    return max(lo, min(hi, value))


LOGIN_CODE_TTL = _int_env("ROADWATCH_OTP_TTL_SECONDS", 300, 60, 900)          # 5 minutes
VERIFY_CODE_TTL = _int_env("ROADWATCH_VERIFY_TTL_SECONDS", 900, 300, 86400)   # 15 minutes
RESEND_COOLDOWN = _int_env("ROADWATCH_OTP_RESEND_SECONDS", 45, 30, 60)
MAX_ATTEMPTS = _int_env("ROADWATCH_OTP_MAX_ATTEMPTS", 5, 3, 10)
MAX_RESENDS = 5                    # per challenge
CHALLENGE_TTL = 15 * 60            # a sign-in request (with its resends) expires after this
HOURLY_EMAIL_LIMIT = 10            # code emails per account per hour, per purpose
FAILED_LOGIN_LIMIT = 10            # wrong passwords per email per 15 minutes
FAILED_LOGIN_WINDOW = 15 * 60
CODE_DIGITS = 6


def clock() -> float:
    """Current time (a function so tests can move the clock)."""
    return time.time()


def app_url() -> str:
    return (os.getenv("ROADWATCH_APP_URL") or "http://localhost:5173").rstrip("/")


# ── helpers ────────────────────────────────────────────────────────────────

def new_code() -> str:
    return f"{secrets.randbelow(10 ** CODE_DIGITS):0{CODE_DIGITS}d}"


def _code_hash(purpose: str, row_id: str, code: str) -> str:
    return hmac.new(db._secret(), f"{purpose}:{row_id}:{code}".encode(), hashlib.sha256).hexdigest()


def _link_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _clean_code(code) -> str:
    code = "".join(str(code or "").split())
    if len(code) != CODE_DIGITS or not code.isdigit():
        raise DBError(f"Enter the {CODE_DIGITS}-digit code from the email.", 400, code="invalid_code_format")
    return code


def mask_email(email: str) -> str:
    local, _, domain = email.partition("@")
    shown = local[:2] if len(local) > 3 else local[:1]
    return f"{shown}{'•' * max(2, len(local) - len(shown))}@{domain}"


def _count_events(conn, key: str, kind: str, window: float) -> int:
    return conn.execute("SELECT COUNT(*) FROM auth_events WHERE key = ? AND kind = ? AND at > ?",
                        (key, kind, clock() - window)).fetchone()[0]


def _log_event(conn, key: str, kind: str) -> None:
    conn.execute("DELETE FROM auth_events WHERE at < ?", (clock() - 86400,))
    conn.execute("INSERT INTO auth_events (key, kind, at) VALUES (?, ?, ?)", (key, kind, clock()))


def _check_email_quota(conn, user_id: str, purpose: str) -> None:
    if _count_events(conn, user_id, f"send_{purpose}", 3600) >= HOURLY_EMAIL_LIMIT:
        raise DBError("Too many codes were requested for this account. Try again in an hour.", 429,
                      code="email_quota", retry_after=3600)


def _send(email: str, subject: str, text: str, html: str) -> bool:
    try:
        mailer.send(email, subject, text, html)
        return True
    except mailer.MailError:
        return False


def _issue(conn, user_id: str, purpose: str, ttl: int, with_link: bool) -> tuple[str, str, str | None]:
    """New code row; every open code of the same purpose for this user stops working. Returns (id, code, link)."""
    t = clock()
    conn.execute(
        "UPDATE auth_codes SET invalidated_at = ?, invalidated_reason = 'replaced'"
        " WHERE user_id = ? AND purpose = ? AND consumed_at IS NULL AND invalidated_at IS NULL",
        (db.now(), user_id, purpose))
    conn.execute("DELETE FROM auth_codes WHERE user_id = ? AND challenge_expires_at < ?", (user_id, t - 86400))
    row_id = secrets.token_urlsafe(32)
    code = new_code()
    link_token = secrets.token_urlsafe(32) if with_link else None
    conn.execute(
        "INSERT INTO auth_codes (id, user_id, purpose, code_hash, link_hash, attempts, send_count, expires_at,"
        " challenge_expires_at, last_sent_at, created_at) VALUES (?,?,?,?,?,0,1,?,?,?,?)",
        (row_id, user_id, purpose, _code_hash(purpose, row_id, code),
         _link_hash(link_token) if link_token else None,
         t + ttl, t + (CHALLENGE_TTL if purpose == "login" else ttl), t, db.now()))
    _log_event(conn, user_id, f"send_{purpose}")
    return row_id, code, link_token


def _reset_cooldown(row_id: str) -> None:
    """The email did not go out: let the person ask again straight away instead of waiting for the cooldown."""
    with db.connect() as conn:
        conn.execute("UPDATE auth_codes SET last_sent_at = 0 WHERE id = ?", (row_id,))


def _verification_link(token: str) -> str:
    return f"{app_url()}/verify-email?token={quote(token)}"


def _send_verification(user: dict, code: str, link_token: str) -> bool:
    subject, text, html = mailer.verification_email(user.get("full_name"), code, _verification_link(link_token),
                                                    VERIFY_CODE_TTL // 60)
    return _send(user["email"], subject, text, html)


def _latest_open(conn, user_id: str, purpose: str):
    return conn.execute(
        "SELECT * FROM auth_codes WHERE user_id = ? AND purpose = ? AND consumed_at IS NULL AND invalidated_at IS NULL"
        " ORDER BY created_at DESC, row_seq DESC LIMIT 1", (user_id, purpose)).fetchone()


def _cooldown_left(row) -> int:
    if row is None:
        return 0
    return max(0, int(round(row["last_sent_at"] + RESEND_COOLDOWN - clock())))


def _send_verification_if_allowed(user_row) -> dict:
    """Send a fresh verification code unless one went out within the cooldown. Returns {email_sent, resend_in}."""
    with db.connect() as conn:
        pg.lock(conn, f"codes:{user_row['id']}")     # requests at the same moment: one code, one email
        left = _cooldown_left(_latest_open(conn, user_row["id"], "verify_email"))
        if left:
            return {"email_sent": False, "resend_in": left, "cooldown": True}
        _check_email_quota(conn, user_row["id"], "verify_email")
        row_id, code, link = _issue(conn, user_row["id"], "verify_email", VERIFY_CODE_TTL, with_link=True)
    sent = _send_verification(db.public_user(user_row), code, link)
    if not sent:
        _reset_cooldown(row_id)
        return {"email_sent": False, "resend_in": 0}
    return {"email_sent": sent, "resend_in": RESEND_COOLDOWN}


# ── 1. registration + email verification ──────────────────────────────────

def register(email, password, full_name) -> dict:
    """Create an unverified account and email it a verification code + link."""
    email = db.validate_email(email)
    db.validate_password(password)
    full_name = db.validate_full_name(full_name)

    row = db.get_user_row_by_email(email)
    if row is not None:
        if row["email_verified"]:
            raise DBError("An account with this email already exists. Log in instead.", 409, code="email_taken")
        with db.connect() as conn:
            has_reports = conn.execute("SELECT 1 FROM road_reports WHERE user_id = ? LIMIT 1",
                                       (row["id"],)).fetchone() is not None
            if has_reports:
                # An older account with saved reports: never overwrite it. Signing in sends its owner a code.
                raise DBError("This email is registered but not verified yet. Log in to receive a verification "
                              "code.", 409, code="email_not_verified", email=email)
            # Unverified and empty (e.g. registered with a typo'd password and never verified): the new details
            # replace the old ones. Whoever verifies the email decides; no session ever existed for it.
            conn.execute("UPDATE users SET password_hash = ?, full_name = ?, updated_at = ? WHERE id = ?",
                         (db.hash_password(password), full_name, db.now(), row["id"]))
        row = db.get_user_row_by_email(email)
    else:
        db.create_user(email, password, full_name, verified=False)
        row = db.get_user_row_by_email(email)

    sent = _send_verification_if_allowed(row)
    return {"status": "verification_required", "email": email, "email_sent": sent["email_sent"],
            "resend_in": sent["resend_in"], "expires_in": VERIFY_CODE_TTL}


def resend_verification(email) -> dict:
    """New verification code + link. Same answer whether or not the email exists (no account probing)."""
    email = db.normalise_email(email)
    generic = {"ok": True, "resend_in": RESEND_COOLDOWN, "expires_in": VERIFY_CODE_TTL}
    row = db.get_user_row_by_email(email) if email else None
    if row is None or row["email_verified"]:
        return generic
    result = _send_verification_if_allowed(row)
    if result.get("cooldown"):
        raise DBError(f"Please wait {result['resend_in']} seconds before requesting another code.", 429,
                      code="resend_cooldown", retry_after=result["resend_in"])
    if not result["email_sent"]:
        raise DBError("The verification email could not be sent. Please try again in a moment.", 503,
                      code="email_failed")
    return generic


def _consume_verification(conn, row) -> None:
    cur = conn.execute("UPDATE auth_codes SET consumed_at = ? WHERE id = ? AND consumed_at IS NULL", (db.now(), row["id"]))
    if cur.rowcount != 1:
        raise DBError("This verification code has already been used.", 409, code="code_used")
    conn.execute("UPDATE users SET email_verified = 1, email_verified_at = COALESCE(email_verified_at, ?),"
                 " updated_at = ? WHERE id = ?", (db.now(), db.now(), row["user_id"]))


def verify_email(email=None, code=None, token=None) -> dict:
    """Verify with the emailed link token, or with email + 6-digit code."""
    if token:
        if not isinstance(token, str) or len(token) > 200:
            raise DBError("This verification link is not valid.", 400, code="invalid_link")
        with db.connect() as conn:
            row = conn.execute("SELECT * FROM auth_codes WHERE link_hash = ? AND purpose = 'verify_email'",
                               (_link_hash(token),)).fetchone()
            if row is None:
                raise DBError("This verification link is not valid.", 400, code="invalid_link")
            if row["consumed_at"]:
                raise DBError("This verification link has already been used. You can log in.", 409, code="link_used")
            user = conn.execute("SELECT email_verified FROM users WHERE id = ?", (row["user_id"],)).fetchone()
            if user is not None and user["email_verified"]:
                raise DBError("This email is already verified. You can log in.", 409, code="already_verified")
            if row["invalidated_at"]:
                raise DBError("This link was replaced by a newer email. Use the latest link or code.", 410,
                              code="link_replaced")
            if row["expires_at"] < clock():
                raise DBError("This verification link has expired. Request a new one.", 410, code="link_expired")
            _consume_verification(conn, row)
        return {"verified": True}

    email = db.normalise_email(email)
    code = _clean_code(code)
    with db.connect() as conn:
        user = conn.execute("SELECT id, email_verified FROM users WHERE email = ?", (email,)).fetchone()
        if user is not None:
            pg.lock(conn, f"codes:{user['id']}")
        if user is None:
            raise DBError("That code is not correct.", 400, code="otp_incorrect")
        if user["email_verified"]:
            raise DBError("This email is already verified. You can log in.", 409, code="already_verified")
        row = conn.execute("SELECT * FROM auth_codes WHERE user_id = ? AND purpose = 'verify_email'"
                           " ORDER BY created_at DESC, row_seq DESC LIMIT 1 FOR UPDATE", (user["id"],)).fetchone()
        result = _check_code(conn, row, "verify_email", code)
        if result is None:
            _consume_verification(conn, row)
            return {"verified": True}
    raise result


def _check_code(conn, row, purpose: str, code: str) -> DBError | None:
    """None when the code is right (caller consumes it); otherwise the error to raise AFTER the commit.

    Errors are returned, not raised, so the attempt counter written here is committed with the connection.
    """
    if row is None:
        return DBError("There is no active code. Request a new one.", 400, code="no_active_code")
    if row["consumed_at"]:
        return DBError("This code has already been used.", 409, code="code_used")
    if row["invalidated_at"]:
        if row["invalidated_reason"] == "too_many_attempts":
            return DBError("Too many incorrect codes. Request a new one.", 429, code="too_many_attempts")
        return DBError("This code was replaced by a newer one. Use the latest email.", 410, code="code_replaced")
    if row["expires_at"] < clock() or row["challenge_expires_at"] < clock():
        return DBError("This code has expired. Request a new one.", 410, code="otp_expired")
    if row["attempts"] >= MAX_ATTEMPTS:
        return DBError("Too many incorrect codes. Request a new one.", 429, code="too_many_attempts")
    if hmac.compare_digest(row["code_hash"], _code_hash(purpose, row["id"], code)):
        return None
    attempts = row["attempts"] + 1
    conn.execute("UPDATE auth_codes SET attempts = ? WHERE id = ?", (attempts, row["id"]))
    if attempts >= MAX_ATTEMPTS:
        conn.execute("UPDATE auth_codes SET invalidated_at = ?, invalidated_reason = 'too_many_attempts' WHERE id = ?",
                     (db.now(), row["id"]))
        return DBError("Too many incorrect codes. This code no longer works.", 429, code="too_many_attempts")
    left = MAX_ATTEMPTS - attempts
    return DBError(f"That code is not correct. {left} attempt{'s' if left != 1 else ''} left.", 400,
                   code="otp_incorrect", attempts_left=left)


# ── 2. sign-in with a one-time code ───────────────────────────────────────

def start_login(email, password) -> dict:
    """Check the password; email a sign-in code. Returns a challenge, never a session."""
    key = db.normalise_email(email)
    with db.connect() as conn:
        if key and _count_events(conn, key, "login_failed", FAILED_LOGIN_WINDOW) >= FAILED_LOGIN_LIMIT:
            raise DBError("Too many failed sign-in attempts. Try again in 15 minutes.", 429,
                          code="login_locked", retry_after=FAILED_LOGIN_WINDOW)
    try:
        user = db.authenticate(email, password)
    except DBError:
        if key:
            with db.connect() as conn:
                _log_event(conn, key, "login_failed")
        raise

    if not user["email_verified"]:
        sent = _send_verification_if_allowed(db.get_user_row_by_email(user["email"]))
        raise DBError("Verify your email address before logging in. We sent a verification code to your inbox."
                      if sent["email_sent"] else
                      "Verify your email address before logging in. Use the latest verification email, or request "
                      "a new one.", 403, code="email_not_verified", email=user["email"],
                      email_sent=sent["email_sent"], resend_in=sent["resend_in"])

    with db.connect() as conn:
        pg.lock(conn, f"codes:{user['id']}")
        _check_email_quota(conn, user["id"], "login")
        challenge_id, code, _ = _issue(conn, user["id"], "login", LOGIN_CODE_TTL, with_link=False)
    subject, text, html = mailer.login_code_email(user.get("full_name"), code, LOGIN_CODE_TTL // 60)
    if not _send(user["email"], subject, text, html):
        with db.connect() as conn:
            conn.execute("UPDATE auth_codes SET invalidated_at = ?, invalidated_reason = 'email_failed' WHERE id = ?",
                         (db.now(), challenge_id))
        raise DBError("We could not send your sign-in code. Please try again in a moment.", 503, code="email_failed")
    return {"otp_required": True, "challenge_id": challenge_id, "email": mask_email(user["email"]),
            "expires_in": LOGIN_CODE_TTL, "resend_in": RESEND_COOLDOWN, "max_attempts": MAX_ATTEMPTS}


def _login_row(conn, challenge_id):
    if not isinstance(challenge_id, str) or not challenge_id or len(challenge_id) > 100:
        return None
    # FOR UPDATE: guesses sent at the same moment are checked one after another, so each one counts as an attempt.
    return conn.execute("SELECT * FROM auth_codes WHERE id = ? AND purpose = 'login' FOR UPDATE",
                        (challenge_id,)).fetchone()


def verify_login(challenge_id, code, user_agent: str | None = None) -> dict:
    """Second step. Only a correct, unexpired, unused code creates a session."""
    code = _clean_code(code)
    with db.connect() as conn:
        row = _login_row(conn, challenge_id)
        if row is None:
            raise DBError("This sign-in request is not valid. Log in again.", 400, code="invalid_challenge")
        error = _check_code(conn, row, "login", code)
        if error is None:
            cur = conn.execute("UPDATE auth_codes SET consumed_at = ? WHERE id = ? AND consumed_at IS NULL",
                               (db.now(), row["id"]))
            if cur.rowcount != 1:
                error = DBError("This code has already been used.", 409, code="code_used")
    if error is not None:
        raise error
    user = db.get_user(row["user_id"])
    if not user or not user["email_verified"]:
        raise DBError("This account cannot sign in.", 403, code="account_unavailable")
    token = db.create_session(user["id"], user_agent)
    return {"token": token, "user": user}


def resend_login(challenge_id) -> dict:
    """New code for an open sign-in request. The previous code stops working."""
    with db.connect() as conn:
        row = _login_row(conn, challenge_id)
        if row is None or row["consumed_at"] or row["invalidated_at"] or row["challenge_expires_at"] < clock():
            raise DBError("This sign-in request has ended. Log in again.", 410, code="challenge_closed")
        left = _cooldown_left(row)
        if left:
            raise DBError(f"Please wait {left} seconds before requesting another code.", 429,
                          code="resend_cooldown", retry_after=left)
        if row["send_count"] > MAX_RESENDS:
            raise DBError("Too many codes were requested. Log in again.", 429, code="too_many_resends")
        _check_email_quota(conn, row["user_id"], "login")
        code = new_code()
        t = clock()
        conn.execute("UPDATE auth_codes SET code_hash = ?, attempts = 0, expires_at = ?, last_sent_at = ?,"
                     " send_count = send_count + 1 WHERE id = ?",
                     (_code_hash("login", row["id"], code), min(t + LOGIN_CODE_TTL, row["challenge_expires_at"]), t,
                      row["id"]))
        _log_event(conn, row["user_id"], "send_login")
        user = db.public_user(conn.execute("SELECT * FROM users WHERE id = ?", (row["user_id"],)).fetchone())
    subject, text, html = mailer.login_code_email(user.get("full_name"), code, LOGIN_CODE_TTL // 60)
    if not _send(user["email"], subject, text, html):
        _reset_cooldown(row["id"])
        raise DBError("We could not send a new code. Please try again in a moment.", 503, code="email_failed")
    return {"ok": True, "expires_in": LOGIN_CODE_TTL, "resend_in": RESEND_COOLDOWN}
