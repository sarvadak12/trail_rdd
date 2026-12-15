"""
RoadWatch storage layer — SQLite (one file: backend/roadwatch.db).

Replaces Supabase. Holds:
  users              accounts (email + salted PBKDF2 password hash, role user/admin)
  road_areas         road patches: every report within GROUP_RADIUS_M of a patch centre
  road_reports       one row per analysed / reported photo
  damage_detections  one row per detected defect
  quality_history    score timeline per road patch
  notifications      per-user messages (optional)

Geolocation: each report stores latitude/longitude. A new report joins the nearest
patch of the SAME ROAD whose centre is within that patch's grouping radius
(GROUP_RADIUS_M = 50 m for new patches; older patches keep the radius stored on
them). "Same road" means the same OpenStreetMap way or the same road name; reports
from a different road at the same spot (junction, flyover) start their own patch.
Otherwise a new patch is created at that point. Road names, their source
(osm / address_lookup / photo_stamp / user_entered / place_text / admin / unknown)
and the address come from osm_match.py. Admin-renamed names are locked.
Images are files on disk (backend/uploads/); the database stores their URL path.

Only the Python standard library is used. Command line (run inside backend/):
    python db.py make-admin you@example.com
    python db.py make-user you@example.com
    python db.py reset-password you@example.com NewPassword123
    python db.py verify-email you@example.com   mark an email address as verified (admin tool)
    python db.py migrate                     create missing tables / columns / indexes (safe to repeat)
    python db.py backfill-osm [limit]        OSM-match patches that have no OSM status yet (locked names kept)
    python db.py find-duplicates             list patches that look like duplicates (report only, no merge)
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

import osm_match
from scoring import canonical, score_to_category

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.getenv("ROADWATCH_DB", os.path.join(HERE, "roadwatch.db"))
GROUP_RADIUS_M = 50.0              # a segment is ~100 m of one road (50 m either side of its centre).
                                   # The schema default below (75.0) is never used: every insert passes this value.
TOKEN_TTL_S = int(float(os.getenv("ROADWATCH_SESSION_HOURS") or 168) * 3600)   # session length (default: one week)
TREND_THRESHOLD = 5.0              # score change treated as noise

_lock = threading.Lock()

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS users (
  id            TEXT PRIMARY KEY,
  email         TEXT NOT NULL UNIQUE COLLATE NOCASE,
  full_name     TEXT,
  password_hash TEXT NOT NULL,
  role          TEXT NOT NULL DEFAULT 'user' CHECK (role IN ('user', 'admin')),
  avatar_url    TEXT,
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS road_areas (
  id                     TEXT PRIMARY KEY,
  road_name              TEXT NOT NULL DEFAULT 'Unknown Road',
  city                   TEXT DEFAULT 'Unknown City',
  centre_lat             REAL NOT NULL,
  centre_lng             REAL NOT NULL,
  grouping_radius_meters REAL NOT NULL DEFAULT 75.0,
  current_quality_score  REAL DEFAULT 100.0,
  previous_quality_score REAL DEFAULT 100.0,
  condition_label        TEXT DEFAULT 'Good',
  trend_status           TEXT DEFAULT 'Insufficient data',
  first_observed_date    TEXT,
  latest_observed_date   TEXT,
  report_count           INTEGER NOT NULL DEFAULT 0,
  contributor_count      INTEGER NOT NULL DEFAULT 0,
  is_public              INTEGER NOT NULL DEFAULT 1,
  created_at             TEXT NOT NULL,
  updated_at             TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS road_areas_lat_idx ON road_areas (centre_lat, centre_lng);

CREATE TABLE IF NOT EXISTS road_reports (
  id                       TEXT PRIMARY KEY,
  user_id                  TEXT REFERENCES users(id) ON DELETE SET NULL,
  road_area_id             TEXT REFERENCES road_areas(id) ON DELETE SET NULL,
  image_url                TEXT,
  annotated_image_url      TEXT,
  image_hash               TEXT,
  latitude                 REAL,
  longitude                REAL,
  location_source          TEXT,
  location_accuracy_meters REAL,
  authenticity_status      TEXT,
  road_quality_score       REAL,
  quality_category         TEXT,
  processing_status        TEXT NOT NULL DEFAULT 'completed',
  status                   TEXT NOT NULL DEFAULT 'open',
  model_version            TEXT,
  scoring_version          TEXT,
  is_public                INTEGER NOT NULL DEFAULT 0,
  name                     TEXT,
  email                    TEXT,
  location                 TEXT,
  damage_type              TEXT,
  description              TEXT,
  confidence               REAL,
  detections               TEXT NOT NULL DEFAULT '[]',
  capture_time             TEXT,
  created_at               TEXT NOT NULL,
  updated_at               TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS road_reports_created_idx ON road_reports (created_at);
CREATE INDEX IF NOT EXISTS road_reports_area_idx    ON road_reports (road_area_id);
CREATE INDEX IF NOT EXISTS road_reports_user_idx    ON road_reports (user_id);

CREATE TABLE IF NOT EXISTS damage_detections (
  id                  TEXT PRIMARY KEY,
  report_id           TEXT NOT NULL REFERENCES road_reports(id) ON DELETE CASCADE,
  damage_type         TEXT NOT NULL,
  raw_class           TEXT,
  confidence          REAL NOT NULL,
  severity            TEXT NOT NULL,
  affected_area_ratio REAL DEFAULT 0.0,
  bbox                TEXT NOT NULL DEFAULT '[0,0,0,0]',
  created_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS damage_detections_report_idx ON damage_detections (report_id);

CREATE TABLE IF NOT EXISTS quality_history (
  id               TEXT PRIMARY KEY,
  road_area_id     TEXT NOT NULL REFERENCES road_areas(id) ON DELETE CASCADE,
  report_id        TEXT NOT NULL UNIQUE REFERENCES road_reports(id) ON DELETE CASCADE,
  quality_score    REAL NOT NULL,
  quality_category TEXT NOT NULL,
  condition_label  TEXT NOT NULL,
  map_color        TEXT NOT NULL,
  report_date      TEXT NOT NULL,
  damage_summary   TEXT,
  created_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS quality_history_area_idx ON quality_history (road_area_id, report_date);

CREATE TABLE IF NOT EXISTS report_votes (
  report_id  TEXT NOT NULL REFERENCES road_reports(id) ON DELETE CASCADE,
  voter      TEXT NOT NULL,           -- "u:<user id>" when signed in, otherwise "d:<device id>"
  value      INTEGER NOT NULL,        -- 1 = confirm, -1 = dispute
  created_at TEXT NOT NULL,
  PRIMARY KEY (report_id, voter)
);
CREATE INDEX IF NOT EXISTS report_votes_report_idx ON report_votes (report_id);

CREATE TABLE IF NOT EXISTS notifications (
  id         TEXT PRIMARY KEY,
  user_id    TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  title      TEXT,
  message    TEXT,
  type       TEXT,
  link       TEXT,
  is_read    INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);

-- One-time codes: email verification (code + link) and the sign-in OTP (see auth.py).
-- Only keyed hashes are stored, never the code or the link token itself.
CREATE TABLE IF NOT EXISTS auth_codes (
  id                   TEXT PRIMARY KEY,          -- also the sign-in "challenge id" handed to the browser
  user_id              TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  purpose              TEXT NOT NULL CHECK (purpose IN ('verify_email', 'login')),
  code_hash            TEXT NOT NULL,             -- HMAC-SHA256(server secret, purpose:id:code)
  link_hash            TEXT,                      -- SHA-256 of the verification-link token (verify_email only)
  attempts             INTEGER NOT NULL DEFAULT 0,
  send_count           INTEGER NOT NULL DEFAULT 1,
  expires_at           REAL NOT NULL,             -- epoch seconds: the current code
  challenge_expires_at REAL NOT NULL,             -- epoch seconds: the whole request (resends included)
  last_sent_at         REAL NOT NULL,
  consumed_at          TEXT,                      -- set once, by the one successful verification
  invalidated_at       TEXT,                      -- replaced by a newer code, or locked after too many attempts
  invalidated_reason   TEXT,
  created_at           TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS auth_codes_user_idx ON auth_codes (user_id, purpose, created_at);
CREATE INDEX IF NOT EXISTS auth_codes_link_idx ON auth_codes (link_hash);

-- Signed-in sessions. A token is only accepted while its session row exists, is not revoked and has not expired,
-- so logging out (or changing the password) really ends a session on the server.
CREATE TABLE IF NOT EXISTS auth_sessions (
  id           TEXT PRIMARY KEY,
  user_id      TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created_at   TEXT NOT NULL,
  expires_at   REAL NOT NULL,
  revoked_at   TEXT,
  user_agent   TEXT
);
CREATE INDEX IF NOT EXISTS auth_sessions_user_idx ON auth_sessions (user_id);

-- Rate-limit log: codes emailed and failed password attempts (no codes or passwords are stored here).
CREATE TABLE IF NOT EXISTS auth_events (
  key   TEXT NOT NULL,          -- user id or normalised email
  kind  TEXT NOT NULL,          -- send_verify_email | send_login | login_failed
  at    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS auth_events_idx ON auth_events (key, kind, at);
"""


