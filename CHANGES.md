# Live road damage detection

- `backend/live.py` (new): WebSocket `/ws/detect`, tracking of defects between frames, limits. Uses the loaded `best.pt`.
- `backend/app.py`: registers it. Uploaded photos are analysed before live frames. `/predict` answers are unchanged.
- `frontend/src/pages/LiveCamera.jsx`: live boxes, labels, confidence and GPS over the video; collects one photo per defect.
  Falls back to `/predict` every 2 s when the live connection is not available.
- `frontend/src/components/roadwatch/LiveReview.jsx` (new): check, untick, confirm, then save as normal reports.
- `frontend/src/lib/liveDetection.js`, `liveSocket.js` (new) with tests; `backend/test_live.py` (new).
- `saveAnalysisReport` can store when the photo was taken (`capture_time`, an existing column). No database change.
- New package: `websockets`.

---

# PostgreSQL replaces SQLite

- PostgreSQL is the only database the server uses (`DATABASE_URL`). Same ten tables, columns, keys and API responses.
- `backend/pg.py`: connection pool (SQLAlchemy + psycopg 3), encrypted remote connections, clear start-up errors.
- `backend/alembic/`: schema migrations, applied only by `python db.py migrate`. Starting the server changes nothing.
- `backend/migrate_sqlite_to_postgres.py`: copies `roadwatch.db` in one transaction and saves only if every row reads
  back identical. The SQLite file is only read. Safe to repeat.
- Checks that relied on SQLite's one-writer-at-a-time now use database locks: sign-in code attempts, first account =
  admin, duplicate photos, one road patch per place, patch statistics.
- Database calls run in worker threads; an unreachable database gives a 503 with a plain message.
- Photos are written to disk completely before they get their final name.
- `db.py`, `seed_demo.py` command lines now read `backend/.env`. `.env.<ROADWATCH_ENV>` files are supported.
- `deploy/`: PostgreSQL service with separate owner / app roles, backup and restore scripts, development database.
- Tests run on a temporary PostgreSQL database. `test_migration_adds_columns_keeps_data_and_backs_up` tested the old
  SQLite column upgrade and is replaced by the migration tests in `test_postgres.py`.

---

# Fix: no sign-in code email / "Backend error (404)" on Resend code

- Frontend (`lib/authFlow.js`, `lib/AuthContext.jsx`): the code screen opens only for a real sign-in challenge.
  An outdated backend (which answers login with a token, sends no email and has no `/api/auth/login/resend`)
  now gets a clear "restart the backend" message instead of an empty code screen and a 404 on Resend.
- Backend (`mailer.py`, `app.py`): start-up report of the email settings (no secrets) with warnings for a missing
  `.env`, SMTP host, password or sender and for the development `file` outbox; each send/failure logged with the
  reason; SMTP security follows the port when not set (465 -> ssl); `python mailer.py check|test`;
  `GET /` shows `"auth_flow": "email-otp-v1"`.
- Tests: 7 new backend tests (SMTP delivery of login + resend codes, SMTP login rejected -> 503 without a session,
  unreachable server, port/security, start-up report, file mode, auth routes registered) and
  `frontend/src/lib/authFlow.test.mjs`.

---

# Accounts: email verification, sign-in codes, report history; Road Map clean-up

- Registration stores the account unverified and emails a 6-digit code + link (`backend/auth.py`,
  `backend/mailer.py`). Every sign-in needs a 6-digit code emailed to the account (5 min, single use,
  5 attempts, 45 s resend cooldown, hourly cap). Tokens are only issued after the code is verified.
- Server-side sessions (`auth_sessions`): logout and password changes really end sessions; old tokens are refused.
- Database (automatic, repeatable, backed up first): `users.email_verified`, `users.email_verified_at`, new
  `auth_codes`, `auth_sessions`, `auth_events` tables. See `backend/migrations/001_email_verification_otp_sessions.sql`.
- Reports: a user can no longer overwrite another user's photo by re-using a report id; failed saves remove the
  stored photo; the same photo cannot be saved twice by one user; photos are served only via signed, expiring
  links; reporters' emails are no longer returned to other users; `mine=1` without a session returns nothing.
- Frontend: sign-in code and email-verification screens (`CodeStep.jsx`), `/verify-email` page for the link,
  "My reports" on the Profile page, protected pages return to where you were after signing in.
- Road Map page: removed the animated road / moving-cars section under the hero (`RoadDrive` and its CSS).
- New tests: `backend/test_auth_otp.py` (35 tests); `test_api.py` uses the new sign-in flow.

---

# UI polish (interaction and motion)

- Results page and saved reports: detections are linked to the photo. Pointing at (or tabbing to) a
  defect in the list, in the score breakdown table, or on the photo highlights its box, dims the
  others and shows its confidence. Boxes are coloured by severity (red high, orange medium, yellow low).
- Per-road quality chart: shaded Good / Fair / Poor / Critical bands, points coloured by category,
  hover shows the category.
