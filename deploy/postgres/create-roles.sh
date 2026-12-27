#!/bin/sh
# Creates the RoadWatch database and its two roles. Docker runs this once, when the database volume is empty.
# On your own PostgreSQL server, run it as the postgres user with the two passwords set (see docs/POSTGRESQL.md).
#   roadwatch_owner  owns the tables; used only for migrations and restores
#   roadwatch_app    used by the running server: may read and write rows, cannot create, alter or drop tables
set -eu
: "${ROADWATCH_DB_OWNER_PASSWORD:?set ROADWATCH_DB_OWNER_PASSWORD}" "${ROADWATCH_DB_APP_PASSWORD:?set ROADWATCH_DB_APP_PASSWORD}"
export ROADWATCH_DB_OWNER_PASSWORD ROADWATCH_DB_APP_PASSWORD

psql -v ON_ERROR_STOP=1 -U "${POSTGRES_USER:-postgres}" -d postgres <<'SQL'
\set owner_pw `printenv ROADWATCH_DB_OWNER_PASSWORD`
\set app_pw `printenv ROADWATCH_DB_APP_PASSWORD`
CREATE ROLE roadwatch_owner LOGIN PASSWORD :'owner_pw';
CREATE ROLE roadwatch_app   LOGIN PASSWORD :'app_pw';
CREATE DATABASE roadwatch OWNER roadwatch_owner ENCODING 'UTF8' TEMPLATE template0;
REVOKE ALL ON DATABASE roadwatch FROM PUBLIC;
GRANT CONNECT ON DATABASE roadwatch TO roadwatch_app;
\connect roadwatch
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE, CREATE ON SCHEMA public TO roadwatch_owner;
GRANT USAGE ON SCHEMA public TO roadwatch_app;
-- Tables that migrations create later are usable by the server automatically.
ALTER DEFAULT PRIVILEGES FOR ROLE roadwatch_owner IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO roadwatch_app;
ALTER DEFAULT PRIVILEGES FOR ROLE roadwatch_owner IN SCHEMA public
  GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO roadwatch_app;
SQL
