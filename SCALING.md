# How RoadWatch handles a crowd

This explains what happens when many people use RoadWatch at the same time, and how to test it.
Hosting steps are in `DEPLOY.md`.

## Where the load comes from
| Action | Cost per request | Share of traffic (typical) |
|---|---|---|
| Opening the map, reports, road history | A few milliseconds (indexed PostgreSQL queries) | Most |
| Saving a report, voting, logging in | A few milliseconds | Some |
| **Analysing a photo** (`POST /predict`) | **1 to 3 s of CPU** (YOLO + segmentation) | Few, but the expensive part |

So the design question is: how do we keep photo analysis from slowing everything else down?

## What the code does

1. **Analysis never blocks the rest of the server.** The model runs in a worker thread
   (`run_in_threadpool`), so the map, reports and login keep answering while photos are analysed.
2. **A queue in front of the model.** Each server process analyses `ROADWATCH_INFER_CONCURRENCY`
   photos at a time (default 1, which is fastest on a small CPU). Other photos wait their turn. If a
   photo waits longer than `ROADWATCH_INFER_QUEUE_TIMEOUT` (60 s), the person gets
   "The server is busy… try again in a minute" (HTTP 503) instead of the server running out of memory.
3. **Several processes.** `WEB_CONCURRENCY` server processes (default 2) run side by side, each with
   its own copy of the model, so two photos are analysed in parallel on a 2-core server.
4. **Shared database made for parallel use.** Every process has a pool of PostgreSQL connections. Reads never wait
   for writes, and database calls run in worker threads, so one slow query does not hold up other people.
5. **Fair use.** One address can request at most `ROADWATCH_PREDICT_PER_MINUTE` analyses per minute
   (default 90; live scan alone uses about 30), so a single runaway client cannot fill the queue (HTTP 429).
6. **Smaller uploads.** The browser shrinks photos to at most 2560 px before analysis (a 6 MB phone
   photo becomes about 1 MB). Uploads are faster on mobile data and the server decodes them faster.
   The original photo is still stored with the saved report.
7. **Live camera waits its turn.** Each phone has one frame on its way at most, photos are analysed before live frames, and
   `ROADWATCH_LIVE_MAX_FPS` / `ROADWATCH_LIVE_MAX_SESSIONS` limit the load. On 2 CPU cores expect about 6 frames per
   second in total, shared by everyone; use a GPU for more than one or two people at once.
8. **Limits.** Uploads over `ROADWATCH_MAX_UPLOAD_MB` (15 MB) are refused before any work is done.
9. **Caddy in front** (hosting setup) compresses JSON responses and handles HTTPS, so the Python
   processes only do application work.

## Expected capacity
On a 2-core server (e.g. Oracle Always Free ARM) with the defaults:

* About **40 to 100 photo analyses per minute** in total.
* Browsing (map, reports, history) stays fast during analysis, since it is not in the queue.
* With typical use (most people browse, a few analyse), this serves a pilot of a few hundred users.

To serve more: a bigger server and a higher `WEB_CONCURRENCY` (no code change), then several servers
with shared photo storage (see the end of `DEPLOY.md`).

## Testing it on your laptop

```bash
pip install locust
# all simulated users come from one computer, so switch off the per-address limit for the test
set ROADWATCH_PREDICT_PER_MINUTE=0          # Windows (export ... on Linux/macOS)
cd backend && python app.py                 # terminal 1
cd backend/loadtest && locust -H http://localhost:8000   # terminal 2
```

Open http://localhost:8089, enter 50 users and a spawn rate of 5, and press Start. Watch:

* **Median and 95th-percentile response time** for `GET /api/road-areas` and `GET /api/reports`.
  They should stay low (well under 1 s) even while photos are being analysed.
* **`POST /predict` response time** grows as the queue fills, and some requests get 503
  instead of the server failing. That is the queue protecting the server.
* **Failures**: there should be none apart from these expected 503s.

Screenshots of the Locust charts make good evidence for the project report and viva.
