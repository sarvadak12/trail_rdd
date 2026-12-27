# RoadWatch on PostgreSQL

RoadWatch stores its data in PostgreSQL on a server you control. Photos are files on the same server's disk; the
database stores their paths. The website never talks to the database, only to the backend.

```
phones / laptops ──HTTPS──▶ Caddy ──▶ backend ──▶ PostgreSQL   (volume roadwatch-db)
                                          └─────▶ photos       (volume roadwatch-data, /data/uploads)
```

**Using RoadWatch from several devices:** open the hosted website on all of them. Do not run a second backend on a
laptop against the production database: photos uploaded there would stay on that laptop.

## 1. Create the database

### Option A: everything on one server (recommended)
Follow `DEPLOY.md` to create the server, then:
```bash
cd trail_rdd/deploy
cp .env.example .env
nano .env                  # DOMAIN, ROADWATCH_SECRET, email, and three passwords from: openssl rand -hex 24
docker compose up -d --build
```
This starts PostgreSQL 17, creates the database and roles, applies the migrations, then starts the backend.
Moving existing data? Do step 2 before opening the site.

To look at the database from your computer, use an SSH tunnel (port 5432 is not open to the internet):
```bash
ssh -N -L 5433:localhost:5432 ubuntu@<server>       # leave it running; connect to localhost:5433
```

### Option B: PostgreSQL on its own server (Ubuntu)
```bash
sudo apt install -y postgresql postgresql-contrib     # version 14 or newer
sudo -u postgres env ROADWATCH_DB_OWNER_PASSWORD=... ROADWATCH_DB_APP_PASSWORD=... sh -s < deploy/postgres/create-roles.sh

# certificate, so the backend can check it is talking to the right server
cd "$(sudo -u postgres psql -Atc 'show data_directory')"
sudo -u postgres openssl req -new -x509 -days 825 -nodes -subj /CN=db.example.com \
     -addext "subjectAltName=DNS:db.example.com" -out server.crt -keyout server.key
sudo -u postgres chmod 600 server.key
sudo -u postgres psql -c "ALTER SYSTEM SET listen_addresses='*'" -c "ALTER SYSTEM SET ssl=on" \
     -c "ALTER SYSTEM SET ssl_cert_file='server.crt'" -c "ALTER SYSTEM SET ssl_key_file='server.key'"
```
Add to `pg_hba.conf` (path: `sudo -u postgres psql -Atc 'show hba_file'`), with the backend server's IP address:
```
hostssl  roadwatch  roadwatch_app,roadwatch_owner  <backend-ip>/32  scram-sha-256
```
```bash
sudo ufw allow OpenSSH && sudo ufw allow from <backend-ip> to any port 5432 proto tcp && sudo ufw enable
sudo systemctl restart postgresql
```
Copy `server.crt` (not the key) to the backend server, and set in `backend/.env`:
```
DATABASE_URL=postgresql+psycopg://roadwatch_app:<app password>@db.example.com:5432/roadwatch?sslmode=verify-full&sslrootcert=/path/server.crt
ROADWATCH_MIGRATION_DATABASE_URL=postgresql+psycopg://roadwatch_owner:<owner password>@db.example.com:5432/roadwatch?sslmode=verify-full&sslrootcert=/path/server.crt
```
Then `python db.py migrate`. (`deploy/docker-compose.yml` is written for option A.)

### Development on your computer
```bash
docker compose -f deploy/docker-compose.dev.yml up -d
cp backend/.env.example backend/.env       # set DATABASE_URL to the development address shown in that file
cd backend && pip install -r requirements.txt && python db.py migrate && python app.py
cd frontend && npm install && npm run dev  # second terminal
```

## 2. Move the existing SQLite data

1. **Stop the old backend**, so nothing is saved while you copy.
2. Keep the old **secret**: put the content of `backend/.roadwatch_secret` (or the old `ROADWATCH_SECRET`) in the new
   `ROADWATCH_SECRET`. Otherwise everyone has to sign in again.
3. Copy the data.

