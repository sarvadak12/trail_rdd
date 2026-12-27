"""
Demo public reports for RoadWatch (for presentations and screenshots).

    python seed_demo.py            add 8 public demo reports with photos and community votes
    python seed_demo.py --series   also add 4 roads cut into 100 m segments with reports Jun-Dec
                                   (not needed: the Road history page always shows these example roads,
                                   from frontend/src/content/exampleSegments.json)
    python seed_demo.py --remove   delete all demo data again

Safe to run twice: demo reports have fixed ids, so nothing is duplicated.
Scores are computed with the real scoring (scoring.py) from the demo detections.
Run it from the backend folder while the server is stopped or running.
"""

import math
import os
import random
import shutil
import sys
import uuid
from datetime import datetime, timedelta, timezone

import envfile

envfile.load()      # DATABASE_URL and ROADWATCH_UPLOADS from backend/.env
import db  # noqa: E402
from scoring import assess  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
UPLOAD_DIR = os.getenv("ROADWATCH_UPLOADS") or os.path.join(db.HERE, "uploads")
NS = uuid.UUID("6f1c2d1e-0d7a-4c1e-9a55-2a7e0b9d0001")


def box(cls, x, y, w, h, conf=0.78):
    """Detection with a top-left normalised box (percent inputs) and its area ratio."""
    return {"class_name": cls, "confidence": conf, "affected_area_ratio": round(w * h / 10000, 4),
            "bbox": [x / 100, y / 100, w / 100, h / 100]}


# photo, road, area text, city, lat, lng, reporter, hours ago, (confirms, disputes), detections
DEMO = [
    ("p1.jpg", "FC Road", "FC Road, Shivajinagar, Pune, Maharashtra 411005", "Pune", 18.5236, 73.8414, "Aarav K.", 2, (24, 2),
     [box("D40_pothole", 30, 26, 52, 48, .91), box("D20_alligator_crack", 5, 62, 36, 30, .74)]),
    ("p2.jpg", "Western Express Highway", "Andheri East, Mumbai, Maharashtra 400069", "Mumbai", 19.1136, 72.8697, "Priya S.", 5, (11, 1),
     [box("D40_pothole", 18, 30, 50, 45, .88), box("D40_pothole", 62, 12, 30, 26, .69)]),
    ("d1.jpg", "MG Road", "Shanthala Nagar, Bengaluru, Karnataka 560001", "Bengaluru", 12.9755, 77.6068, "Rohit M.", 20, (7, 1),
     [box("D40_pothole", 42, 48, 30, 20, .64), box("D00_longitudinal_crack", 16, 40, 12, 52, .58)]),
    ("p3.jpg", "Karve Road", "Kothrud, Pune, Maharashtra 411038", "Pune", 18.5039, 73.8166, "Sneha P.", 26, (15, 3),
     [box("D20_alligator_crack", 8, 24, 62, 44, .83), box("D40_pothole", 40, 50, 38, 36, .77)]),
    ("r1.jpg", "Pune-Solapur Highway", "Hadapsar, Pune, Maharashtra 411028", "Pune", 18.5089, 73.9260, "Vikram J.", 50, (6, 0),
     []),
    ("f1.jpg", "Sinhagad Ghat Road", "Donje, Pune, Maharashtra 411025", "Pune", 18.3667, 73.7550, "Neha D.", 75, (4, 2),
     [box("D10_transverse_crack", 30, 40, 40, 14, .61)]),
    ("p4.jpg", "Linking Road", "Bandra West, Mumbai, Maharashtra 400050", "Mumbai", 19.0646, 72.8336, "Imran S.", 98, (31, 4),
     [box("D40_pothole", 8, 24, 46, 44, .9), box("D40_pothole", 58, 30, 30, 34, .81), box("D44_other_corruption", 36, 72, 28, 20, .55)]),
    ("p2.jpg", "Baner Road", "Baner, Pune, Maharashtra 411045", "Pune", 18.5590, 73.7868, "Kavya R.", 170, (3, 12),
     [box("D40_pothole", 18, 30, 50, 45, .72)]),
]


def demo_id(i: int) -> str:
    return str(uuid.uuid5(NS, f"demo-report-{i}"))