class DBError(Exception):
    """Raised with a user-facing message and an HTTP status (+ an optional machine-readable code and extra fields)."""

    def __init__(self, message: str, status: int = 400, code: str | None = None, **extra):
        super().__init__(message)
        self.status = status
        self.code = code
        self.extra = extra


# ── connection ──────────────────────────────────────────────────────────────

def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def new_id() -> str:
    return str(uuid.uuid4())


@contextmanager
def connect():
    """One connection per operation; writes are serialised by a lock."""
    with _lock:
        conn = sqlite3.connect(DB_PATH, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        # WAL lets readers work while a write is in progress (several server processes share the file);
        # busy_timeout makes a second process wait for a write lock instead of failing.
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 30000")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


# Columns added after the first release. Added with ALTER TABLE ... ADD COLUMN (never dropped or rewritten),
# so existing rows, ids and relationships are untouched. NULL on old rows means "not recorded".
MIGRATIONS = {
    "road_areas": [
        ("name_source", "TEXT"),             # osm | address_lookup | photo_stamp | user_entered | place_text | admin | unknown
        ("name_reason", "TEXT"),             # why that source was used (fallback reason)
        ("name_locked", "INTEGER NOT NULL DEFAULT 0"),   # 1 = admin-renamed: automatic matching never changes it
        ("osm_status", "TEXT"),              # confirmed | ambiguous | unnamed_road | no_road_nearby | unavailable | disabled
        ("osm_reason", "TEXT"),
        ("osm_way_id", "TEXT"),              # set only for a reliable match (confirmed or unnamed_road)
        ("osm_highway", "TEXT"),
        ("osm_distance_m", "REAL"),
        ("locality", "TEXT"),
        ("district", "TEXT"),
        ("state", "TEXT"),
        ("postcode", "TEXT"),
        ("full_address", "TEXT"),
        ("renamed_by", "TEXT"),              # users.id of the admin who renamed it
        ("renamed_at", "TEXT"),
    ],
    "road_reports": [
        ("road_name", "TEXT"),               # road resolved for this photo (the patch name may differ)
        ("road_name_source", "TEXT"),
        ("osm_status", "TEXT"),
        ("osm_way_id", "TEXT"),
        ("address_json", "TEXT"),            # {locality, city, district, state, postcode, full_address}
    ],
    "users": [
        # Accounts that existed before email verification start unverified (0). Signing in sends them a
        # verification code first, so no one is locked out and no account is trusted without proof of the email.
        ("email_verified", "INTEGER NOT NULL DEFAULT 0"),
        ("email_verified_at", "TEXT"),
    ],
}


def _missing_columns(conn) -> list[tuple[str, str, str]]:
    missing = []
    for table, cols in MIGRATIONS.items():
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        missing += [(table, c, t) for c, t in cols if c not in have]
    return missing


def backup_db(reason: str = "backup") -> str | None:
    """Consistent copy of the database next to it (SQLite online backup). Returns the path."""
    if not os.path.exists(DB_PATH) or os.path.getsize(DB_PATH) == 0:
        return None
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = f"{os.path.splitext(DB_PATH)[0]}.{reason}-{stamp}.db"
    src = sqlite3.connect(DB_PATH)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return target


def migrate() -> list[str]:
    """Add missing columns. Safe to run any number of times; backs up the file first when it changes anything."""
    with _lock:
        conn = sqlite3.connect(DB_PATH)
        try:
            missing = _missing_columns(conn)
        finally:
            conn.close()
    if not missing:
        return []
    had_data = False
    with connect() as conn:
        had_data = conn.execute("SELECT COUNT(*) FROM road_areas").fetchone()[0] > 0 or \
            conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] > 0
    if had_data:
        path = backup_db("pre-migration")
        if path:
            print(f"RoadWatch: database backed up to {path} before adding columns.", file=sys.stderr)
    with connect() as conn:
        for table, col, decl in _missing_columns(conn):     # re-check inside the lock
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
    return [f"{t}.{c}" for t, c, _ in missing]


# Indexes on migrated columns (created after the columns exist; IF NOT EXISTS makes them safe to repeat).
POST_MIGRATION_INDEXES = (
    "CREATE INDEX IF NOT EXISTS road_areas_osm_way_idx ON road_areas (osm_way_id)",
    "CREATE INDEX IF NOT EXISTS road_reports_user_hash_idx ON road_reports (user_id, image_hash)",
)


def init_db() -> None:
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    with connect() as conn:
        conn.executescript(SCHEMA)
    migrate()
    with connect() as conn:
        for sql in POST_MIGRATION_INDEXES:
            conn.execute(sql)


# ── passwords & tokens ─────────────────────────────────────────────────────

_PBKDF2_ITER = 200_000


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, _PBKDF2_ITER)
    return f"pbkdf2_sha256${_PBKDF2_ITER}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, iters, salt_hex, digest_hex = stored.split("$")
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), int(iters))
        return hmac.compare_digest(digest.hex(), digest_hex)
    except Exception:
        return False


def _secret() -> bytes:
    env = os.getenv("ROADWATCH_SECRET")
    if env:
        return env.encode()
    path = os.path.join(HERE, ".roadwatch_secret")
    if not os.path.exists(path):
        with open(path, "w") as f:
            f.write(secrets.token_hex(32))
    with open(path) as f:
        return f.read().strip().encode()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(body: str) -> str:
    return _b64(hmac.new(_secret(), body.encode(), hashlib.sha256).digest())


def make_token(user_id: str, session_id: str, expires_at: float) -> str:
    """Signed bearer token for one server-side session (see create_session)."""
    body = _b64(json.dumps({"uid": user_id, "sid": session_id, "exp": int(expires_at)}).encode())
    return f"{body}.{_sign(body)}"