- Map: pointing at a location in the list draws a ring around its pin.
- Pages fade in on navigation; Process, Snapshot, FAQ and the report grid reveal on scroll
  (other sections already did). All motion follows the OS "reduce motion" setting.
- Frontend now defaults to http://127.0.0.1:8000 for the backend.

---

# RoadWatch v3: Supabase replaced by a local SQLite backend

- New `backend/db.py` (SQLite storage, accounts, 75 m road-patch grouping with haversine distance,
  road statistics, trend and quality history) and `backend/api.py` (REST API at `/api`).
- Photos are saved in `backend/uploads/` and served at `/uploads/...`.
- `app.py` mounts the API and uploads; it now listens on 127.0.0.1 and prints a clickable localhost link.
- Frontend: `services/api.js`, `lib/AuthContext.jsx`, login/register, change-password and
  forgot-password pages now use the backend; `lib/supabaseClient.js` removed. No `.env.local` is
  needed for a local run.
- Fixed: the profile page and mobile menu called `logout()`, which did not exist (crash on sign-out).
- First registered account becomes admin; `python db.py make-admin|reset-password ...` for admin tasks.
- `backend/test_api.py`: 9 end-to-end API tests. The old Supabase SQL moved to `supabase_legacy/`.

---

# RoadWatch v2 changes

## Backend
- New `backend/scoring.py`: Road Condition Index **RCI-v2.0**. The score now uses damage size
  (box area), type weight and confidence, with PCI-style diminishing returns. Severity comes from
  type x size, not from model confidence. Adds a per-detection `score_breakdown` and `recommendations`.
- `app.py`: confidence threshold 0.10 -> 0.25 (set with `ROADWATCH_CONF`); NMS IoU 0.5; respects phone
  photo rotation (EXIF); no longer shrinks the image before YOLO; "primary" defect = most severe.
- New `backend/test_scoring.py` (pytest).

## Frontend
- Removed the duplicate scoring code from `services/api.js`; the backend is the single source of truth.
- Category "Better" renamed to **"Fair"** (old rows still display correctly).
- Results page: new "How this score was calculated" table; recommendations now appear.
- Fixed the public report form: it passed `image` but the service read `imageFile`, so every
  submission failed; manual reports were also saved at (0,0) with a fake score of 100 "Good".
  Manual reports are now saved unrated, with no location unless one is given, and keep name/email/description.
- Saves `scoring_version` and `affected_area_ratio` with each report.

## Database: run `roadwatch_v2_migration.sql`
- Road-area stats (report count, contributors, current/previous score, condition, trend) are kept
  correct by a trigger; the count no longer increases on failed saves.
- `quality_history` is now actually filled (it was never written before), and existing reports are backfilled.
- Removed the policy that let any signed-in user edit any road area.

---

# RoadWatch – Upload / report / Road History changes

No new dependencies, no new routes, no backend or auth changes, **no database migration required**
(uses road_reports, damage_detections and the road-images bucket from supabase_setup.sql v2).

## New files (frontend/src)
- lib/geo.js – coordinate validation, browser geolocation wrapper, local JPEG EXIF GPS reader
- lib/reportExport.js – report model + PDF (existing jspdf, lazy-loaded) + JSON download
- components/roadwatch/LocationPanel.jsx – Add Current Location / Add Geotag / Skip Location
- components/roadwatch/SaveReportPanel.jsx – save / saving / saved / failed+retry / sign-in states
- components/roadwatch/DownloadReportButton.jsx – shared PDF/JSON button

## Changed files
- pages/Upload.jsx – new flow (same analyzeRoadImage call), scan animation, report, location, download, save
- components/roadwatch/DetectionResult.jsx – now the report summary (ID, time, status, location, recommendations slot)
- services/api.js – + saveAnalysisReport(); normalizeAnalysis keeps the service's own score/summary and
  converts boxes; normalizeReport reads description/confidence/location correctly; history filters fixed
- components/roadwatch/ReportCard.jsx – report ID, types, detection count, geotag status, View/Download
- pages/ReportDetail.jsx – Download buttons, quality, location source, visibility
- pages/RoadMap.jsx – "View report" link in the marker popup

## How saving works
1. Analysis succeeds -> a report UUID is created in the browser (used as road_reports.id).
2. "Save report" (signed-in users): image -> road-images/reports/<uuid>.<ext>, one road_reports row,
   one damage_detections insert, then the row is read back. Only then does the UI say "saved".
3. Retry/double click is safe: same id, same image path; an existing row counts as saved; if detections
   fail the report row is removed so nothing is half-saved.
4. Reports are private (is_public=false) unless "Share publicly" is ticked. Coordinates are stored only if
   confirmed; otherwise latitude/longitude are NULL.
Road History, Reports, Map, Admin, Home stats and deterioration charts already read road_reports, so saved
reports appear there without further changes.