# ── deterioration demo: roads cut into 100 m segments, reports Jun -> Dec ─────
# (road, zone, city, waypoints (lat, lng), length km, worst stretch (segment range), repaired segments + month)
ROADS = [
    ("Karve Road", "Kothrud", "Pune", [(18.5089, 73.8328), (18.5070, 73.8230), (18.5039, 73.8125), (18.5010, 73.8050)], 2.0, (7, 12), (15, 17, 3)),
    ("Paud Road", "Kothrud", "Pune", [(18.5085, 73.8200), (18.5075, 73.8100), (18.5100, 73.8000)], 1.6, (3, 6), None),
    ("Baner Road", "Baner", "Pune", [(18.5590, 73.7868), (18.5610, 73.7950), (18.5640, 73.8050)], 1.8, (11, 15), None),
    ("FC Road", "Shivajinagar", "Pune", [(18.5300, 73.8420), (18.5236, 73.8414), (18.5180, 73.8410)], 1.2, (5, 9), (10, 11, 2)),
]
PEOPLE = ["Aarav K.", "Priya S.", "Rohit M.", "Sneha P.", "Vikram J.", "Neha D.", "Imran S.", "Kavya R.", "Arjun T.", "Meera L."]
MONTH_DAYS = [12, 9, 14, 11, 16, 13, 3]            # day of month for each report, Jun..Dec 2026
YEAR, FIRST_MONTH = 2026, 6


def _along(points, n_segments):
    """Centres of n consecutive 100 m segments along a polyline (lat, lng)."""
    pts, cum = [points[0]], [0.0]
    for a, b in zip(points, points[1:]):
        steps = 40
        for k in range(1, steps + 1):
            p = (a[0] + (b[0] - a[0]) * k / steps, a[1] + (b[1] - a[1]) * k / steps)
            cum.append(cum[-1] + db.haversine_m(pts[-1][0], pts[-1][1], p[0], p[1]))
            pts.append(p)
    out = []
    for i in range(n_segments):
        target = (i + 0.5) * 100.0
        j = next((k for k, c in enumerate(cum) if c >= target), len(cum) - 1)
        out.append(pts[j])
    return out


def _detections_for(target: float, rnd: random.Random):
    """Detections whose real score (scoring.assess) lands close to the target score."""
    if target >= 95:
        return []
    kinds = (["D40_pothole", "D20_alligator_crack"] if target < 45 else
             ["D20_alligator_crack", "D00_longitudinal_crack"] if target < 70 else
             ["D00_longitudinal_crack", "D10_transverse_crack"])
    dets = []
    for k in range(5):
        cls = kinds[k % len(kinds)]
        x, y = rnd.uniform(0.08, 0.5), rnd.uniform(0.2, 0.55)
        w, h = rnd.uniform(0.2, 0.4), rnd.uniform(0.18, 0.35)
        dets.append({"class_name": cls, "confidence": 0.9, "affected_area_ratio": round(w * h, 4), "bbox": [x, y, w, h]})
        if assess(dets)["quality_score"] <= target:
            lo, hi = 0.25, 0.95          # tune the last detection's confidence to hit the target
            for _ in range(20):
                dets[-1]["confidence"] = (lo + hi) / 2
                if assess(dets)["quality_score"] > target:
                    lo = dets[-1]["confidence"]
                else:
                    hi = dets[-1]["confidence"]
            dets[-1]["confidence"] = round(hi, 3)
            break
    return dets


def _photo_for(score: float) -> str:
    return "r1.jpg" if score >= 85 else "d1.jpg" if score >= 68 else "p3.jpg" if score >= 52 else "p2.jpg" if score >= 40 else "p1.jpg"