def _token_claims(token: str | None) -> dict | None:
    if not token or "." not in token or len(token) > 2048:
        return None
    body, sig = token.rsplit(".", 1)
    if not hmac.compare_digest(sig, _sign(body)):
        return None
    try:
        data = json.loads(_unb64(body))
    except Exception:
        return None
    if not isinstance(data, dict) or int(data.get("exp", 0)) < time.time():
        return None
    # Tokens from before sign-in codes existed carry no session id: they are no longer accepted,
    # so everyone signs in once more through email + password + OTP.
    if not data.get("uid") or not data.get("sid"):
        return None
    return data


def create_session(user_id: str, user_agent: str | None = None) -> str:
    """Start a session (only called after a successful sign-in code). Returns the bearer token."""
    sid = secrets.token_urlsafe(32)
    expires = time.time() + TOKEN_TTL_S
    with connect() as conn:
        conn.execute("DELETE FROM auth_sessions WHERE user_id = ? AND (expires_at < ? OR revoked_at IS NOT NULL)",
                     (user_id, time.time() - 30 * 24 * 3600))
        conn.execute("INSERT INTO auth_sessions (id, user_id, created_at, expires_at, user_agent) VALUES (?,?,?,?,?)",
                     (sid, user_id, now(), expires, (user_agent or "")[:200] or None))
    return make_token(user_id, sid, expires)


def read_session(token: str | None) -> dict | None:
    """{"uid", "sid"} for a live session of a verified account, otherwise None."""
    claims = _token_claims(token)
    if not claims:
        return None
    with connect() as conn:
        row = conn.execute(
            "SELECT s.user_id FROM auth_sessions s JOIN users u ON u.id = s.user_id"
            " WHERE s.id = ? AND s.revoked_at IS NULL AND s.expires_at > ? AND u.email_verified = 1",
            (claims["sid"], time.time())).fetchone()
    if row is None or row["user_id"] != claims["uid"]:
        return None
    return {"uid": claims["uid"], "sid": claims["sid"]}


def read_token(token: str | None) -> str | None:
    session = read_session(token)
    return session["uid"] if session else None


def revoke_session(session_id: str | None) -> None:
    if not session_id:
        return
    with connect() as conn:
        conn.execute("UPDATE auth_sessions SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL", (now(), session_id))


def revoke_user_sessions(user_id: str, keep_session_id: str | None = None) -> int:
    with connect() as conn:
        cur = conn.execute(
            "UPDATE auth_sessions SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL AND id IS NOT ?",
            (now(), user_id, keep_session_id))
        return cur.rowcount


# ── users ───────────────────────────────────────────────────────────────────

EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
                      r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$")


def normalise_email(email) -> str:
    return (email or "").strip().lower() if isinstance(email, str) else ""


def validate_email(email) -> str:
    email = normalise_email(email)
    if len(email) > 254 or not EMAIL_RE.match(email) or "." not in email.rsplit("@", 1)[-1]:
        raise DBError("Enter a valid email address.", code="invalid_email")
    return email


def validate_password(password) -> str:
    """New passwords: 8–128 characters with at least one letter and one digit. (Old passwords still sign in.)"""
    if not isinstance(password, str) or len(password) < 8:
        raise DBError("Password must be at least 8 characters.", code="weak_password")
    if len(password) > 128:
        raise DBError("Password must be at most 128 characters.", code="weak_password")
    if not re.search(r"[A-Za-z]", password) or not re.search(r"\d", password):
        raise DBError("Password must contain at least one letter and one number.", code="weak_password")
    return password


def validate_full_name(name) -> str:
    name = " ".join(name.split()) if isinstance(name, str) else ""
    if not name:
        raise DBError("Enter your full name.", code="invalid_name")
    if len(name) > 100:
        raise DBError("Full name must be at most 100 characters.", code="invalid_name")
    return name


def public_user(row) -> dict | None:
    if row is None:
        return None
    keys = row.keys()
    return {
        "id": row["id"],
        "email": row["email"],
        "full_name": row["full_name"],
        "role": row["role"],
        "avatar_url": row["avatar_url"],
        "created_at": row["created_at"],
        "email_verified": bool(row["email_verified"]) if "email_verified" in keys else False,
    }


def create_user(email: str, password: str, full_name: str | None = None, verified: bool = False) -> dict:
    """Insert an account (unverified unless `verified`). Registration goes through auth.register()."""
    email = validate_email(email)
    validate_password(password)
    full_name = validate_full_name(full_name)
    with connect() as conn:
        if conn.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
            raise DBError("An account with this email already exists.", 409, code="email_taken")
        # The very first account becomes admin, so a fresh install has one.
        is_first = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
        uid, ts = new_id(), now()
        conn.execute(
            "INSERT INTO users (id, email, full_name, password_hash, role, created_at, updated_at,"
            " email_verified, email_verified_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (uid, email, full_name, hash_password(password),
             "admin" if is_first else "user", ts, ts, 1 if verified else 0, ts if verified else None),
        )
        return public_user(conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone())


def get_user_row_by_email(email) -> sqlite3.Row | None:
    with connect() as conn:
        return conn.execute("SELECT * FROM users WHERE email = ?", (normalise_email(email),)).fetchone()


# A fixed hash so a wrong email costs the same time as a wrong password (no account probing by timing).
_DUMMY_HASH = None


def authenticate(email: str, password: str) -> dict:
    global _DUMMY_HASH
    row = get_user_row_by_email(email)
    if row is None:
        _DUMMY_HASH = _DUMMY_HASH or hash_password(secrets.token_hex(8))
        verify_password(password or "", _DUMMY_HASH)
        raise DBError("Invalid email or password.", 401, code="invalid_credentials")
    if not verify_password(password or "", row["password_hash"]):
        raise DBError("Invalid email or password.", 401, code="invalid_credentials")
    return public_user(row)


def mark_email_verified(user_id: str) -> dict:
    with connect() as conn:
        conn.execute("UPDATE users SET email_verified = 1, email_verified_at = COALESCE(email_verified_at, ?),"
                     " updated_at = ? WHERE id = ?", (now(), now(), user_id))
        return public_user(conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone())


def get_user(user_id: str | None) -> dict | None:
    if not user_id:
        return None
    with connect() as conn:
        return public_user(conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone())


def update_user(user_id: str, full_name=None, avatar_url=None) -> dict:
    with connect() as conn:
        if full_name is not None:
            conn.execute("UPDATE users SET full_name = ?, updated_at = ? WHERE id = ?",
                         (full_name.strip() or None, now(), user_id))
        if avatar_url is not None:
            conn.execute("UPDATE users SET avatar_url = ?, updated_at = ? WHERE id = ?",
                         (avatar_url.strip() or None, now(), user_id))
        return public_user(conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone())


def change_password(user_id: str, current: str, new: str, keep_session_id: str | None = None) -> None:
    """Change the password and sign out every other session of this account."""
    validate_password(new)
    with connect() as conn:
        row = conn.execute("SELECT password_hash FROM users WHERE id = ?", (user_id,)).fetchone()
        if row is None or not verify_password(current or "", row["password_hash"]):
            raise DBError("Current password is incorrect.", 401, code="wrong_password")
        conn.execute("UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?",
                     (hash_password(new), now(), user_id))
    revoke_user_sessions(user_id, keep_session_id)


