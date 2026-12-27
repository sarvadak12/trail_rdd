"""
Copy an existing RoadWatch SQLite database (roadwatch.db) into PostgreSQL.

    python migrate_sqlite_to_postgres.py --dry-run            check everything, change nothing
    python migrate_sqlite_to_postgres.py                      copy and verify
    python migrate_sqlite_to_postgres.py --verify-only        compare the two databases again
    python migrate_sqlite_to_postgres.py --copy-uploads-from /old/uploads     also copy the photos

Options: --sqlite FILE (default backend/roadwatch.db), --log-file FILE, --allow-new-rows (see below).
The target is DATABASE_URL (environment or backend/.env). Run "python db.py migrate" first to create the tables.

What it guarantees:
  * The SQLite file is only read. The copy works from a snapshot, so the original is never locked or changed.
  * Everything happens in one transaction. Every copied row is read back and compared field by field with the
    original; it is committed only when all of them match. After any error PostgreSQL is exactly as it was.
  * Safe to run again: rows that are already there (same id) are left alone, never duplicated or overwritten.
  * If PostgreSQL already holds rows that SQLite does not, the new app is in use. Copying again could bring back
    reports deleted since, so it stops unless you pass --allow-new-rows.
  * ids, password hashes, timestamps, scores and coordinates are kept.

Exit code: 0 = done and verified, 1 = stopped (nothing was changed).
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import os
import shutil
import sqlite3
import sys
import tempfile
from collections import Counter
from datetime import datetime, timezone

import envfile

envfile.load()
import db  # noqa: E402
import pg  # noqa: E402

log = logging.getLogger("migrate")

# Parents before children. table: primary key ([] = none)
KEYS = {"users": ["id"], "road_areas": ["id"], "road_reports": ["id"], "damage_detections": ["id"],
        "quality_history": ["id"], "report_votes": ["report_id", "voter"], "notifications": ["id"],
        "auth_codes": ["id"], "auth_sessions": ["id"], "auth_events": []}
RELATIONS = [("road_reports", "user_id", "users"), ("road_reports", "road_area_id", "road_areas"),
             ("damage_detections", "report_id", "road_reports"), ("quality_history", "road_area_id", "road_areas"),
             ("quality_history", "report_id", "road_reports"), ("report_votes", "report_id", "road_reports"),
             ("notifications", "user_id", "users"), ("auth_codes", "user_id", "users"),
             ("auth_sessions", "user_id", "users")]
BATCH = 500


class Stop(Exception):
    """A problem the person has to look at. Nothing is committed."""


# ── reading SQLite ──────────────────────────────────────────────────────────

def file_hash(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def open_snapshot(path: str, folder: str) -> sqlite3.Connection:
    """A consistent copy of the SQLite database, opened from a temporary folder (includes unsaved WAL changes)."""
    if not os.path.isfile(path) or os.path.getsize(path) == 0:
        raise Stop(f"No SQLite database at {path}. Use --sqlite to say where it is.")
    copy = os.path.join(folder, "snapshot.db")
    dst = sqlite3.connect(copy)
    src = sqlite3.connect(f"file:{_uri(path)}?mode=ro", uri=True)
    try:
        try:
            src.backup(dst)
        except sqlite3.OperationalError:
            # A WAL-mode database on a read-only disk cannot be opened in place: open a plain copy of its files.
            src.close()
            plain = os.path.join(folder, "source.db")
            shutil.copyfile(path, plain)
            if os.path.exists(path + "-wal"):
                shutil.copyfile(path + "-wal", plain + "-wal")
            src = sqlite3.connect(plain)
            src.backup(dst)
    except sqlite3.DatabaseError as exc:
        raise Stop(f"{path} is not a readable SQLite database: {exc}") from exc
    finally:
        dst.close()
        src.close()
    conn = sqlite3.connect(copy)
    conn.row_factory = sqlite3.Row
    return conn


def _uri(path: str) -> str:
    from urllib.request import pathname2url
    return pathname2url(os.path.abspath(path))


def check_source(src: sqlite3.Connection) -> None:
    result = src.execute("PRAGMA integrity_check").fetchone()[0]
    if result != "ok":
        raise Stop(f"The SQLite file is damaged (integrity_check: {result}). Restore a good copy first.")
    tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type = 'table'"
                                        " AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\'")}
    if not {"users", "road_reports"} <= tables:
        raise Stop("This is not a RoadWatch database (no users / road_reports table).")
    unknown = tables - set(KEYS)
    if unknown:
        raise Stop(f"The SQLite database has tables this script does not know: {', '.join(sorted(unknown))}. "
                   "They would be left behind, so nothing was copied.")
    broken = src.execute("PRAGMA foreign_key_check").fetchall()
    if broken:
        for row in broken[:20]:
            log.error("  %s row %s points to a missing row in %s", row[0], row[1], row[2])
        raise Stop(f"{len(broken)} row(s) in SQLite point to rows that no longer exist (listed above). "
                   "Fix them in a copy of the file and use --sqlite with that copy.")


# ── converting values ───────────────────────────────────────────────────────

def pg_columns(conn) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for r in conn.execute("SELECT table_name, column_name, udt_name FROM information_schema.columns"
                          " WHERE table_schema = current_schema() ORDER BY ordinal_position").fetchall():
        out.setdefault(r[0], {})[r[1]] = r[2]
    return out


def iso(value) -> str:
    """Any ISO timestamp -> the exact text pg.py returns, so both sides can be compared."""
    t = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    t = (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    return t.isoformat(timespec="microseconds" if t.microsecond % 1000 else "milliseconds")


def convert(value, kind: str):
    """A SQLite value (columns there are loosely typed) as the PostgreSQL column's type. Raises ValueError."""
    if value is None:
        return None
    if isinstance(value, bytes):
        raise ValueError("binary data in a text or number column")
    if kind == "timestamptz":
        return iso(value)
    if kind == "float8":
        return float(value)
    if kind in ("int4", "int8"):
        number = int(value)
        if number != float(value):
            raise ValueError(f"{value!r} is not a whole number")
        return number
    return str(value).replace("\x00", "")          # PostgreSQL text cannot hold NUL characters


