"""
Crowd test for RoadWatch: many simulated people browsing and analysing photos at once.

Install once:   pip install locust
Run (backend running on port 8000):
    cd backend/loadtest
    locust -H http://localhost:8000
Open http://localhost:8089, set e.g. 100 users, spawn rate 10, and press Start.
Or without the web page (100 users for 3 minutes, results in results_*.csv):
    locust -H http://localhost:8000 --headless -u 100 -r 10 -t 3m --csv results

Most visitors only look at the map, reports and road history; a smaller share analyse a photo.
The task weights below follow that (8 views for every 1 analysis). Change them to test other mixes.

All simulated users come from your one computer, so switch off the per-address limit while testing:
    set ROADWATCH_PREDICT_PER_MINUTE=0      (Windows)   or   export ROADWATCH_PREDICT_PER_MINUTE=0
and then start the backend.
"""
import os
import random

from locust import HttpUser, between, task

DEMO = os.path.join(os.path.dirname(__file__), "..", "demo")
PHOTOS = [os.path.join(DEMO, f) for f in sorted(os.listdir(DEMO)) if f.lower().endswith((".jpg", ".jpeg", ".png"))]


class Visitor(HttpUser):
    wait_time = between(2, 8)   # seconds a person spends reading before the next click

    @task(3)
    def road_map(self):
        self.client.get("/api/road-areas", name="GET /api/road-areas")

    @task(3)
    def reports(self):
        self.client.get("/api/reports", params={"limit": 20}, name="GET /api/reports")

    @task(2)
    def history(self):
        self.client.get("/api/deterioration", name="GET /api/deterioration")

    @task(1)
    def analyse_photo(self):
        if not PHOTOS:
            return
        path = random.choice(PHOTOS)
        with open(path, "rb") as fh:
            files = {"image": (os.path.basename(path), fh, "image/jpeg")}
            # 503 (queue full) and 429 (too many from one address) are expected under heavy load:
            # they are the server protecting itself, so they are not counted as failures.
            with self.client.post("/predict", files=files, name="POST /predict", catch_response=True) as r:
                if r.status_code in (429, 503):
                    r.success()