def reset_password(email: str, new: str) -> dict:
    """Admin tool (command line): set a new password without the old one. Ends all of the account's sessions."""
    validate_password(new)
    with connect() as conn:
        cur = conn.execute("UPDATE users SET password_hash = ?, updated_at = ? WHERE email = ?",
                           (hash_password(new), now(), email.strip().lower()))
        if cur.rowcount == 0:
            raise DBError(f"No account with email {email}.", 404)
        user = public_user(conn.execute("SELECT * FROM users WHERE email = ?", (email.strip().lower(),)).fetchone())
    revoke_user_sessions(user["id"])
    return user


def admin_verify_email(email: str) -> dict:
    """Admin tool (command line): mark an address as verified, e.g. before email delivery is configured."""
    row = get_user_row_by_email(email)
    if row is None:
        raise DBError(f"No account with email {email}.", 404)
    return mark_email_verified(row["id"])


def list_users() -> list[dict]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM users ORDER BY created_at DESC").fetchall()
        counts = dict(conn.execute(
            "SELECT user_id, COUNT(*) FROM road_reports WHERE user_id IS NOT NULL GROUP BY user_id").fetchall())
    out = []
    for r in rows:
        u = public_user(r)
        u["report_count"] = counts.get(r["id"], 0)
        out.append(u)
    return out


def set_role(email: str, role: str) -> dict:
    if role not in ("user", "admin"):
        raise DBError("Role must be 'user' or 'admin'.")
    with connect() as conn:
        cur = conn.execute("UPDATE users SET role = ?, updated_at = ? WHERE email = ?",
                           (role, now(), email.strip().lower()))
        if cur.rowcount == 0:
            raise DBError(f"No account with email {email}.", 404)
        return public_user(conn.execute("SELECT * FROM users WHERE email = ?", (email.strip().lower(),)).fetchone())


# ── geolocation: road patches ──────────────────────────────────────────────

def haversine_m(lat1, lng1, lat2, lng2) -> float:
    """Great-circle distance in metres."""
    r = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def valid_coords(lat, lng) -> bool:
    return (lat is not None and lng is not None and -90 <= lat <= 90 and -180 <= lng <= 180
            and not (lat == 0 and lng == 0))


_ROAD_WORDS = {"road", "rd", "marg", "street", "st", "highway", "hwy", "lane", "ln", "path"}
# Words that show a comma-separated part is the road (used to find it inside a longer place name).
# Not stripped from the key: "X Flyover" and "X Road" are different roads.
_ROADISH = _ROAD_WORDS | {"flyover", "bridge", "chowk", "bypass", "expressway", "nh", "sh", "avenue", "ave"}


def _words(text) -> list[str]:
    return "".join(ch if ch.isalnum() else " " for ch in str(text or "").lower()).split()


def road_key(name) -> str | None:
    """
    'Karve Rd.' and 'karve road' -> 'karve'. None for unnamed roads.
    Older patches were named with the whole place text ("Sinhgad Rd, Nanded Fata, Pune");
    for those the part that names the road is used, so the locality does not split one road in two.
    """
    text = str(name or "")
    parts = [p.strip() for p in text.split(",") if p.strip() and not p.strip().replace("/", "").isdigit()]
    if len(parts) > 1:
        text = next((p for p in parts if any(w in _ROADISH for w in _words(p))), parts[0])
    words = [w for w in _words(text) if w not in _ROAD_WORDS]
    key = " ".join(words)
    return key if key and key not in ("unknown", "unnamed") else None


def _identity(road_name, way_id) -> tuple:
    return (way_id or None, road_key(road_name))


def _same_road(a: tuple, b: tuple):
    """True / False when both sides are known, None when one side has no road identity."""
    (way_a, key_a), (way_b, key_b) = a, b
    if way_a and way_b and way_a == way_b:
        return True
    if key_a and key_b:
        return key_a == key_b          # one road is often split into several OSM ways: the name decides
    if way_a and way_b:
        return False                   # two different unnamed ways
    return None


def find_or_create_area(conn, lat: float, lng: float, road_name=None, city=None, info: dict | None = None) -> str | None:
    """
    Patch for a new report. Distance alone is not enough: a report joins a patch within the radius only when
    it is the same road (same OSM way or same road name). When one side has no road identity:
      - an unnamed report joins an unnamed patch, or the nearest patch when only one road is around;
      - a named report joins an unnamed patch only when no other named road is within the radius
        (the patch then takes its name, unless an admin locked it).
    Existing patches are never merged here.
    """
    if not valid_coords(lat, lng):
        return None
    info = info or {}
    way = info.get("osm_way_id") if info.get("osm_status") in ("confirmed", "unnamed_road") else None
    mine = _identity(road_name, way)
    # Cheap bounding-box pre-filter (~0.01 deg is >1 km), then exact distance.
    rows = conn.execute(
        "SELECT id, centre_lat, centre_lng, grouping_radius_meters, road_name, osm_way_id FROM road_areas"
        " WHERE centre_lat BETWEEN ? AND ? AND centre_lng BETWEEN ? AND ?",
        (lat - 0.01, lat + 0.01, lng - 0.01, lng + 0.01),
    ).fetchall()
    near = []
    for c in rows:
        d = haversine_m(lat, lng, c["centre_lat"], c["centre_lng"])
        if d <= (c["grouping_radius_meters"] or GROUP_RADIUS_M):
            near.append((d, c, _identity(c["road_name"], c["osm_way_id"])))
    near.sort(key=lambda x: x[0])

    best = None
    same = [x for x in near if _same_road(mine, x[2]) is True]
    if same:
        best = same[0][1]["id"]
    elif near:
        unnamed = [x for x in near if not x[2][0] and not x[2][1]]
        if not mine[0] and not mine[1]:
            roads = {x[2] for x in near if x[2][0] or x[2][1]}
            if unnamed:
                best = unnamed[0][1]["id"]
            elif len(roads) == 1:
                best = near[0][1]["id"]          # only one road here: an unnamed photo belongs to it
        elif unnamed and not any(_same_road(mine, x[2]) is False for x in near):
            best = unnamed[0][1]["id"]
    if best:
        return best

    aid, ts = new_id(), now()
    conn.execute(
        "INSERT INTO road_areas (id, road_name, city, centre_lat, centre_lng, grouping_radius_meters,"
        " first_observed_date, latest_observed_date, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (aid, (road_name or "").strip() or "Unknown Road", (city or "").strip() or "Unknown City",
         lat, lng, GROUP_RADIUS_M, ts, ts, ts, ts),
    )
    _apply_identity(conn, aid, road_name, city, info, new_area=True)
    return aid


_ADDRESS_FIELDS = ("locality", "district", "state", "postcode", "full_address")


