-- Schema of the original SQLite database (roadwatch.db). Used only to test migrate_sqlite_to_postgres.py.
CREATE TABLE users (
  id            TEXT PRIMARY KEY,
  email         TEXT NOT NULL UNIQUE COLLATE NOCASE,
  full_name     TEXT,
  password_hash TEXT NOT NULL,
  role          TEXT NOT NULL DEFAULT 'user' CHECK (role IN ('user', 'admin')),
  avatar_url    TEXT,
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL
, email_verified INTEGER NOT NULL DEFAULT 0, email_verified_at TEXT);
CREATE TABLE road_areas (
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
, name_source TEXT, name_reason TEXT, name_locked INTEGER NOT NULL DEFAULT 0, osm_status TEXT, osm_reason TEXT, osm_way_id TEXT, osm_highway TEXT, osm_distance_m REAL, locality TEXT, district TEXT, state TEXT, postcode TEXT, full_address TEXT, renamed_by TEXT, renamed_at TEXT);
CREATE TABLE road_reports (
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
, road_name TEXT, road_name_source TEXT, osm_status TEXT, osm_way_id TEXT, address_json TEXT);
CREATE TABLE damage_detections (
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
CREATE TABLE quality_history (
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
CREATE TABLE report_votes (
  report_id  TEXT NOT NULL REFERENCES road_reports(id) ON DELETE CASCADE,
  voter      TEXT NOT NULL,           -- "u:<user id>" when signed in, otherwise "d:<device id>"
  value      INTEGER NOT NULL,        -- 1 = confirm, -1 = dispute
  created_at TEXT NOT NULL,
  PRIMARY KEY (report_id, voter)
);
CREATE TABLE notifications (
  id         TEXT PRIMARY KEY,
  user_id    TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  title      TEXT,
  message    TEXT,
  type       TEXT,
  link       TEXT,
  is_read    INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);
CREATE TABLE auth_codes (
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
CREATE TABLE auth_sessions (
  id           TEXT PRIMARY KEY,
  user_id      TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created_at   TEXT NOT NULL,
  expires_at   REAL NOT NULL,
  revoked_at   TEXT,
  user_agent   TEXT
);
CREATE TABLE auth_events (
  key   TEXT NOT NULL,          -- user id or normalised email
  kind  TEXT NOT NULL,          -- send_verify_email | send_login | login_failed
  at    REAL NOT NULL
);
CREATE INDEX road_areas_lat_idx ON road_areas (centre_lat, centre_lng);
CREATE INDEX road_reports_created_idx ON road_reports (created_at);
CREATE INDEX road_reports_area_idx    ON road_reports (road_area_id);
CREATE INDEX road_reports_user_idx    ON road_reports (user_id);
CREATE INDEX damage_detections_report_idx ON damage_detections (report_id);
CREATE INDEX quality_history_area_idx ON quality_history (road_area_id, report_date);
CREATE INDEX report_votes_report_idx ON report_votes (report_id);
CREATE INDEX auth_codes_user_idx ON auth_codes (user_id, purpose, created_at);
CREATE INDEX auth_codes_link_idx ON auth_codes (link_hash);
CREATE INDEX auth_sessions_user_idx ON auth_sessions (user_id);
CREATE INDEX auth_events_idx ON auth_events (key, kind, at);
CREATE INDEX road_areas_osm_way_idx ON road_areas (osm_way_id);
CREATE INDEX road_reports_user_hash_idx ON road_reports (user_id, image_hash);