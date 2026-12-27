"""
Deterioration tracking: each road segment's score history, trend and forecast.

A segment is a road_areas row: reports within ~50 m of its centre on the same road.
For every segment this module returns
  - its reports in time order (score, damage found, photo, reporter)
  - repairs, detected as a jump of REPAIR_JUMP points or more between two reports;
    the trend restarts after the latest repair
  - the trend: Theil-Sen slope (median of pairwise slopes), in points per month,
    robust to a single odd photo; only with MIN_REPORTS reports on MIN_DAYS different days
  - the forecast: the date the trend line drops below REPAIR_LINE (Critical)
  - a zone (locality) for the area filter
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timedelta, timezone

import db

REPAIR_JUMP = 25.0
REPAIR_LINE = 40.0
MIN_REPORTS, MIN_DAYS = 3, 2
DAYS_PER_MONTH = 30.44
MAX_FORECAST_DAYS = 730


def _ts(value: str) -> datetime:
    t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def theil_sen(points: list[tuple[float, float]]) -> tuple[float, float] | None:
    """points: (day, score). Returns (slope per day, intercept at day 0) or None."""
    slopes = [(points[j][1] - points[i][1]) / (points[j][0] - points[i][0])
              for i in range(len(points)) for j in range(i + 1, len(points))
              if points[j][0] != points[i][0]]
    if not slopes:
        return None
    slopes.sort()
    n = len(slopes)
    m = slopes[n // 2] if n % 2 else (slopes[n // 2 - 1] + slopes[n // 2]) / 2
    intercepts = sorted(s - m * d for d, s in points)
    k = len(intercepts)
    b = intercepts[k // 2] if k % 2 else (intercepts[k // 2 - 1] + intercepts[k // 2]) / 2
    return m, b


def analyse(reports: list[dict], today: datetime | None = None) -> dict:
    """reports: [{'date': iso, 'score': float, ...}] in any order."""
    today = today or datetime.now(timezone.utc)
    rs = sorted((r for r in reports if r.get("score") is not None), key=lambda r: r["date"])
    out = {"current": None, "first": None, "rate": None, "forecast_date": None,
           "repaired_at": None, "reliability": "Low", "trend_reports": 0, "status": "Not enough data"}
    if not rs:
        return out
    out["current"], out["first"] = rs[-1]["score"], rs[0]["score"]
    start = 0
    for i in range(1, len(rs)):
        if rs[i]["score"] - rs[i - 1]["score"] >= REPAIR_JUMP:
            start = i
            out["repaired_at"] = rs[i]["date"]
    fit = rs[start:]
    days = {_ts(r["date"]).date() for r in fit}
    out["trend_reports"] = len(fit)
    if len(fit) < MIN_REPORTS or len(days) < MIN_DAYS:
        return out
    t0 = _ts(fit[0]["date"])
    line = theil_sen([((_ts(r["date"]) - t0).total_seconds() / 86400, float(r["score"])) for r in fit])
    if line is None:
        return out
    m, b = line
    out["rate"] = round(m * DAYS_PER_MONTH, 2)
    out["reliability"] = "High" if len(fit) >= 5 and len(days) >= 4 else "Medium"
    now_day = (today - t0).total_seconds() / 86400
    level_now = b + m * now_day
    if m < 0 and level_now > REPAIR_LINE:
        d = (level_now - REPAIR_LINE) / -m
        if d <= MAX_FORECAST_DAYS:
            out["forecast_date"] = (today + timedelta(days=d)).isoformat(timespec="seconds")
    rate = out["rate"]
    out["status"] = ("Deteriorating" if rate <= -2 else "Slowly deteriorating" if rate <= -0.5
                     else "Improving" if rate >= 0.5 else "Stable")
    return out


def zone_of(locations: list[str | None], road: str | None, city: str | None) -> str:
    """Locality for the area filter: the most common address part that is not the road itself."""
    votes = Counter()
    for loc in locations:
        for part in (p.strip() for p in str(loc or "").split(",")):
            if not part or any(ch.isdigit() for ch in part):
                continue
            if part.lower() == str(road or "").strip().lower() or (city and part.lower() == city.lower()):
                continue
            votes[part] += 1
            break
    if votes:
        return votes.most_common(1)[0][0]
    if city and city != "Unknown City":
        return city
    return "Other"


def segments(viewer: dict | None, absolute=lambda p: p) -> list[dict]:
    where, args = db._visible_clause(viewer)
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT r.id, r.road_area_id, r.created_at, r.road_quality_score, r.quality_category, r.location,"
            " r.image_url, r.annotated_image_url, r.name, u.full_name"
            " FROM road_reports r LEFT JOIN users u ON u.id = r.user_id"
            f" WHERE r.road_area_id IS NOT NULL AND {where} ORDER BY r.created_at, r.row_seq", args).fetchall()
        if not rows:
            return []
        ids = sorted({r["road_area_id"] for r in rows})
        marks = ",".join("?" * len(ids))
        areas = {a["id"]: a for a in conn.execute(
            f"SELECT id, road_name, city, centre_lat, centre_lng FROM road_areas WHERE id IN ({marks})", ids)}
        rids = [r["id"] for r in rows]
        damage: dict[str, Counter] = {}
        for chunk in range(0, len(rids), 500):
            part = rids[chunk:chunk + 500]
            for d in conn.execute(
                f"SELECT report_id, damage_type FROM damage_detections WHERE report_id IN ({','.join('?' * len(part))})", part):
                damage.setdefault(d["report_id"], Counter())[d["damage_type"]] += 1
    by_area: dict[str, list] = {}
    for r in rows:
        by_area.setdefault(r["road_area_id"], []).append(r)
    out = []
    for aid, rs in by_area.items():
        a = areas.get(aid)
        if not a:
            continue
        reports = [{
            "id": r["id"], "date": r["created_at"],
            "score": round(r["road_quality_score"], 1) if r["road_quality_score"] is not None else None,
            "category": r["quality_category"], "damage": dict(damage.get(r["id"], {})),
            "reporter": r["full_name"] or r["name"] or "Anonymous",
            "image_url": absolute(r["image_url"]), "annotated_image_url": absolute(r["annotated_image_url"]),
        } for r in rs]
        road = a["road_name"] if a["road_name"] and a["road_name"] != "Unknown Road" else None
        out.append({
            "id": aid, "road": road or "Unnamed road", "zone": zone_of([r["location"] for r in rs], road, a["city"]),
            "city": a["city"], "lat": a["centre_lat"], "lng": a["centre_lng"], "reports": reports, **analyse(reports),
        })
    return out