def _apply_identity(conn, area_id: str, road_name, city, info: dict, new_area: bool = False) -> None:
    """
    Record name source, OSM result and address on a patch.
      - Address parts only fill gaps (never overwrite what is stored).
      - The road name changes only when the patch is not admin-locked AND either it has no name yet,
        or the new name is an OSM-confirmed match for the same road while the stored one was not.
    """
    a = conn.execute("SELECT * FROM road_areas WHERE id = ?", (area_id,)).fetchone()
    if a is None:
        return
    sets, args = [], []
    for k in _ADDRESS_FIELDS:
        if info.get(k) and not a[k]:
            sets.append(f"{k} = ?"); args.append(info[k])
    if city and (not a["city"] or a["city"] == "Unknown City"):
        sets.append("city = ?"); args.append(city)

    locked = bool(a["name_locked"])
    new_name = (road_name or "").strip() or None
    src = info.get("name_source") or ("place_text" if new_name else "unknown")
    stored_key = road_key(a["road_name"])
    take_name = take_osm = False
    if not locked:
        if new_area:
            take_name = take_osm = True
        elif new_name and stored_key is None:
            take_name = take_osm = True                                   # unnamed patch learns its name
        elif src == "osm" and a["osm_status"] != "confirmed" and (
                road_key(new_name) == stored_key or (info.get("osm_way_id") and info.get("osm_way_id") == a["osm_way_id"])):
            take_name = take_osm = True                                   # same road, now OSM-confirmed
        elif a["osm_status"] in (None, "unavailable", "disabled") and info.get("osm_status") not in (
                None, "unavailable", "disabled"):
            take_osm = True                       # first real OSM result (earlier check failed or never ran)
            if src == "osm" and new_name and (stored_key is None or road_key(new_name) == stored_key):
                take_name = True
    if take_name:
        sets += ["road_name = ?", "name_source = ?", "name_reason = ?"]
        args += [new_name or "Unknown Road", src if new_name else "unknown", info.get("name_reason")]
    if take_osm:
        for k in ("osm_status", "osm_reason", "osm_way_id", "osm_highway", "osm_distance_m"):
            sets.append(f"{k} = ?"); args.append(info.get(k))
    if sets:
        conn.execute(f"UPDATE road_areas SET {', '.join(sets)}, updated_at = ? WHERE id = ?", args + [now(), area_id])


def rename_area(area_id: str, viewer: dict | None, road_name=None, city=None, locked=None) -> dict:
    """
    Admin only (checked here as well as in the API). Sets the name, records source = admin and locks it so
    automatic matching and backfills never overwrite it. locked=False hands the name back to automatic matching.
    """
    if not viewer:
        raise DBError("Sign in first.", 401)
    if viewer.get("role") != "admin":
        raise DBError("Only admins can rename road areas.", 403)
    with connect() as conn:
        # role is re-read from the database: a demoted admin's old token stops working at once
        row = conn.execute("SELECT role FROM users WHERE id = ?", (viewer.get("id"),)).fetchone()
        if row is None or row["role"] != "admin":
            raise DBError("Only admins can rename road areas.", 403)
        area = conn.execute("SELECT id FROM road_areas WHERE id = ?", (area_id,)).fetchone()
        if area is None:
            raise DBError("Road not found.", 404)
        sets, args = [], []
        if road_name is not None:
            name = " ".join(str(road_name).split())
            if not 2 <= len(name) <= 120:
                raise DBError("Road name must be 2 to 120 characters.")
            sets += ["road_name = ?", "name_source = 'admin'", "name_reason = ?", "name_locked = 1",
                     "renamed_by = ?", "renamed_at = ?"]
            args += [name, "Renamed by an admin.", viewer["id"], now()]
        if city is not None:
            c = " ".join(str(city).split())
            if len(c) > 120:
                raise DBError("City must be at most 120 characters.")
            sets.append("city = ?"); args.append(c or "Unknown City")
        if locked is not None and road_name is None:
            sets.append("name_locked = ?"); args.append(1 if locked else 0)
        if not sets:
            raise DBError("Send road_name, city or name_locked.")
        conn.execute(f"UPDATE road_areas SET {', '.join(sets)}, updated_at = ? WHERE id = ?", args + [now(), area_id])
    return get_area(area_id)


def rematch_area(area_id: str, viewer: dict | None) -> dict:
    """Admin only: run OSM matching again for a patch centre. A locked name is kept; OSM fields are refreshed."""
    if not viewer or viewer.get("role") != "admin":
        raise DBError("Only admins can re-check road areas.", 403 if viewer else 401)
    a = get_area(area_id)
    info = osm_match.resolve_location(a["centre_lat"], a["centre_lng"], {"location": None})
    with connect() as conn:
        _store_rematch(conn, area_id, info)
    return get_area(area_id)


def _store_rematch(conn, area_id: str, info: dict) -> None:
    a = conn.execute("SELECT * FROM road_areas WHERE id = ?", (area_id,)).fetchone()
    sets = [f"{k} = ?" for k in ("osm_status", "osm_reason", "osm_way_id", "osm_highway", "osm_distance_m")]
    args = [info.get(k) for k in ("osm_status", "osm_reason", "osm_way_id", "osm_highway", "osm_distance_m")]
    for k in _ADDRESS_FIELDS:
        if info.get(k) and not a[k]:
            sets.append(f"{k} = ?"); args.append(info[k])
    if info.get("city") and (not a["city"] or a["city"] == "Unknown City"):
        sets.append("city = ?"); args.append(info["city"])
    if not a["name_locked"] and info.get("road_name") and (
            info["name_source"] == "osm" or road_key(a["road_name"]) is None):
        sets += ["road_name = ?", "name_source = ?", "name_reason = ?"]
        args += [info["road_name"], info["name_source"], info["name_reason"]]
    conn.execute(f"UPDATE road_areas SET {', '.join(sets)}, updated_at = ? WHERE id = ?", args + [now(), area_id])


def backfill_osm(limit: int = 100) -> dict:
    """Command line: OSM-match patches not checked yet (or checked while OSM was off/unreachable).
    Backs up the database first. Locked (admin-renamed) names are never changed."""
    if not osm_match.enabled():
        raise DBError("OpenStreetMap lookups are turned off (ROADWATCH_OSM=0).")
    with connect() as conn:
        ids = [r[0] for r in conn.execute(
            "SELECT id FROM road_areas WHERE osm_status IS NULL OR osm_status IN ('unavailable', 'disabled')"
            " ORDER BY created_at LIMIT ?", (limit,)).fetchall()]
    if ids:
        backup_db("pre-backfill")
    done = {"checked": 0, "confirmed": 0}
    for aid in ids:
        a = get_area(aid)
        info = osm_match.resolve_location(a["centre_lat"], a["centre_lng"], {})
        with connect() as conn:
            _store_rematch(conn, aid, info)
        done["checked"] += 1
        done["confirmed"] += info["osm_status"] == "confirmed"
    return done


def find_duplicate_areas() -> list[dict]:
    """Report only: pairs of patches of the same road whose centres are within either radius. Nothing is merged."""
    with connect() as conn:
        rows = conn.execute("SELECT id, road_name, city, centre_lat, centre_lng, grouping_radius_meters,"
                            " osm_way_id, report_count FROM road_areas").fetchall()
    out = []
    for i, a in enumerate(rows):
        for b in rows[i + 1:]:
            d = haversine_m(a["centre_lat"], a["centre_lng"], b["centre_lat"], b["centre_lng"])
            if d > max(a["grouping_radius_meters"] or GROUP_RADIUS_M, b["grouping_radius_meters"] or GROUP_RADIUS_M):
                continue
            if _same_road(_identity(a["road_name"], a["osm_way_id"]), _identity(b["road_name"], b["osm_way_id"])):
                out.append({"a": a["id"], "a_name": a["road_name"], "a_reports": a["report_count"],
                            "b": b["id"], "b_name": b["road_name"], "b_reports": b["report_count"],
                            "distance_m": round(d, 1)})
    return out