def read_table(src, table: str, target: dict[str, str]) -> tuple[list[str], list[tuple]]:
    """(columns, converted rows) in the original insertion order. row_seq takes SQLite's rowid."""
    present = [r[1] for r in src.execute(f"PRAGMA table_info({table})")]
    if not present:
        log.warning("%s: not in this (older) SQLite file; nothing to copy", table)
        return [], []
    lost = [c for c in present if c not in target]
    if lost:
        raise Stop(f"{table} has columns PostgreSQL does not: {', '.join(lost)}. Add them with a migration first.")
    cols = [c for c in target if c in present]
    select = [f'"{c}"' for c in cols]
    if "row_seq" in target:
        cols, select = cols + ["row_seq"], select + ["rowid"]
    rows, problems = [], []
    for raw in src.execute(f"SELECT {', '.join(select)} FROM {table} ORDER BY rowid"):
        values = []
        for col, value in zip(cols, tuple(raw)):
            try:
                values.append(convert(value, target[col]))
                if isinstance(value, str) and "\x00" in value:
                    log.warning("%s.%s: a NUL character was removed (PostgreSQL cannot store it)", table, col)
            except (ValueError, TypeError, OverflowError) as exc:
                values.append(None)
                problems.append(f"{table}.{col} in row {raw[0]!r}: {exc}")
        rows.append(tuple(values))
    if problems:
        for p in problems[:20]:
            log.error("  %s", p)
        raise Stop(f"{len(problems)} value(s) in {table} cannot be converted (listed above).")
    return cols, rows


