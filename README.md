# RoadWatch: Road Damage Detection, Quality Assessment and Historical Analysis

RoadWatch is a web app where a user uploads a road photo. A YOLOv8 model finds the damage, the backend gives the road a **Road Condition Index (0–100)**, and each report is linked to a **road patch** (all reports within about 75 m) so the patch's condition can be followed over time on charts and a map.

## Features

- **Damage detection**: YOLOv8 fine-tuned on RDD2022. Detects potholes, longitudinal, transverse and alligator cracks, and other surface damage.
- **Quality assessment**: a deduct-value score inspired by PCI (ASTM D6433). Shows a per-defect breakdown, severity and maintenance recommendations.
- **Location**: from the photo's EXIF GPS, the browser's GPS, or entered by hand.
- **Historical analysis**: per-road timelines, deterioration trend (Improving / Stable / Deteriorating), damage-type breakdown, a map coloured by condition, and an admin dashboard.
- **Reports**: saved per user (private or public), with PDF/JSON export and a public manual report form.
- **Self-contained**: one Python backend, a PostgreSQL database and photo storage, all on a server you control.

## Architecture

```
React (Vite) frontend  ──────────────▶  FastAPI backend (python app.py, port 8000)
                                          ├─ POST /predict     YOLOv8 + scoring.py
                                          ├─ /api/...          accounts, reports, road history (api.py)
                                          └─ /uploads/...      stored photos
                                                   │
                                                   ▼
                                     PostgreSQL  (DATABASE_URL; db.py, pg.py, alembic/)
                                          ├─ users              email + hashed password, role, email_verified
                                          ├─ auth_codes         hashed one-time codes (email verification, sign-in)
                                          ├─ auth_sessions      server-side sessions (logout really ends them)
                                          ├─ road_areas         one row per ~75 m road patch
                                          ├─ road_reports       one row per analysed photo (lat/lng, image URL)
                                          ├─ damage_detections  one row per detected defect
                                          └─ quality_history    score timeline per patch
```

Setting up the database, moving data from the old SQLite file, backups and permissions:
**[docs/POSTGRESQL.md](docs/POSTGRESQL.md)**.

## Model

| Item | Value |
|---|---|
| Architecture | YOLOv8 (Ultralytics 8.4), 640 × 640 input |
| Dataset | RDD2022 (5 classes: D00 longitudinal crack, D10 transverse crack, D20 alligator crack, D40 pothole, D44 other corruption) |
| Training | 100 epochs on Kaggle, batch 8, pretrained weights; best epoch 78 |
| Precision | 0.665 |
| Recall | 0.578 |
| mAP@0.5 | 0.621 |
| mAP@0.5:0.95 | 0.341 |

These are the validation metrics stored inside `backend/best.pt`.

### Segmentation model (optional outlines)

| Item | Value |
|---|---|
| File | `backend/seg.pt` (loaded automatically when present) |
| Architecture | YOLO26n-seg (Ultralytics 8.4.180), same 5 classes |
| Box mAP@0.5 / mask mAP@0.5 | 0.275 / 0.286 |

The detection model decides what counts as damage. The segmentation model adds the exact outline
of each detected defect, which is drawn on the output image and used to measure the damaged area
(outline area instead of box area) for the quality score. Outlines that overlap no detection are only
shown when the segmentation model is at least 50 % confident (`ROADWATCH_SEG_EXTRA_CONF`).

Inference uses a confidence threshold of **0.25** and an NMS IoU of 0.5. You can change both without editing code (see "Run it" below). For the best threshold, pick the confidence where your training run's `F1_curve.png` peaks.

## Quality score: Road Condition Index (RCI-v3.0)

Everything lives in [`backend/scoring.py`](backend/scoring.py), which is the only place a score is calculated.
RCI-v3 is stricter than v2: v2 could give 90/100 to a photo where much of the road was damaged.

**1. Deduct per defect.**

```
deduct = 40 × type_weight × size_factor × (0.6 + 0.4 × confidence)
```

Confidence only softens a deduct a little: a defect that passed the detection threshold is treated as real damage.