def refresh_area(conn, area_id: str | None) -> None:
    """Recompute a patch's statistics from its reports (counts, scores, trend)."""
    if not area_id:
        return
    stats = conn.execute(
        "SELECT COUNT(*) n, COUNT(DISTINCT user_id) contributors, MIN(created_at) first_seen,"
        " MAX(created_at) last_seen FROM road_reports WHERE road_area_id = ?", (area_id,)
    ).fetchone()
    scores = [r[0] for r in conn.execute(
        "SELECT road_quality_score FROM road_reports WHERE road_area_id = ? AND road_quality_score IS NOT NULL"
        " ORDER BY created_at DESC, rowid DESC", (area_id,)).fetchall()]
    current = scores[0] if scores else None
    previous = scores[1] if len(scores) > 1 else current
    baseline = sum(scores[1:4]) / len(scores[1:4]) if len(scores) > 1 else None
    if current is None or baseline is None:
        trend = "Insufficient data"
    elif current - baseline < -TREND_THRESHOLD:
        trend = "Deteriorating"
    elif current - baseline > TREND_THRESHOLD:
        trend = "Improving"
    else:
        trend = "Stable"
    label = score_to_category(current)[0] if current is not None else "Good"
    conn.execute(
        "UPDATE road_areas SET report_count = ?, contributor_count = ?,"
        " first_observed_date = COALESCE(?, first_observed_date),"
        " latest_observed_date = COALESCE(?, latest_observed_date),"
        " current_quality_score = ?, previous_quality_score = ?, condition_label = ?, trend_status = ?,"
        " updated_at = ? WHERE id = ?",
        (stats["n"], stats["contributors"], stats["first_seen"], stats["last_seen"],
         current if current is not None else 100.0, previous if previous is not None else 100.0,
         label, trend, now(), area_id),
    )


# ── reports ────────────────────────────────────────────────────────────────

def _num(v):
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _text(v):
    return v.strip() if isinstance(v, str) and v.strip() else None


def save_report(data: dict, user: dict | None, image_path: str | None, scored: dict | None,
                resolved: dict | None = None) -> str:
    """
    Insert one report (+ its detections, road patch and history row).

    data    : fields sent by the frontend (see frontend/src/services/api.js)
    user    : signed-in user or None (anonymous manual report)
    image_path : URL path of the stored photo, e.g. "/uploads/reports/<id>.jpg"
    scored  : scoring.assess() result for analysed reports; None for manual reports
    resolved: osm_match.resolve_location() result (road name + source, OSM status, address). The API
              computes it before calling (network lookups stay outside the database lock). When None,
              it is built from the fields the app sent, without any network call.

    Safe to call twice with the same id (a retry or double click): the existing
    report is kept and its id returned.
    """
    rid = _text(data.get("id")) or new_id()
    try:
        uuid.UUID(rid)
    except ValueError:
        raise DBError("Invalid report id.")

    lat, lng = _num(data.get("latitude")), _num(data.get("longitude"))
    has_coords = valid_coords(lat, lng)
    source = _text(data.get("location_source")) or ("manual_location" if has_coords else "location_unavailable")
    authenticity = (
        {"browser_gps": "verified_gps", "exif_gps": "exif_unverified", "photo_ocr": "ocr_unverified"}.get(source, "manual_unverified")
        if has_coords else "no_location"
    )
    ts = now()
    if has_coords and resolved is None:
        resolved = osm_match.resolve_location(lat, lng, data, use_network=False)
    resolved = resolved or {}
    address = {k: resolved.get(k) for k in ("locality", "city", "district", "state", "postcode", "full_address")
               if resolved.get(k)}

    image_hash = _text(data.get("image_hash"))
    with connect() as conn:
        existing = conn.execute("SELECT user_id FROM road_reports WHERE id = ?", (rid,)).fetchone()
        if existing is not None:
            if existing["user_id"] != (user or {}).get("id"):
                raise DBError("A report with this id already exists.", 409)
            return rid
        dup = _duplicate_in(conn, (user or {}).get("id"), image_hash)
        if dup:
            raise DBError("You have already saved a report for this photo.", 409,
                          code="duplicate_report", existing_report_id=dup)

        area_id = None
        if has_coords:
            area_id = find_or_create_area(conn, lat, lng, resolved.get("road_name"), resolved.get("city"), resolved)
            _apply_identity(conn, area_id, resolved.get("road_name"), resolved.get("city"), resolved)

        detections = scored["breakdown"] if scored else []
        raw_dets = data.get("detections") if isinstance(data.get("detections"), list) else []
        top = max(detections, key=lambda d: d["deduct"]) if detections else None

        conn.execute(
            "INSERT INTO road_reports (id, user_id, road_area_id, image_url, image_hash, latitude, longitude,"
            " location_source, location_accuracy_meters, authenticity_status, road_quality_score,"
            " quality_category, processing_status, model_version, scoring_version, is_public, name, email,"
            " location, damage_type, description, confidence, detections, capture_time, created_at, updated_at,"
            " road_name, road_name_source, osm_status, osm_way_id, address_json)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                rid, (user or {}).get("id"), area_id, image_path, image_hash,
                lat if has_coords else None, lng if has_coords else None,
                source, _num(data.get("location_accuracy_meters")) if has_coords else None, authenticity,
                scored["quality_score"] if scored else None,
                scored["quality_category"] if scored else None,
                "completed", _text(data.get("model_version")),
                scored["scoring_version"] if scored else None,
                # anonymous reports are always public; signed-in users choose
                1 if (user is None or data.get("is_public")) else 0,
                _text(data.get("name")) or (user or {}).get("full_name"),
                _text(data.get("email")) or (user or {}).get("email"),
                _text(data.get("location")),
                top["damage_type"] if top else _text(data.get("damage_type")),
                _text(data.get("description")),
                top["confidence"] if top else None,
                json.dumps([
                    {"class_name": d["class_name"], "damage_type": d["damage_type"], "confidence": d["confidence"],
                     "severity": d["severity"], "affected_area_ratio": d["affected_area_ratio"],
                     "bbox": (raw_dets[d["index"]] or {}).get("bbox") if d["index"] < len(raw_dets) else None}
                    for d in detections
                ]),
                _text(data.get("capture_time")), ts, ts,
                resolved.get("road_name"), resolved.get("name_source") if has_coords else None,
                resolved.get("osm_status"), resolved.get("osm_way_id"),
                json.dumps(address) if address else None,
            ),
        )

        for d in detections:
            raw = raw_dets[d["index"]] if d["index"] < len(raw_dets) and isinstance(raw_dets[d["index"]], dict) else {}
            bbox = raw.get("bbox") if isinstance(raw.get("bbox"), list) else [0, 0, 0, 0]
            conn.execute(
                "INSERT INTO damage_detections (id, report_id, damage_type, raw_class, confidence, severity,"
                " affected_area_ratio, bbox, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (new_id(), rid, d["damage_type"], d["class_name"], d["confidence"], d["severity"],
                 d["affected_area_ratio"], json.dumps(bbox), ts),
            )

        if area_id and scored:
            score = scored["quality_score"]
            label, color = score_to_category(score)
            conn.execute(
                "INSERT INTO quality_history (id, road_area_id, report_id, quality_score, quality_category,"
                " condition_label, map_color, report_date, damage_summary, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (new_id(), area_id, rid, score, label, label, color, ts,
                 json.dumps({dt: sum(1 for x in detections if x["damage_type"] == dt)
                             for dt in {x["damage_type"] for x in detections}}), ts),
            )
        refresh_area(conn, area_id)
    return rid


def _duplicate_in(conn, user_id: str | None, image_hash: str | None) -> str | None:
    """Id of this user's earlier report of the same photo (same SHA-256), if any. Anonymous reports are not checked."""
    if not user_id or not image_hash:
        return None
    row = conn.execute("SELECT id FROM road_reports WHERE user_id = ? AND image_hash = ? LIMIT 1",
                       (user_id, image_hash)).fetchone()
    return row["id"] if row else None


def find_duplicate_report(user_id: str | None, image_hash: str | None) -> str | None:
    with connect() as conn:
        return _duplicate_in(conn, user_id, image_hash)


