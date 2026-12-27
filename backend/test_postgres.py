"""
PostgreSQL-specific tests: schema, exact values, behaviour under simultaneous requests, settings, and the
SQLite -> PostgreSQL migration script. Run:  cd backend && python -m pytest -q   (see conftest.py)
"""

import json
import os
import sqlite3
import threading
import uuid

import pytest

import conftest
from test_api import CRACK, POTHOLE, call, code_in, jpeg_bytes, last_email, login_token, register_verified, save_analysis

import api  # noqa: E402
import auth  # noqa: E402
import db  # noqa: E402
import migrate_sqlite_to_postgres as mig  # noqa: E402
import pg  # noqa: E402


def rows(sql, *args):
    with db.connect() as conn:
        return conn.execute(sql, args).fetchall()


def together(n, fn):
    """Run fn(i) in n threads that start at the same moment; returns the results."""
    gate, out = threading.Barrier(n), [None] * n

    def run(i):
        gate.wait()
        out[i] = fn(i)
    threads = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    return out


def account(password="Road2024x"):
    email = f"u{uuid.uuid4().hex[:10]}@example.com"
    register_verified(email, password, "Test Person")
    return email, login_token(email, password)[0]


# ── schema and values ──────────────────────────────────────────────────────

def test_all_tables_keys_and_indexes_exist():
    tables = {r[0] for r in rows("SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'")}
    assert set(db.TABLES) <= tables and len(db.TABLES) == 10
    fks = {(r[0], r[1]) for r in rows(
        "SELECT conrelid::regclass::text, pg_get_constraintdef(oid) FROM pg_constraint WHERE contype = 'f'")}
    assert fks == {
        ("road_reports", "FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE SET NULL"),
        ("road_reports", "FOREIGN KEY (road_area_id) REFERENCES road_areas(id) ON DELETE SET NULL"),
        ("damage_detections", "FOREIGN KEY (report_id) REFERENCES road_reports(id) ON DELETE CASCADE"),
        ("quality_history", "FOREIGN KEY (road_area_id) REFERENCES road_areas(id) ON DELETE CASCADE"),
        ("quality_history", "FOREIGN KEY (report_id) REFERENCES road_reports(id) ON DELETE CASCADE"),
        ("report_votes", "FOREIGN KEY (report_id) REFERENCES road_reports(id) ON DELETE CASCADE"),
        ("notifications", "FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE"),
        ("auth_codes", "FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE"),
        ("auth_sessions", "FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE")}
    # every column and index of the SQLite database is still there
    old = sqlite3.connect(":memory:")
    old.executescript(open(os.path.join(db.HERE, "test_sqlite_schema.sql")).read())
    indexes = {r[0] for r in rows("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'")}
    for name, kind in old.execute("SELECT name, type FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall():
        if kind == "index":
            assert name in indexes
            continue
        new = {r[0]: (r[1] == "NO", r[2]) for r in rows(
            "SELECT column_name, is_nullable, column_default FROM information_schema.columns WHERE table_name = ?", name)}
        for _, col, _, notnull, default, pk in old.execute(f"PRAGMA table_info({name})").fetchall():
            assert col in new, f"{name}.{col}"
            assert new[col][0] == bool(notnull or pk), f"{name}.{col} nullability"
            assert (new[col][1] is None) == (default is None), f"{name}.{col} default"


def test_coordinates_and_scores_keep_full_precision():
    _, token = account()
    lat, lng = 18.123456789012345, 73.98765432109876
    s, r = save_analysis(token, lat, lng, [POTHOLE])
    assert s == 201 and (r["latitude"], r["longitude"]) == (lat, lng)
    assert "row_seq" not in r and r["created_at"].endswith("+00:00")
    history = call("GET", f"/road-areas/{r['road_area_id']}")[1]["history"]
    assert history and "row_seq" not in history[0]


def test_email_is_unique_whatever_the_case():
    email, _ = account()
    assert db.get_user_row_by_email(email.upper())["email"] == email
    with pytest.raises(Exception) as exc:
        with db.connect() as conn:
            conn.execute("UPDATE users SET email = ? WHERE id = (SELECT id FROM users WHERE email <> ? LIMIT 1)",
                         (email.upper(), email))
    assert "users_email_key" in str(exc.value)


def test_search_ignores_case_and_takes_backslashes_literally():
    _, token = account()
    s, r = save_analysis(token, 17.11, 74.11, [CRACK], place="C:\\Quarry Lane")
    assert s == 201
    for term in ("quarry%20LANE", "c%3A%5Cquarry"):
        assert [x["id"] for x in call("GET", "/reports", query=f"search={term}")[1]["items"]] == [r["id"]]


def test_nul_characters_do_not_break_a_save():
    s, r = call("POST", "/reports", form={"data": json.dumps({"kind": "manual", "name": "A\x00B", "location": "X"})})
    assert s == 201 and r["name"] == "AB"


def test_failed_transaction_leaves_nothing_behind():
    before = rows("SELECT COUNT(*) FROM auth_events")[0][0]
    with pytest.raises(ZeroDivisionError):
        with db.connect() as conn:
            conn.execute("INSERT INTO auth_events (key, kind, at) VALUES ('x', 'y', 1)")
            1 / 0
    assert rows("SELECT COUNT(*) FROM auth_events")[0][0] == before


def test_data_and_sessions_survive_a_restart():
    _, token = account()
    s, r = save_analysis(token, 17.21, 74.21, [CRACK])
    pg.dispose()                                   # as after a restart: every connection is new
    db.check_ready()
    assert call("GET", "/auth/me", token=token)[0] == 200
    assert call("GET", f"/reports/{r['id']}", token=token)[1]["road_quality_score"] == r["road_quality_score"]


# ── simultaneous requests ──────────────────────────────────────────────────

def test_simultaneous_reports_share_one_patch_with_correct_counts():
    _, token = account()
    photos = [jpeg_bytes() for _ in range(8)]

    def save(i):
        data = {"kind": "analysis", "id": str(uuid.uuid4()), "latitude": 16.5, "longitude": 75.5, "location": "Race Road",
                "location_source": "exif_gps", "is_public": True, "detections": [CRACK]}
        return call("POST", "/reports", form={"data": json.dumps(data)},
                    files={"image": ("r.jpg", photos[i], "image/jpeg")}, token=token)
    out = together(8, save)
    assert [s for s, _ in out] == [201] * 8
    areas = {r["road_area_id"] for _, r in out}
    assert len(areas) == 1
    assert call("GET", f"/road-areas/{areas.pop()}")[1]["report_count"] == 8


def test_double_click_saves_once():
    _, token = account()
    photo, rid = jpeg_bytes(), str(uuid.uuid4())
    data = {"kind": "analysis", "id": rid, "latitude": 16.6, "longitude": 75.6, "detections": [CRACK]}
    out = together(5, lambda i: call("POST", "/reports", form={"data": json.dumps(data)},
                                     files={"image": ("r.jpg", photo, "image/jpeg")}, token=token))
    assert {s for s, _ in out} == {201} and {r["id"] for _, r in out} == {rid}
    assert rows("SELECT COUNT(*) FROM damage_detections WHERE report_id = ?", rid)[0][0] == 1
    assert os.path.isfile(os.path.join(api.UPLOAD_DIR, "reports", f"{rid}.jpg"))


def test_simultaneous_wrong_codes_cannot_pass_the_attempt_limit():
    email, _ = account()
    _, ch = call("POST", "/auth/login", json_body={"email": email, "password": "Road2024x"})
    right = code_in(last_email(email))
    wrong = [f"{(int(right) + 1 + i) % 1000000:06d}" for i in range(12)]
    out = together(12, lambda i: call("POST", "/auth/login/verify",
                                      json_body={"challenge_id": ch["challenge_id"], "code": wrong[i]}))
    assert sum(b["code"] == "otp_incorrect" for _, b in out) == auth.MAX_ATTEMPTS - 1
    assert rows("SELECT attempts FROM auth_codes WHERE id = ?", ch["challenge_id"])[0][0] == auth.MAX_ATTEMPTS
    s, body = call("POST", "/auth/login/verify", json_body={"challenge_id": ch["challenge_id"], "code": right})
    assert s == 429 and "token" not in body


def test_a_code_gives_one_session_even_if_sent_twice_at_once():
    email, _ = account()
    _, ch = call("POST", "/auth/login", json_body={"email": email, "password": "Road2024x"})
    code = code_in(last_email(email))
    out = together(6, lambda i: call("POST", "/auth/login/verify",
                                     json_body={"challenge_id": ch["challenge_id"], "code": code}))
    assert sorted(s for s, _ in out) == [200] + [409] * 5


def test_simultaneous_registration_creates_one_account():
    email = f"same{uuid.uuid4().hex[:8]}@example.com"
    out = together(6, lambda i: call("POST", "/auth/register",
                                     json_body={"email": email, "password": "Road2024x", "full_name": "S"}))
    assert {s for s, _ in out} <= {201, 409} and 201 in {s for s, _ in out}
    assert rows("SELECT COUNT(*) FROM users WHERE email = ?", email)[0][0] == 1


# ── settings ───────────────────────────────────────────────────────────────

def test_database_address_rules(monkeypatch):
    monkeypatch.delenv("DATABASE_URL")
    with pytest.raises(pg.ConfigError, match="not set"):
        pg.database_url()
    monkeypatch.setenv("DATABASE_URL", "sqlite:///roadwatch.db")
    with pytest.raises(pg.ConfigError, match="postgresql"):
        pg.database_url()
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p%40ss@db.example.com/roadwatch")
    url = pg.database_url()
    assert url.drivername == "postgresql+psycopg" and url.password == "p@ss" and url.query["sslmode"] == "require"
    assert "p@ss" not in pg.describe() and "p%40ss" not in pg.describe()
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:p@postgres:5432/roadwatch")
    assert "sslmode" not in pg.database_url().query            # private Docker network
    monkeypatch.setenv("ROADWATCH_ENV", "production")
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:p@203.0.113.5/roadwatch?sslmode=disable")
    with pytest.raises(pg.ConfigError, match="sslmode"):
        pg.database_url()
    monkeypatch.delenv("ROADWATCH_SECRET")
    with pytest.raises(pg.ConfigError, match="ROADWATCH_SECRET"):
        api.check_settings()


def test_each_environment_has_its_own_file(tmp_path, monkeypatch):
    import envfile
    monkeypatch.setattr(envfile, "HERE", str(tmp_path))
    (tmp_path / ".env").write_text("RW_A=base\nRW_B=base\n")
    (tmp_path / ".env.production").write_text("RW_A=prod\n")
    for k in ("RW_A", "RW_B"):
        monkeypatch.setenv(k, "x")
        monkeypatch.delenv(k)
    monkeypatch.setenv("ROADWATCH_ENV", "production")
    envfile.load()
    assert (os.environ.pop("RW_A"), os.environ.pop("RW_B")) == ("prod", "base")


def test_unreachable_database_gives_503_without_details(monkeypatch):
    pg.dispose()
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://someone:hunter2@127.0.0.1:1/roadwatch")
    try:
        s, body = call("GET", "/reports")
    finally:
        pg.dispose()
    assert s == 503 and body["code"] == "database_unavailable"
    assert "hunter2" not in json.dumps(body) and "127.0.0.1" not in json.dumps(body)


# ── migrations and the SQLite copy (each test gets its own empty database) ──

@pytest.fixture
def empty_db(monkeypatch):
    pg.dispose()
    monkeypatch.setenv("DATABASE_URL", conftest.create_database())
    yield
    pg.dispose()


@pytest.fixture
def new_db(empty_db):
    pg.upgrade()


def test_starting_never_creates_or_changes_tables(empty_db):
    with pytest.raises(pg.ConfigError, match="db.py migrate"):
        db.check_ready()
    assert rows("SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = 'public'")[0][0] == 0
    db.init_db()
    db.init_db()
    db.check_ready()
    assert rows("SELECT version_num FROM alembic_version")[0][0] == pg.revisions()[1]


T = "2026-06-01T10:00:00.123+00:00"


def old_database(path, reports=3):
    conn = sqlite3.connect(path)
    conn.executescript(open(os.path.join(db.HERE, "test_sqlite_schema.sql")).read())
    conn.execute("INSERT INTO users (id, email, password_hash, role, created_at, updated_at, email_verified)"
                 " VALUES ('u1', 'Asha@Example.com', ?, 'admin', ?, '2026-06-01T15:30:00+05:30', 1)",
                 (db.hash_password("Road2024x"), T))
    conn.execute("INSERT INTO road_areas (id, road_name, centre_lat, centre_lng, report_count, created_at, updated_at)"
                 " VALUES ('a1', 'आळंदी Road', 18.123456789012345, 73.98765432109876, ?, ?, ?)", (reports, T, T))
    for i in range(reports):
        add_old_report(conn, i)
    conn.execute("INSERT INTO report_votes VALUES ('r0', 'd:device', -1, ?)", (T,))
    conn.execute("INSERT INTO notifications (id, user_id, title, created_at) VALUES ('n1', 'u1', 'Hi', ?)", (T,))
    conn.execute("INSERT INTO auth_codes (id, user_id, purpose, code_hash, expires_at, challenge_expires_at,"
                 " last_sent_at, created_at) VALUES ('c1', 'u1', 'login', 'h', 1790000000.123456, 1.5, 2.5, ?)", (T,))
    conn.execute("INSERT INTO auth_sessions (id, user_id, created_at, expires_at) VALUES ('s1', 'u1', ?, 4e9)", (T,))
    conn.executemany("INSERT INTO auth_events VALUES ('u1', 'login_failed', ?)", [(1.25,), (1.25,), (3.5,)])
    conn.commit()
    conn.close()


def add_old_report(conn, i, score=80.5):
    conn.execute("INSERT INTO road_reports (id, user_id, road_area_id, image_url, road_quality_score, capture_time,"
                 " created_at, updated_at) VALUES (?, 'u1', 'a1', ?, ?, '2026:06:01 09:59', ?, ?)",
                 (f"r{i}", f"/uploads/reports/r{i}.jpg", score, T, T))
    conn.execute("INSERT INTO damage_detections (id, report_id, damage_type, confidence, severity, created_at)"
                 " VALUES (?, ?, 'pothole', 0.1, 'high', ?)", (f"d{i}", f"r{i}", T))
    conn.execute("INSERT INTO quality_history (id, road_area_id, report_id, quality_score, quality_category,"
                 " condition_label, map_color, report_date, created_at) VALUES (?, 'a1', ?, ?, 'Good', 'Good', '#0', ?, ?)",
                 (f"h{i}", f"r{i}", score, T, T))


def counts():
    return {t: rows(f"SELECT COUNT(*) FROM {t}")[0][0] for t in db.TABLES}


def run(path, *extra):
    return mig.main(["--sqlite", str(path), "--log-file", str(path) + ".log", *extra])


def test_copy_is_complete_exact_and_repeatable(new_db, tmp_path):
    path = tmp_path / "roadwatch.db"
    old_database(path)
    original = mig.file_hash(path)
    assert run(path, "--dry-run") == 0 and sum(counts().values()) == 0
    assert run(path) == 0
    expected = {"users": 1, "road_areas": 1, "road_reports": 3, "damage_detections": 3, "quality_history": 3,
                "report_votes": 1, "notifications": 1, "auth_codes": 1, "auth_sessions": 1, "auth_events": 3}
    assert counts() == expected
    assert run(path) == 0 and counts() == expected               # again: no duplicates
    assert run(path, "--verify-only") == 0
    assert mig.file_hash(path) == original
    user = db.authenticate("asha@example.com", "Road2024x")      # same id, same password, email in any case
    assert user["id"] == "u1" and user["role"] == "admin" and user["created_at"] == T
    assert rows("SELECT updated_at FROM users")[0][0] == "2026-06-01T10:00:00.000+00:00"     # same moment, in UTC
    a = db.get_area("a1")
    assert (a["centre_lat"], a["centre_lng"], a["road_name"]) == (18.123456789012345, 73.98765432109876, "आळंदी Road")
    assert rows("SELECT expires_at FROM auth_codes")[0][0] == 1790000000.123456
    assert rows("SELECT capture_time FROM road_reports LIMIT 1")[0][0] == "2026:06:01 09:59"
    # a new row sorts after the copied ones
    with db.connect() as conn:
        conn.execute("INSERT INTO road_reports (id, created_at, updated_at) VALUES ('new', ?, ?)", (T, T))
    assert rows("SELECT id FROM road_reports ORDER BY created_at DESC, row_seq DESC LIMIT 1")[0][0] == "new"


def test_repeat_run_adds_only_new_reports_and_updates_the_patch(new_db, tmp_path):
    path = tmp_path / "roadwatch.db"
    old_database(path, reports=1)
    assert run(path) == 0
    conn = sqlite3.connect(path)
    add_old_report(conn, 7, score=20.0)
    conn.commit()
    conn.close()
    assert run(path) == 0
    a = db.get_area("a1")
    assert counts()["road_reports"] == 2 and a["report_count"] == 2 and a["current_quality_score"] == 20.0


def test_copy_from_an_older_version_without_newer_columns(new_db, tmp_path):
    path = tmp_path / "roadwatch.db"
    old_database(path)
    conn = sqlite3.connect(path)
    for sql in ("DROP TABLE auth_codes", "DROP TABLE auth_sessions", "DROP TABLE auth_events", "DROP TABLE report_votes",
                "ALTER TABLE users DROP COLUMN email_verified", "ALTER TABLE road_areas DROP COLUMN name_locked"):
        conn.execute(sql)
    conn.commit()
    conn.close()
    assert run(path) == 0
    assert counts()["road_reports"] == 3
    assert rows("SELECT email_verified FROM users")[0][0] == 0 and db.get_area("a1")["name_locked"] == 0


@pytest.mark.parametrize("damage", [
    "UPDATE road_reports SET created_at = 'yesterday' WHERE id = 'r2'",                   # value that cannot be converted
    "UPDATE damage_detections SET report_id = 'gone' WHERE id = 'd1'",                    # orphaned row
    "CREATE TABLE extra_stuff (id TEXT)",                                                 # table that would be lost
    "ALTER TABLE users ADD COLUMN phone TEXT",                                            # column that would be lost
])
def test_problems_stop_the_copy_and_change_nothing(new_db, tmp_path, damage):
    path = tmp_path / "roadwatch.db"
    old_database(path)
    conn = sqlite3.connect(path)
    conn.execute(damage)
    conn.commit()
    conn.close()
    assert run(path) == 1
    assert sum(counts().values()) == 0


def test_copy_does_not_run_into_a_database_already_in_use(new_db, tmp_path):
    path = tmp_path / "roadwatch.db"
    old_database(path)
    db.create_user("someone@example.com", "Road2024x", "New Person")
    assert run(path) == 1 and counts()["users"] == 1
    assert run(path, "--allow-new-rows") == 0 and counts()["users"] == 2
    # a deleted report is not brought back by a normal repeat run
    db.delete_report("r0", {"id": "u1", "role": "admin"})
    assert run(path) == 1 and counts()["road_reports"] == 2


def test_same_email_registered_again_is_reported(new_db, tmp_path):
    path = tmp_path / "roadwatch.db"
    old_database(path)
    db.create_user("asha@example.com", "Road2024x", "Again")
    assert run(path, "--allow-new-rows") == 1 and counts()["road_reports"] == 0


def test_photos_are_copied_and_missing_ones_reported(new_db, tmp_path, monkeypatch):
    path, old, new = tmp_path / "roadwatch.db", tmp_path / "old", tmp_path / "new"
    old_database(path)
    (old / "reports").mkdir(parents=True)
    for i in range(2):                                         # r2.jpg is missing
        (old / "reports" / f"r{i}.jpg").write_bytes(jpeg_bytes())
    monkeypatch.setenv("ROADWATCH_UPLOADS", str(new))
    assert run(path, "--copy-uploads-from", str(old)) == 0
    assert sorted(p.name for p in (new / "reports").iterdir()) == ["r0.jpg", "r1.jpg"]
    text = (tmp_path / "roadwatch.db.log").read_text()
    assert "2 of 3 photo links" in text and "Report r2" in text