# ── copying and comparing ───────────────────────────────────────────────────

def key_of(table: str, cols: list[str], row) -> tuple:
    return tuple(row[cols.index(k)] for k in KEYS[table]) if KEYS[table] else tuple(row)


def fetch(conn, table: str, cols: list[str]) -> list[tuple]:
    return [tuple(r) for r in conn.execute(f"SELECT {', '.join(cols)} FROM {table}").fetchall()]


def insert(conn, table: str, cols: list[str], rows: list[tuple]) -> None:
    one = "(" + ",".join("?" * len(cols)) + ")"
    for i in range(0, len(rows), BATCH):
        part = rows[i:i + BATCH]
        conn.execute(f"INSERT INTO {table} ({', '.join(cols)}) VALUES {','.join([one] * len(part))}",
                     [v for r in part for v in r])


def compare(conn, data: dict) -> dict[str, dict]:
    """Per table: rows missing from PostgreSQL, rows that differ, rows only in PostgreSQL."""
    out = {}
    for table, (cols, rows) in data.items():
        if not cols:
            out[table] = {"sqlite": 0, "missing": [], "different": [], "extra": _count(conn, table),
                          "postgres": _count(conn, table)}
            continue
        there_rows = fetch(conn, table, cols)
        if not KEYS[table]:
            a, b = Counter(rows), Counter(there_rows)
            missing, different, extra = list((a - b).elements()), [], sum((b - a).values())
        else:
            there = {key_of(table, cols, r): r for r in there_rows}
            here = {key_of(table, cols, r): r for r in rows}
            missing = [r for k, r in here.items() if k not in there]
            different = [k for k, r in here.items() if k in there and there[k] != r]
            extra = sum(1 for k in there if k not in here)
        out[table] = {"sqlite": len(rows), "postgres": len(there_rows), "missing": missing,
                      "different": different, "extra": extra}
    return out


def _count(conn, table: str) -> int:
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def links(execute) -> dict[str, int]:
    """How many rows are linked to an existing parent, per relationship."""
    return {f"{t}.{c} -> {p}": execute(f"SELECT COUNT(*) FROM {t} x JOIN {p} y ON y.id = x.{c}").fetchone()[0]
            for t, c, p in RELATIONS}


def report(title: str, result: dict) -> None:
    log.info(title)
    log.info("  %-18s %8s %10s %9s %9s %12s", "table", "SQLite", "PostgreSQL", "missing", "changed", "only in PG")
    for table, r in result.items():
        log.info("  %-18s %8d %10d %9d %9d %12d", table, r["sqlite"], r["postgres"], len(r["missing"]),
                 len(r["different"]), r["extra"])