def report_owner(report_id: str) -> tuple[bool, str | None]:
    """(exists, user_id) for a report id, without any visibility filter. For ownership checks only."""
    with connect() as conn:
        row = conn.execute("SELECT user_id FROM road_reports WHERE id = ?", (report_id,)).fetchone()
    return (row is not None, row["user_id"] if row else None)


def _visible_clause(viewer: dict | None, alias: str = "r") -> tuple[str, list]:
    if viewer and viewer.get("role") == "admin":
        return "1=1", []
    if viewer:
        return f"({alias}.is_public = 1 OR {alias}.user_id = ?)", [viewer["id"]]
    return f"{alias}.is_public = 1", []


def _serialize_reports(conn, rows, voter: str | None = None, viewer: dict | None = None) -> list[dict]:
    """Rows shaped like the old Supabase query (report + profiles + road_areas + damage_detections).

    The reporter's email and the photo hash are personal data: only the report's owner and admins get them.
    """
    if not rows:
        return []
    ids = [r["id"] for r in rows]
    marks = ",".join("?" * len(ids))
    dets: dict[str, list] = {}
    for d in conn.execute(
        f"SELECT * FROM damage_detections WHERE report_id IN ({marks}) ORDER BY confidence DESC", ids
    ).fetchall():
        dets.setdefault(d["report_id"], []).append({
            "id": d["id"], "damage_type": d["damage_type"], "confidence": d["confidence"],
            "severity": d["severity"], "affected_area_ratio": d["affected_area_ratio"],
            "bbox": json.loads(d["bbox"] or "[0,0,0,0]"), "created_at": d["created_at"],
        })
    votes: dict[str, dict] = {}
    for v in conn.execute(
        f"SELECT report_id, SUM(value = 1) AS c, SUM(value = -1) AS d FROM report_votes"
        f" WHERE report_id IN ({marks}) GROUP BY report_id", ids
    ).fetchall():
        votes[v["report_id"]] = {"confirms": int(v["c"] or 0), "disputes": int(v["d"] or 0)}
    mine: dict[str, int] = {}
    if voter:
        for v in conn.execute(
            f"SELECT report_id, value FROM report_votes WHERE voter = ? AND report_id IN ({marks})", [voter] + ids
        ).fetchall():
            mine[v["report_id"]] = v["value"]
    out = []
    for r in rows:
        item = {k: r[k] for k in r.keys()
                if k not in ("full_name", "area_road_name", "area_city", "area_name_source", "area_osm_status",
                             "address_json")}
        item["address"] = json.loads(r["address_json"]) if r["address_json"] else None
        item["votes"] = {**votes.get(r["id"], {"confirms": 0, "disputes": 0}), "mine": mine.get(r["id"], 0)}
        item["is_public"] = bool(r["is_public"])
        item["detections"] = json.loads(r["detections"] or "[]")
        item["profiles"] = {"full_name": r["full_name"]} if r["user_id"] else None
        item["road_areas"] = {"road_name": r["area_road_name"], "city": r["area_city"],
                              "name_source": r["area_name_source"], "osm_status": r["area_osm_status"]} \
            if r["road_area_id"] else None
        item["damage_detections"] = dets.get(r["id"], [])
        owner = bool(viewer) and r["user_id"] is not None and r["user_id"] == viewer.get("id")
        item["is_owner"] = owner
        if not (owner or (viewer or {}).get("role") == "admin"):
            item.pop("email", None)
            item.pop("image_hash", None)
        out.append(item)
    return out


_REPORT_SELECT = (
    "SELECT r.*, u.full_name, a.road_name AS area_road_name, a.city AS area_city,"
    " a.name_source AS area_name_source, a.osm_status AS area_osm_status FROM road_reports r"
    " LEFT JOIN users u ON u.id = r.user_id"
    " LEFT JOIN road_areas a ON a.id = r.road_area_id"
)

_SORTABLE = {"created_at", "road_quality_score", "quality_category", "updated_at"}


def list_reports(viewer: dict | None, f: dict) -> tuple[list[dict], int]:
    where, args = _visible_clause(viewer)
    clauses, params = [where], list(args)
    if f.get("quality_category"):
        clauses.append("r.quality_category = ?"); params.append(f["quality_category"])
    if f.get("status"):
        clauses.append("r.processing_status = ?"); params.append(f["status"])
    if f.get("road_area_id"):
        clauses.append("r.road_area_id = ?"); params.append(f["road_area_id"])
    if f.get("has_location"):
        clauses.append("r.latitude IS NOT NULL AND r.longitude IS NOT NULL")
    if f.get("mine"):
        if viewer and viewer.get("id"):
            clauses.append("r.user_id = ?"); params.append(viewer["id"])
        else:
            clauses.append("0 = 1")          # "my reports" without a signed-in user: none (not everyone's)
    if f.get("search"):
        term = f"%{f['search'].strip()}%"
        clauses.append("(a.road_name LIKE ? OR a.city LIKE ? OR r.location LIKE ? OR r.description LIKE ?)")
        params += [term] * 4
    if f.get("damage_type"):
        clauses.append("EXISTS (SELECT 1 FROM damage_detections d WHERE d.report_id = r.id AND d.damage_type = ?)"
                       " OR r.damage_type = ?")
        clauses[-1] = f"({clauses[-1]})"
        params += [canonical(f["damage_type"])] * 2
    where_sql = " WHERE " + " AND ".join(clauses)

    sort = (f.get("sort") or "-created_at").strip()
    col = sort.lstrip("-")
    direction = "DESC" if sort.startswith("-") or f.get("order") == "desc" else "ASC"
    if f.get("order") == "asc":
        direction = "ASC"
    if col == "votes":   # community score: confirms minus disputes
        order_expr = "(SELECT COALESCE(SUM(v.value), 0) FROM report_votes v WHERE v.report_id = r.id)"
    else:
        order_expr = f"r.{col if col in _SORTABLE else 'created_at'}"
    if col == "road_quality_score":   # unrated reports go last either way
        order_expr = f"(r.road_quality_score IS NULL) ASC, {order_expr}"

    limit = max(1, min(int(f.get("limit") or 50), 5000))
    page = max(1, int(f.get("page") or 1))
    with connect() as conn:
        total = conn.execute(
            "SELECT COUNT(*) FROM road_reports r LEFT JOIN road_areas a ON a.id = r.road_area_id" + where_sql, params
        ).fetchone()[0]
        rows = conn.execute(
            f"{_REPORT_SELECT}{where_sql} ORDER BY {order_expr} {direction}, r.rowid {direction} LIMIT ? OFFSET ?",
            params + [limit, (page - 1) * limit],
        ).fetchall()
        return _serialize_reports(conn, rows, f.get("voter"), viewer), total


def get_report(report_id: str, viewer: dict | None, voter: str | None = None) -> dict:
    where, args = _visible_clause(viewer)
    with connect() as conn:
        rows = conn.execute(f"{_REPORT_SELECT} WHERE r.id = ? AND {where}", [report_id] + args).fetchall()
        items = _serialize_reports(conn, rows, voter, viewer)
    if not items:
        raise DBError("Report not found.", 404)
    return items[0]