| Damage type | Type weight |
|---|---|
| Pothole | 1.0 |
| Alligator crack | 0.8 |
| Transverse crack | 0.5 |
| Longitudinal crack | 0.4 |
| Other corruption (D44) | 0.3 |

| Size (damage-mask area / image area) | Size factor |
|---|---|
| Small (< 0.5 %) | 0.5 |
| Medium (0.5–2 %) | 0.8 |
| Large (≥ 2 %) | 1.0 |

The model's class codes (such as `D40_pothole`) are mapped to these names first, by `canonical()`.

**2. Diminishing returns.** Deducts are sorted from largest to smallest and multiplied by 1, 0.8, 0.64 and so on, in the spirit of PCI's corrected deduct value.

**3. Damaged-area deduct (distress density).** The union of all damage masks gives the share of the photo that is damaged. It costs up to 35 more points, all 35 at 20 % or more of the photo.

**4. Severity caps.** Any high-severity defect caps the score at 59 (Poor at best); any medium-severity defect caps it at 79 (Fair at best).

**5. Category.** `score = 100 − total` (after the cap) gives **Good** (≥ 80), **Fair** (60–79), **Poor** (40–59) and **Critical** (< 40).

**Severity** (low / medium / high) is worked out from `type_weight × size_factor` (high ≥ 0.6, medium ≥ 0.3). It does **not** use model confidence, because confidence measures how sure the model is, not how bad the damage is.

**Worked examples** (these are also checked in `backend/test_scoring.py`):

| Detections | Calculation | Score |
|---|---|---|
| One small longitudinal crack (0.3 %), 50 % confidence | 100 − 40×0.4×0.5×0.8 − 35×0.003/0.2 = 100 − 6.4 − 0.5 | **93.1 (Good)** |
| One large pothole (3 %), 80 % confidence | 100 − 40×1.0×1.0×0.92 − 35×0.03/0.2 = 100 − 36.8 − 5.25 | **57.9 (Poor)** |

## Geolocation and historical analysis

Location comes from the photo's EXIF GPS, the browser's GPS, or is entered by hand, and is stored as
latitude/longitude on the report.

When a report with coordinates is saved, `find_or_create_area()` in `db.py` measures the
great-circle (haversine) distance to every nearby road patch and attaches the report to the closest
one within 75 m; if there is none, the report starts a new patch.

After every save or delete, `refresh_area()` recomputes the patch's report count, contributors,
current and previous score, condition and trend, and the score is added to `quality_history`.

The trend compares the latest score with the average of up to three earlier scores. A change of more
than 5 points either way counts as **Improving** or **Deteriorating**; otherwise it is **Stable**.

The backend re-scores every saved analysis from its detections, so saved scores always follow
`scoring.py`, even if a client sends something else.

## Accounts, email verification and sign-in codes

- **Register** (full name, email, password) → the account is stored **unverified** and RoadWatch emails a
  6-digit code plus a one-click link (valid 15 minutes, single use). An unverified account cannot sign in.
- **Sign in** = email + password **and** a 6-digit code emailed every time (valid 5 minutes, single use,
  5 wrong attempts then the code is locked, "Resend code" after 45 s, a new code cancels the old one, at most
  10 code emails per account per hour). The session token is created only after the code is verified.
- Sessions are stored on the server: **Log out** ends the session, changing the password ends the other
  sessions, and sessions expire after `ROADWATCH_SESSION_HOURS` (default one week).
- Passwords: salted PBKDF2-SHA256; new passwords need 8+ characters with a letter and a number. Codes are
  stored only as keyed hashes and never appear in API responses, the browser's storage or the logs.
- Accounts created before this version start unverified; their first sign-in sends them a verification code
  (their password, reports and id are unchanged). Tokens issued before this version stop working once.

**The first account registered becomes admin.** Other tools (run inside `backend/`):

```bash
python db.py make-admin someone@example.com
python db.py reset-password someone@example.com NewPassword123
python db.py verify-email someone@example.com     # mark an address verified (e.g. before email is set up)
python db.py migrate                              # create the tables / apply new migrations (safe to repeat)
```

### Email setup