def migrate(src, dry_run: bool, allow_new_rows: bool) -> None:
    with db.connect() as conn:
        db.lock_reports(conn)
        types = pg_columns(conn)
        data = {t: read_table(src, t, types[t]) for t in KEYS}
        before = compare(conn, data)
        report("Before copying:", before)
        new_rows = {t: r["extra"] for t, r in before.items() if r["extra"]}
        if new_rows and not allow_new_rows:
            raise Stop("PostgreSQL already has rows that are not in SQLite (" +
                       ", ".join(f"{t}: {n}" for t, n in new_rows.items()) + "), so the new app is already in use. "
                       "Copying again could bring back data deleted since. Use --verify-only to compare, or "
                       "--allow-new-rows if you are sure.")
        by_email = {r["email"].lower(): r["id"] for r in conn.execute("SELECT id, email FROM users").fetchall()}
        cols, rows = data["users"]
        clash = [r[cols.index("email")] for r in rows
                 if by_email.get(r[cols.index("email")].lower(), r[cols.index("id")]) != r[cols.index("id")]]
        if clash:
            raise Stop(f"{len(clash)} account(s) were registered again in PostgreSQL with the same email but a new id: "
                       f"{', '.join(clash[:5])}. Remove those new accounts first; the originals are in SQLite.")

        existing_areas = {r[0] for r in conn.execute("SELECT id FROM road_areas").fetchall()}
        for table, (cols, _) in data.items():
            todo = before[table]["missing"]
            if todo:
                insert(conn, table, cols, todo)
            log.info("  %-18s %d row(s) %s, %d already there", table, len(todo),
                     "would be copied" if dry_run else "copied", before[table]["sqlite"] - len(todo))

        after = compare(conn, data)
        for table, r in after.items():
            wrong = set(r["different"]) - set(before[table]["different"])
            if r["missing"] or wrong:
                raise Stop(f"Verification failed for {table}: {len(r['missing'])} row(s) missing, "
                           f"{len(wrong)} row(s) not identical. Nothing was saved.")
            if r["postgres"] != before[table]["postgres"] + len(before[table]["missing"]):
                raise Stop(f"Verification failed for {table}: unexpected row count. Nothing was saved.")
        if not new_rows and not any(r["different"] for r in before.values()):
            a, b = links(src.execute) if all(c for c, _ in data.values()) else None, links(conn.execute)
            if a is not None and a != b:
                raise Stop(f"Verification failed: relationships differ. SQLite {a}, PostgreSQL {b}. Nothing was saved.")

        # On a repeat run, a patch that was already there may have gained reports: bring its statistics up to date.
        cols, _ = data["road_reports"]
        touched = {r[cols.index("road_area_id")] for r in before["road_reports"]["missing"]} & existing_areas
        for area in sorted(touched):
            db.refresh_area(conn, area)
        if touched:
            log.info("  Recalculated %d road patch(es) that received more reports.", len(touched))
        if dry_run:
            raise DryRun
        # New rows must sort after the copied ones. (Last, because PostgreSQL does not undo sequence changes.)
        for table, columns in types.items():
            if "row_seq" in columns and table in KEYS:
                top = conn.execute(f"SELECT MAX(row_seq) FROM {table}").fetchone()[0]
                if top:
                    conn.execute("SELECT setval(pg_get_serial_sequence(?, 'row_seq'), ?)", (table, top))
        report("Verified, saving:", compare(conn, data))
    log.info("Saved. Every copied row was read back and is identical to the original.")


class DryRun(Exception):
    pass


def verify(src) -> bool:
    with db.connect() as conn:
        types = pg_columns(conn)
        result = compare(conn, {t: read_table(src, t, types[t]) for t in KEYS})
    report("Comparison:", result)
    missing = sum(len(r["missing"]) for r in result.values())
    changed = sum(len(r["different"]) for r in result.values())
    if missing:
        log.error("%d row(s) from SQLite are not in PostgreSQL. (Expected if they were deleted in the new app.)", missing)
    if changed:
        log.warning("%d row(s) have changed in PostgreSQL. (Expected once the new app is in use.)", changed)
    if not missing and not changed:
        log.info("All SQLite rows are in PostgreSQL and identical.")
    return not missing


# ── photos ──────────────────────────────────────────────────────────────────