**On your own computer / option B** (from `backend/`):
```bash
python db.py migrate
python migrate_sqlite_to_postgres.py --dry-run
python migrate_sqlite_to_postgres.py
```
**Option A** (from your computer, then on the server):
```bash
ssh ubuntu@<server> mkdir -p old
scp -r backend/roadwatch.db backend/uploads ubuntu@<server>:old/
# if a file roadwatch.db-wal is still there after stopping the backend, copy it too

cd ~/trail_rdd/deploy
docker compose run --rm migrate
docker compose run --rm -v ~/old:/old:ro migrate python migrate_sqlite_to_postgres.py \
    --sqlite /old/roadwatch.db --copy-uploads-from /old/uploads --log-file /data/migration.log --dry-run
# run it again without --dry-run, then:
docker compose up -d
```
Success ends with "Saved. Every copied row was read back and is identical to the original." and exit code 0.
The SQLite file is only read; keep it as an archive. Running the script again adds no duplicates, and it stops by
itself once the new app is in use. Compare at any time with `--verify-only`.

## 3. Everyday commands (in `backend/`; on the server put `docker compose run --rm migrate` in front)

| Command | What it does |
|---|---|
| `python db.py migrate` | Create the tables / apply new migrations. Backs up first when the schema changes |
| `python db.py status` | Database address, schema version, row counts |
| `python db.py backup [folder]` | Save a compressed copy (needs `pg_dump`) |
| `python -m pytest -q` | Tests; needs `ROADWATCH_TEST_DATABASE_URL` (see `conftest.py`), never uses `DATABASE_URL` |

### Changing the schema later
```bash
alembic revision -m "add reviewed_at to reports"      # creates alembic/versions/<id>_....py
# write the SQL in upgrade(), e.g. op.execute("ALTER TABLE road_reports ADD COLUMN reviewed_at TIMESTAMPTZ")
python db.py migrate
```
Starting the server never changes the schema. It stops with a message if a migration is waiting.

## 4. Backup and restore

```bash
crontab -e      # 0 3 * * * /home/ubuntu/trail_rdd/deploy/backup.sh >> /home/ubuntu/backup.log 2>&1
./restore.sh ~/roadwatch-backups/roadwatch-<time>.dump ~/roadwatch-backups/roadwatch-<time>-photos.tar.gz
```
`backup.sh` saves the database and the photos and keeps 14 days. **Copy the backups to another computer** as well;
a backup on the same disk does not survive losing the server. Practise a restore once before you need it.
`docker compose down` keeps the data. **`docker compose down -v` deletes the database and photos.**

Without Docker: `python db.py backup`, and
`pg_restore -d roadwatch --clean --if-exists --no-owner --role=roadwatch_owner --single-transaction <file>` as `postgres`.

## 5. Access and passwords

| Role | Used by | May |
|---|---|---|
| `roadwatch_app` | running server | read and write rows; not create, alter or drop tables |
| `roadwatch_owner` | `db.py migrate`, restore | own and change the tables |
| `postgres` | administrator, backups | everything |

Passwords live only in `deploy/.env` or `backend/.env` (both git-ignored). Changing them in `.env` alone is not enough:
```bash
docker compose exec postgres psql -U postgres -c '\password roadwatch_app'     # then edit .env, then: docker compose up -d
```

## 6. Schema

The ten tables, exactly as created: `backend/alembic/versions/0001_initial_schema.py`.

| Table | Linked to |
|---|---|
| users | |
| road_areas | |
| road_reports | users, road_areas (link is cleared if they are deleted) |
| damage_detections, report_votes | road_reports (deleted with it) |
| quality_history | road_areas, road_reports (deleted with them) |
| notifications, auth_codes, auth_sessions | users (deleted with them) |
| auth_events | |

No table or column was removed or renamed. `row_seq` was added to four tables to replace SQLite's hidden `rowid`.

## 7. Problems

| Message | Fix |
|---|---|
| `DATABASE_URL is not set` | Create `backend/.env` from `.env.example` |
| `The database ... is not ready` | `python db.py migrate` |
| `password authentication failed` | Password differs from the one the database was created with (section 5) |
| `server certificate ... does not match` | The host in `DATABASE_URL` must be the name in the certificate |
| `permission denied to create extension "citext"` | Run the migration as `roadwatch_owner`; on Ubuntu install `postgresql-contrib` |
| `too many clients already` | Lower `WEB_CONCURRENCY` or `ROADWATCH_DB_MAX_OVERFLOW` |