Copy `backend/.env.example` to `backend/.env` and fill in the SMTP settings (Gmail with an App Password,
SendGrid, Amazon SES, …). `python app.py` reads that file; real environment variables take precedence.
For local development without an email account, set `ROADWATCH_EMAIL_BACKEND=file`: every email is saved
as an `.eml` file in `backend/dev_outbox/` (open it in any mail app) instead of being sent.

### Troubleshooting sign-in codes

- `python app.py` prints where emails go when it starts (SMTP host/port/security, sender, whether a password is
  set; never the password) and a warning for anything missing. Every email it sends or fails to send is logged
  with the reason (for example "SMTP login rejected … 535"); codes are never logged.
- `python mailer.py check` shows the settings; `python mailer.py test you@example.com` sends a real test email and
  says exactly what failed.
- `http://localhost:8000/` must show `"auth_flow": "email-otp-v1"`. If it does not, an older backend is still
  running (often a second copy holding port 8000): stop every backend and start `python app.py` again. The app
  now says so instead of showing an empty code screen and "Backend error (404)" on "Resend code".

Reports saved by signed-in users are private unless "Share publicly" is ticked; anonymous reports
from the public report form are always public and unrated (no model run). Each user's own reports are
listed under **Profile → My reports** (read from the database by the session's user id). Saving the same
photo twice is refused with a link to the existing report. Photos are served only through signed links that
expire after 6–12 hours, and the API hands those links out only for reports the viewer may see. A report's
email address is shown only to its owner and admins.

## Run it

### 1. Backend
```bash
cd backend
python -m venv .venv && .venv\Scripts\activate      # Windows  (Linux/macOS: source .venv/bin/activate)
pip install -r requirements.txt
copy .env.example .env                              # then set DATABASE_URL (Linux/macOS: cp)
python db.py migrate                                # creates the tables
python app.py                                       # open http://localhost:8000/docs
python -m pytest -q                                 # needs: pip install pytest, ROADWATCH_TEST_DATABASE_URL
```

Optional environment variables:

| Variable | Default | Purpose |
|---|---|---|
| `ROADWATCH_CONF` | 0.25 | Confidence threshold |
| `ROADWATCH_IOU` | 0.5 | NMS IoU |
| `ROADWATCH_MODEL` | `best.pt` | Model weights file |
| `DATABASE_URL` | — (required) | PostgreSQL address: `postgresql+psycopg://user:password@host:5432/roadwatch` |
| `ROADWATCH_ENV` | `development` | `production` refuses unsafe settings |
| `ROADWATCH_DB_POOL_SIZE` / `ROADWATCH_DB_MAX_OVERFLOW` | 5 / 10 | Connections per server process |
| `ROADWATCH_UPLOADS` | `backend/uploads` | Photo folder |
| `ROADWATCH_LIVE_MAX_FPS` / `ROADWATCH_LIVE_MAX_SESSIONS` / `ROADWATCH_LIVE_IMGSZ` | 6 / 6 / 480 | Live camera: frames per second per phone, phones at once per server process, inference size |
| `ROADWATCH_SECRET` | auto-generated | Key used to sign session tokens and photo links and to hash codes |
| `ROADWATCH_SESSION_HOURS` | 168 | Session length after a successful sign-in code |
| `ROADWATCH_EMAIL_BACKEND` | `smtp` | `smtp`, or `file` (development outbox) |
| `ROADWATCH_SMTP_HOST` / `_PORT` / `_SECURITY` / `_USER` / `_PASSWORD` | — / 587 / starttls | SMTP server |
| `ROADWATCH_EMAIL_FROM` | SMTP user | Sender address |
| `ROADWATCH_APP_URL` | `http://localhost:5173` | Frontend address used in the verification link |
| `ROADWATCH_OTP_TTL_SECONDS` | 300 | Sign-in code lifetime |
| `ROADWATCH_VERIFY_TTL_SECONDS` | 900 | Verification code/link lifetime |
| `ROADWATCH_OTP_RESEND_SECONDS` | 45 | Resend cooldown (30–60) |
| `ROADWATCH_OTP_MAX_ATTEMPTS` | 5 | Wrong codes before a code is locked |

### 2. Frontend
The frontend talks to `http://localhost:8000` by default. To use another address, create
`frontend/.env.local` with `VITE_API_BASE_URL=http://...`. Then run:
```bash
cd frontend
npm install
npm run dev
```

## API

`POST /predict` takes `multipart/form-data` with an `image` field. It returns:

```json
{
  "detections": [{ "class_name": "pothole", "confidence": 0.8, "severity": "high",
                   "affected_area_ratio": 0.12, "bbox": [0.5, 0.6, 0.4, 0.3] }],
  "quality_score": 57.9, "quality_category": "Poor", "quality_color": "#f97316",
  "scoring_version": "RCI-v3.0",
  "score_breakdown": { "total_deduct": 42.05, "coverage": 0.03, "coverage_deduct": 5.25, "cap": null, "detections": [ ... ] },
  "severity_summary": { "high": 1, "medium": 0, "low": 0 },
  "damage_type_summary": { "pothole": 1 },
  "recommendations": [ "..." ],
  "summary": "Detected 1 road defect. ..."
}
```

`GET /` is a health check and lists the model's classes and the current thresholds.

Database endpoints (all JSON; send `Authorization: Bearer <token>` when signed in):

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/auth/register` | Create an unverified account and email a verification code + link |
| POST | `/api/auth/verify-email`, `/api/auth/verify-email/resend` | `{email, code}` or `{token}` / new code |
| POST | `/api/auth/login` | Email + password → emails a sign-in code, returns `{challenge_id}` (no token) |
| POST | `/api/auth/login/verify`, `/api/auth/login/resend` | `{challenge_id, code}` → `{token, user}` / new code |
| POST | `/api/auth/logout` | End the current session |
| GET, PATCH | `/api/auth/me` | Current user (+ report counts) / change name |
| POST | `/api/auth/password` | Change password |
| GET | `/api/reports` | List reports. Filters: `quality_category`, `damage_type`, `road_area_id`, `search`, `mine`, `has_location`, `sort`, `order`, `page`, `limit` |
| POST | `/api/reports` | Save a report: multipart with `data` (JSON) and optional `image` |
| GET, PATCH, DELETE | `/api/reports/{id}` | One report / change status or visibility / delete (owner or admin) |
| GET | `/api/detections` | Detected defects (`damage_type`, `severity`) |
| GET | `/api/road-areas` | Road patches (`with_reports=1`) |
| GET | `/api/road-areas/{id}` | One patch with its full score history |
| GET | `/api/users` | All accounts (admin only) |

## Live road damage detection

Open **Live camera** (`/camera`). The browser sends small frames to the WebSocket `/ws/detect` (`backend/live.py`), one at
a time; `best.pt` finds the damage and each defect is followed from frame to frame. A defect seen several times gets one
photo in "Found so far". **Nothing is saved until you review the photos and confirm**, which needs you to be signed in.
Each photo then gets the normal full analysis (`/predict`) and is saved through the normal report API. GPS stays in the
browser until you save.

- Camera and GPS need `https://`, or `http://localhost` on the same computer. A phone opening `http://192.168.x.x:5173`
  cannot use the camera.
- Test without going outside: play a road video on another screen and point the camera at it.
- A box without an outline is scored by its box area, which is larger than the damage, so its score is stricter.

## Project structure

```
backend/   app.py (FastAPI + model), scoring.py (RCI), api.py (REST API), live.py (live camera), db.py (queries), pg.py (PostgreSQL connections),
           alembic/ (schema migrations), migrate_sqlite_to_postgres.py (move old data),
           test_scoring.py, test_api.py, best.pt
frontend/  React + Vite + Tailwind; pages/ (Upload, RoadHistory, DeteriorationTracking,
           RoadMap, Reports, Admin …), services/api.js (all backend calls)
```

## Known limitations

- Each image is judged on its own. Bounding-box area is only an approximation of the damaged area, especially for long, thin cracks; a segmentation model would measure it more accurately.
- A signed photo link keeps working until it expires (6–12 hours), even if someone copies it.
- Photos are stored on the backend server's disk, so all devices should use the one hosted backend. Several backend servers would need shared or object storage.
- There are no password-reset emails yet; an admin resets passwords from the command line.
