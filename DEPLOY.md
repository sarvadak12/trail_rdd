# Hosting RoadWatch for free

This setup costs nothing and is sized for a college or city pilot (roughly 20 to 500 users).

```
 Phone / laptop browser
        │
        ├── https://roadwatch.vercel.app        Frontend (React build) on Vercel: free, global CDN, never sleeps
        │
        └── https://roadwatch-api.duckdns.org   Backend on an Oracle Cloud Always Free ARM server
                 Caddy (automatic HTTPS)
                   └── backend container: FastAPI + YOLO, 2 processes
                         ├── PostgreSQL container (volume roadwatch-db)
                         └── /data volume: uploaded photos
```

Why this split:

* **Frontend on Vercel:** static files on a CDN load fast anywhere and never go to sleep.
* **Backend on Oracle Cloud Always Free:** the YOLO model needs 1 to 2 GB of RAM. Render's free plan has
  only 512 MB and sleeps after 15 minutes. Oracle's Always Free ARM server is a full virtual machine
  that stays on, with enough memory for the models and a disk that keeps the database and photos.
* **What makes it handle many users:**
  * Photo analysis runs in a worker thread, so login, map and reports keep responding while a photo is analysed.
  * Analyses are queued: each process handles `ROADWATCH_INFER_CONCURRENCY` photos at a time; others wait
    up to 60 s and then get a clear "server busy" message instead of crashing the server.
  * Several server processes (`WEB_CONCURRENCY`) share one PostgreSQL database through connection pools.
  * Uploads are capped at 15 MB.
  * The API only accepts calls from your website (`ROADWATCH_CORS_ORIGINS`).
  * Daily backups (`deploy/backup.sh`).

When you outgrow one server, see "Scaling further" at the end.

---

## Part 1: Backend server (about 45 minutes, once)

### 1.1 Create the server
1. Sign up at https://www.oracle.com/cloud/free/ (a card is needed for identity checks; Always Free resources are not charged).
2. Compute → Instances → **Create instance**.
   * Image: **Ubuntu 22.04 or 24.04**.
   * Shape: **Ampere → VM.Standard.A1.Flex**, 2 OCPU, 12 GB RAM (the Always Free limit for new accounts).
     If it says "out of capacity", try another availability domain or try again later.
   * Add your SSH public key (or let Oracle generate one and download it).
3. After it starts, note the **Public IP address**.
4. Open the web ports: Networking → your VCN → Security List → **Add Ingress Rules** for TCP **80** and **443** from `0.0.0.0/0`.

### 1.2 Get a free domain name
1. Go to https://www.duckdns.org, sign in, and create a name, e.g. `roadwatch-api`.
2. Set its IP to the server's public IP. Your backend address is now `roadwatch-api.duckdns.org`.

### 1.3 Install Docker and start RoadWatch
SSH in (`ssh ubuntu@<public-ip>`), then:

```bash
# Ubuntu's own firewall on Oracle images blocks 80/443 by default
sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 80 -j ACCEPT
sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 443 -j ACCEPT
sudo apt-get update && sudo apt-get install -y iptables-persistent
sudo netfilter-persistent save

# Docker
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker $USER && newgrp docker

# Code
git clone https://github.com/sarvadak12/trail_rdd.git
cd trail_rdd/deploy
cp .env.example .env
nano .env        # fill in DOMAIN, ROADWATCH_SECRET, the three database passwords, the website address, email settings

docker compose up -d --build     # first build takes 10 to 15 minutes
docker compose logs -f backend   # wait for "Application startup complete", then Ctrl+C
```

Check: open `https://roadwatch-api.duckdns.org/` in a browser. It should show `"status": "ok"`.

### 1.4 Daily backups
```bash
crontab -e
# add this line:
0 3 * * * /home/ubuntu/trail_rdd/deploy/backup.sh >> /home/ubuntu/backup.log 2>&1
```

### 1.5 Updating later
```bash
cd ~/trail_rdd && git pull && cd deploy && docker compose up -d --build
```
The database (`roadwatch-db` volume) and photos (`roadwatch-data` volume) are kept; new migrations are applied first.

**Updating a server that still uses SQLite?** Follow "Move the existing SQLite data" in `docs/POSTGRESQL.md` first. The old
file is already in the volume, so use `--sqlite /data/roadwatch.db` and leave out `-v` and `--copy-uploads-from`.

---

## Part 2: Frontend on Vercel (about 10 minutes)

1. Sign in at https://vercel.com with GitHub → **Add New → Project** → import `sarvadak12/trail_rdd`.
2. **Root Directory:** `frontend`. Framework: Vite (detected). Build: `npm run build`, output `dist`
   (also set in `frontend/vercel.json`, which also makes page reloads on `/camera`, `/map` etc. work).
3. **Environment Variables:** `VITE_API_BASE_URL` = `https://roadwatch-api.duckdns.org`
4. Deploy. You get an address like `https://roadwatch.vercel.app`.
5. Put that exact address into the server's `deploy/.env` as `ROADWATCH_APP_URL` and
   `ROADWATCH_CORS_ORIGINS`, then run `docker compose up -d` again.

Every push to the main branch redeploys the frontend automatically.

---

## Checks after going live
* Open the website on a phone over mobile data: Analyze a road → upload → result → save → appears on the map.
* Live camera works (it needs HTTPS, which both parts now have).
* Register and log in: the email code arrives.
* `docker compose logs backend` shows no errors.

## Tuning
| Setting (deploy/.env) | Default | When to change |
|---|---|---|
| `WEB_CONCURRENCY` | 2 | One per CPU core. Each process uses about 1 GB RAM. |
| `ROADWATCH_INFER_CONCURRENCY` | 1 | Keep at 1 on small CPUs; raise only with more cores. |
| `ROADWATCH_INFER_QUEUE_TIMEOUT` | 60 | Seconds a photo may wait before "server busy". |
| `ROADWATCH_MAX_UPLOAD_MB` | 15 | Largest photo accepted. |
| `ROADWATCH_PREDICT_PER_MINUTE` | 90 | Analyses one address may request per minute. 0 = no limit. |

Rough capacity on 2 ARM cores: one photo takes 1 to 3 s, so about 40 to 100 analyses per minute. Browsing the
map, reports and history is light and not affected by the queue.

## Scaling further (when one free server is not enough)
1. **Bigger server:** more cores and RAM, then raise `WEB_CONCURRENCY`. No code change.
2. **Separate the model:** run several backend containers behind Caddy (`reverse_proxy backend1:8000 backend2:8000`).
   They can share the PostgreSQL database. Photos must first move to storage that all of them can reach
   (a shared disk or object storage).
3. **GPU:** one GPU server analyses photos 10 to 50 times faster than a CPU.