def photos(copy_from: str | None, dry_run: bool) -> bool:
    """Check that every photo a report points to exists in ROADWATCH_UPLOADS; optionally copy the folder first."""
    target = os.path.realpath(os.getenv("ROADWATCH_UPLOADS") or os.path.join(db.HERE, "uploads"))
    copied = kept = 0
    if copy_from:
        source = os.path.realpath(copy_from)
        if not os.path.isdir(source):
            raise Stop(f"No folder at {copy_from}.")
        if source != target:
            for folder, _, names in os.walk(source):
                for name in names:
                    a = os.path.join(folder, name)
                    b = os.path.join(target, os.path.relpath(a, source))
                    if os.path.exists(b):
                        if file_hash(a) != file_hash(b):
                            log.warning("  Different file already at %s; it was kept.", b)
                        kept += 1
                        continue
                    copied += 1
                    if dry_run:
                        continue
                    os.makedirs(os.path.dirname(b), exist_ok=True)
                    shutil.copy2(a, b + ".part")
                    if file_hash(a) != file_hash(b + ".part"):
                        os.remove(b + ".part")
                        raise Stop(f"{a} was not copied correctly (disk problem?).")
                    os.replace(b + ".part", b)
            log.info("Photos: %d %s, %d already there.", copied, "would be copied" if dry_run else "copied and checked", kept)
    if dry_run:
        return True
    with db.connect() as conn:
        paths = [(r["id"], p) for r in conn.execute("SELECT id, image_url, annotated_image_url FROM road_reports").fetchall()
                 for p in (r["image_url"], r["annotated_image_url"]) if p and p.startswith("/uploads/")]
    lost = [(rid, p) for rid, p in paths if not os.path.isfile(os.path.join(target, *p[len("/uploads/"):].split("/")))]
    for rid, p in lost[:20]:
        log.warning("  Report %s: photo %s is not in %s", rid, p, target)
    log.info("Photos: %d of %d photo links point to a file in %s.", len(paths) - len(lost), len(paths), target)
    return not lost


# ── command line ────────────────────────────────────────────────────────────

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Copy a RoadWatch SQLite database into PostgreSQL.")
    ap.add_argument("--sqlite", default=os.path.join(db.HERE, "roadwatch.db"), help="SQLite file (only read)")
    ap.add_argument("--copy-uploads-from", metavar="FOLDER", help="also copy photos into ROADWATCH_UPLOADS")
    ap.add_argument("--dry-run", action="store_true", help="do everything, then undo it")
    ap.add_argument("--verify-only", action="store_true", help="only compare the two databases")
    ap.add_argument("--allow-new-rows", action="store_true", help="copy even if PostgreSQL has rows SQLite does not")
    ap.add_argument("--log-file", help="default: migration-<time>.log in the current folder")
    args = ap.parse_args(argv)

    log_file = args.log_file or f"migration-{datetime.now().strftime('%Y%m%d-%H%M%S')}.log"
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s")
    handlers = [logging.StreamHandler(sys.stdout), logging.FileHandler(log_file, encoding="utf-8")]
    for h in handlers:
        h.setFormatter(fmt)
        log.addHandler(h)
    log.setLevel(logging.INFO)
    log.propagate = False
    try:
        db.check_ready()
        log.info("From: %s (only read)", os.path.abspath(args.sqlite))
        log.info("To:   PostgreSQL %s", pg.describe())
        with tempfile.TemporaryDirectory(prefix="roadwatch_migrate_") as folder:
            src = open_snapshot(args.sqlite, folder)
            try:
                check_source(src)
                if args.verify_only:
                    good = verify(src)
                else:
                    good = True
                    try:
                        migrate(src, args.dry_run, args.allow_new_rows)
                    except DryRun:
                        log.info("Dry run finished: everything can be copied. PostgreSQL was not changed.")
            finally:
                src.close()
        if not photos(None if args.verify_only else args.copy_uploads_from, args.dry_run):
            log.warning("Some photos are missing: copy the old uploads folder with --copy-uploads-from.")
        if not (os.getenv("ROADWATCH_SECRET") or "").strip():
            log.warning("ROADWATCH_SECRET is not set. Copy the value from the old backend/.roadwatch_secret to the new "
                        "server, or everyone has to sign in again.")
        return 0 if good else 1
    except (Stop, db.DBError, pg.ConfigError, pg.Unavailable) as exc:
        log.error("Stopped: %s", exc)
        return 1
    except Exception:
        log.exception("Stopped by an unexpected error. Nothing was saved.")
        return 1
    finally:
        for h in handlers:
            log.removeHandler(h)
            h.close()


if __name__ == "__main__":
    sys.exit(main())