def vote_report(report_id: str, viewer: dict | None, voter: str | None, value) -> dict:
    """Confirm (1), dispute (-1) or clear (0) a vote. One vote per person (or device) per report."""
    if not voter:
        raise DBError("Could not identify the voter.", 400)
    try:
        value = int(value)
    except (TypeError, ValueError):
        raise DBError("Vote must be 1, -1 or 0.")
    if value not in (1, -1, 0):
        raise DBError("Vote must be 1, -1 or 0.")
    get_report(report_id, viewer)   # 404 unless the viewer can see this report
    with connect() as conn:
        if value == 0:
            conn.execute("DELETE FROM report_votes WHERE report_id = ? AND voter = ?", [report_id, voter])
        else:
            conn.execute(
                "INSERT INTO report_votes (report_id, voter, value, created_at) VALUES (?, ?, ?, ?)"
                " ON CONFLICT(report_id, voter) DO UPDATE SET value = excluded.value, created_at = excluded.created_at",
                [report_id, voter, value, now()],
            )
    return get_report(report_id, viewer, voter)["votes"]


def delete_report(report_id: str, viewer: dict | None) -> str | None:
    """Returns the image path so the caller can delete the file."""
    if not viewer:
        raise DBError("Sign in first.", 401)
    with connect() as conn:
        row = conn.execute("SELECT user_id, road_area_id, image_url FROM road_reports WHERE id = ?",
                           (report_id,)).fetchone()
        if row is None:
            raise DBError("Report not found.", 404)
        if viewer.get("role") != "admin" and row["user_id"] != viewer["id"]:
            raise DBError("You can only delete your own reports.", 403)
        conn.execute("DELETE FROM road_reports WHERE id = ?", (report_id,))
        refresh_area(conn, row["road_area_id"])
        return row["image_url"]


def update_report(report_id: str, viewer: dict | None, changes: dict) -> dict:
    if not viewer:
        raise DBError("Sign in first.", 401)
    allowed = {"status", "is_public", "description", "location"}
    sets = {k: v for k, v in changes.items() if k in allowed}
    if "is_public" in sets:
        sets["is_public"] = 1 if sets["is_public"] else 0
    with connect() as conn:
        row = conn.execute("SELECT user_id FROM road_reports WHERE id = ?", (report_id,)).fetchone()
        if row is None:
            raise DBError("Report not found.", 404)
        if viewer.get("role") != "admin" and row["user_id"] != viewer["id"]:
            raise DBError("You can only change your own reports.", 403)
        if sets:
            cols = ", ".join(f"{k} = ?" for k in sets)
            conn.execute(f"UPDATE road_reports SET {cols}, updated_at = ? WHERE id = ?",
                         list(sets.values()) + [now(), report_id])
    return get_report(report_id, viewer)


def list_detections(viewer: dict | None, f: dict) -> list[dict]:
    where, args = _visible_clause(viewer)
    clauses, params = [where], list(args)
    if f.get("damage_type"):
        clauses.append("d.damage_type = ?"); params.append(canonical(f["damage_type"]))
    if f.get("severity"):
        clauses.append("d.severity = ?"); params.append(f["severity"])
    limit = max(1, min(int(f.get("limit") or 100), 10000))
    with connect() as conn:
        rows = conn.execute(
            "SELECT d.*, r.latitude, r.longitude, r.created_at AS report_created_at, a.road_name"
            " FROM damage_detections d JOIN road_reports r ON r.id = d.report_id"
            " LEFT JOIN road_areas a ON a.id = r.road_area_id"
            f" WHERE {' AND '.join(clauses)} ORDER BY d.created_at DESC LIMIT ?", params + [limit]
        ).fetchall()
    return [{
        "id": d["id"], "report_id": d["report_id"], "damage_type": d["damage_type"],
        "confidence": d["confidence"], "severity": d["severity"],
        "affected_area_ratio": d["affected_area_ratio"], "bbox": json.loads(d["bbox"] or "[0,0,0,0]"),
        "created_at": d["created_at"],
        "road_reports": {"id": d["report_id"], "latitude": d["latitude"], "longitude": d["longitude"],
                         "road_areas": {"road_name": d["road_name"]} if d["road_name"] else None},
    } for d in rows]


def _area_dict(r) -> dict:
    a = {k: r[k] for k in r.keys()}
    a["is_public"] = bool(a["is_public"])
    return a


def list_areas(with_reports: bool = False, limit: int = 200) -> list[dict]:
    sql = "SELECT * FROM road_areas"
    if with_reports:
        sql += " WHERE report_count > 0"
    sql += " ORDER BY latest_observed_date DESC LIMIT ?"
    with connect() as conn:
        return [_area_dict(r) for r in conn.execute(sql, (max(1, min(limit, 2000)),)).fetchall()]


def get_area(area_id: str) -> dict:
    with connect() as conn:
        r = conn.execute("SELECT * FROM road_areas WHERE id = ?", (area_id,)).fetchone()
    if r is None:
        raise DBError("Road not found.", 404)
    return _area_dict(r)


def area_history(area_id: str) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM quality_history WHERE road_area_id = ? ORDER BY report_date, rowid", (area_id,)).fetchall()
    out = []
    for r in rows:
        h = {k: r[k] for k in r.keys()}
        h["damage_summary"] = json.loads(h["damage_summary"] or "{}")
        out.append(h)
    return out


def list_notifications(user: dict | None) -> list[dict]:
    if not user:
        return []
    with connect() as conn:
        rows = conn.execute("SELECT * FROM notifications WHERE user_id = ? ORDER BY created_at DESC LIMIT 50",
                            (user["id"],)).fetchall()
    return [{**{k: r[k] for k in r.keys()}, "is_read": bool(r["is_read"])} for r in rows]


def user_stats(user_id: str) -> dict:
    with connect() as conn:
        reports = conn.execute("SELECT COUNT(*) FROM road_reports WHERE user_id = ?", (user_id,)).fetchone()[0]
        dets = conn.execute(
            "SELECT COUNT(*) FROM damage_detections d JOIN road_reports r ON r.id = d.report_id WHERE r.user_id = ?",
            (user_id,)).fetchone()[0]
    return {"reports": reports, "detections": dets}


# ── command line ────────────────────────────────────────────────────────────

if __name__ == "__main__":
    init_db()
    try:
        if len(sys.argv) == 3 and sys.argv[1] in ("make-admin", "make-user"):
            u = set_role(sys.argv[2], "admin" if sys.argv[1] == "make-admin" else "user")
            print(f"{u['email']} is now {u['role']}.")
        elif len(sys.argv) == 3 and sys.argv[1] == "verify-email":
            u = admin_verify_email(sys.argv[2])
            print(f"{u['email']} is now verified.")
        elif len(sys.argv) == 2 and sys.argv[1] == "migrate":
            print("Database is up to date (tables, columns and indexes checked; nothing was deleted).")
        elif len(sys.argv) == 4 and sys.argv[1] == "reset-password":
            u = reset_password(sys.argv[2], sys.argv[3])
            print(f"Password changed for {u['email']}.")
        elif len(sys.argv) in (2, 3) and sys.argv[1] == "backfill-osm":
            print(backfill_osm(int(sys.argv[2]) if len(sys.argv) == 3 else 100))
        elif len(sys.argv) == 2 and sys.argv[1] == "find-duplicates":
            pairs = find_duplicate_areas()
            for p in pairs:
                print(f"{p['distance_m']:>6} m  {p['a_name']} ({p['a_reports']} reports, {p['a']})"
                      f"  <->  {p['b_name']} ({p['b_reports']} reports, {p['b']})")
            print(f"{len(pairs)} possible duplicate pair(s). Nothing was merged.")
        else:
            print(__doc__)
    except DBError as exc:
        print(f"Error: {exc}")
        sys.exit(1)