def add_series():
    os.makedirs(os.path.join(UPLOAD_DIR, "reports"), exist_ok=True)
    for name in ("r1.jpg", "d1.jpg", "p1.jpg", "p2.jpg", "p3.jpg"):
        dst = os.path.join(UPLOAD_DIR, "reports", f"demo-{name}")
        if not os.path.exists(dst):
            shutil.copyfile(os.path.join(HERE, "demo", name), dst)
    rnd = random.Random(7)
    added = 0
    for road, zone, city, way, km, hot, repair in ROADS:
        n = int(round(km * 10))
        for i, (lat, lng) in enumerate(_along(way, n)):
            centre = (hot[0] + hot[1]) / 2
            heat = max(0.0, 1 - abs(i - centre) / ((hot[1] - hot[0]) / 2 + 1))
            repaired_here = bool(repair and repair[0] <= i <= repair[1])
            start = (70 if repaired_here else 80) + rnd.random() * 14 - heat * 6
            rate = -(7.5 if repaired_here else 0.5 + rnd.random() * 1.1 + heat * 9.5)
            for m in range(7):
                # every random draw happens before the "already there?" check, so re-runs add nothing
                skip = 0 < m < 6 and rnd.random() < 0.25          # nobody reported this segment that month
                noise, d_lat, d_lng = rnd.uniform(-2, 2), rnd.uniform(-0.00012, 0.00012), rnd.uniform(-0.00012, 0.00012)
                who, hour, minute = rnd.choice(PEOPLE), rnd.randint(9, 18), rnd.randint(0, 59)
                score = start + rate * m + noise
                if repaired_here and m >= repair[2]:
                    score = 94 - (m - repair[2]) * 0.9 + noise / 2
                score = max(12.0, min(99.0, score))
                dets = _detections_for(score, random.Random(f"{road}-{i}-{m}"))
                if skip:
                    continue
                rid = str(uuid.uuid5(NS, f"demo-series-{road}-{i}-{m}"))
                with db.connect() as conn:
                    if conn.execute("SELECT 1 FROM road_reports WHERE id = ?", (rid,)).fetchone():
                        continue
                data = {"id": rid, "kind": "analysis", "latitude": lat + d_lat, "longitude": lng + d_lng,
                        "location_source": "browser_gps", "location": road, "city": city, "is_public": True,
                        "name": who, "detections": dets, "model_version": "demo"}
                db.save_report(data, None, f"/uploads/reports/demo-{_photo_for(score)}", assess(dets))
                when = datetime(YEAR, FIRST_MONTH + m, MONTH_DAYS[m], hour, minute, tzinfo=timezone.utc).isoformat(timespec="milliseconds")
                with db.connect() as conn:
                    conn.execute("UPDATE road_reports SET location = ?, created_at = ?, updated_at = ? WHERE id = ?",
                                 (f"{road}, {zone}, {city}, Maharashtra", when, when, rid))
                    conn.execute("UPDATE quality_history SET report_date = ?, created_at = ? WHERE report_id = ?", (when, when, rid))
                added += 1
    with db.connect() as conn:   # area statistics follow the back-dated reports
        for (aid,) in conn.execute("SELECT DISTINCT road_area_id FROM road_reports WHERE model_version = 'demo'").fetchall():
            db.refresh_area(conn, aid)
    return added


def remove():
    with db.connect() as conn:
        areas = {r[0] for r in conn.execute(
            "SELECT DISTINCT road_area_id FROM road_reports WHERE model_version = 'demo'").fetchall()}
        conn.execute("DELETE FROM road_reports WHERE model_version = 'demo'")
        for a in areas - {None}:
            if conn.execute("SELECT 1 FROM road_reports WHERE road_area_id = ?", (a,)).fetchone():
                db.refresh_area(conn, a)
            else:
                conn.execute("DELETE FROM road_areas WHERE id = ?", (a,))
    folder = os.path.join(UPLOAD_DIR, "reports")
    for name in os.listdir(folder) if os.path.isdir(folder) else []:
        if name.startswith("demo-") or name in {f"{demo_id(i)}.jpg" for i in range(len(DEMO))}:
            os.remove(os.path.join(folder, name))
    print("Demo data removed.")


def add():
    db.check_ready()
    os.makedirs(os.path.join(UPLOAD_DIR, "reports"), exist_ok=True)
    now = datetime.now(timezone.utc)
    added = 0
    for i, (photo, road, area, city, lat, lng, who, hours, (confirms, disputes), dets) in enumerate(DEMO):
        rid = demo_id(i)
        with db.connect() as conn:
            if conn.execute("SELECT 1 FROM road_reports WHERE id = ?", (rid,)).fetchone():
                continue
        shutil.copyfile(os.path.join(HERE, "demo", photo), os.path.join(UPLOAD_DIR, "reports", f"{rid}.jpg"))
        data = {"id": rid, "kind": "analysis", "latitude": lat, "longitude": lng, "location_source": "browser_gps",
                "location": road, "city": city, "is_public": True, "name": who, "detections": dets,
                "description": area, "model_version": "demo"}
        db.save_report(data, None, f"/uploads/reports/{rid}.jpg", assess(dets))
        when = (now - timedelta(hours=hours)).isoformat(timespec="milliseconds")
        with db.connect() as conn:
            conn.execute("UPDATE road_reports SET location = ?, created_at = ?, updated_at = ? WHERE id = ?",
                         (area, when, when, rid))
            conn.execute("UPDATE quality_history SET report_date = ?, created_at = ? WHERE report_id = ?", (when, when, rid))
            for k in range(confirms + disputes):
                conn.execute("INSERT INTO report_votes (report_id, voter, value, created_at) VALUES (?,?,?,?)"
                             " ON CONFLICT DO NOTHING",
                             (rid, f"d:demo-voter-{k:03d}", 1 if k < confirms else -1, when))
        added += 1
    series = add_series() if "--series" in sys.argv else 0   # example roads now ship with the website itself
    print(f"Added {added} demo report(s)" + (f" and {series} deterioration report(s)." if series else ".")
          if added or series else "Demo data is already there.")


if __name__ == "__main__":
    remove() if "--remove" in sys.argv else add()
