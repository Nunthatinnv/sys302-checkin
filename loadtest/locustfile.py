"""Load test: simulate a lecture hall checking in at once.

Setup:
  1. Log in as teacher, create a course WITHOUT a roster, start a session.
  2. Note the session code (6 letters) shown on the live page.

Run (from your laptop):
  pip install locust
  ADMIN_KEY=<key> SESSION_ID=<code> locust -f loadtest/locustfile.py --host http://<ALB-DNS>
  then open http://localhost:8089 and start e.g. 300 users, spawn rate 30.

CpuUser hits /demo/cpu to push CPU above the 50% target, so the web
Auto Scaling group scales out within a few minutes.
"""
import os
import random

from locust import HttpUser, between, task

ADMIN_KEY = os.environ.get("ADMIN_KEY", "admin")
SESSION_ID = os.environ.get("SESSION_ID", "")


class Student(HttpUser):
    weight = 3
    wait_time = between(1, 3)

    @task(1)
    def home(self):
        self.client.get("/")

    @task(4)
    def check_in(self):
        if not SESSION_ID:
            return
        self.client.cookies.clear()  # new "phone" each time
        code = self.client.get(f"/api/sessions/{SESSION_ID}/code",
                               headers={"X-Admin-Key": ADMIN_KEY}, name="/api/code").json()["code"]
        self.client.get(f"/c/{SESSION_ID}?k={code}", name="/c/[sid]")
        with self.client.post(f"/c/{SESSION_ID}", name="/c/[sid] POST", catch_response=True,
                              data={"student_id": f"LT{random.randint(0, 10**8):08d}",
                                    "name": "Load Test", "code": code}) as r:
            if r.status_code in (200, 409):  # 409 = duplicate, still a valid response
                r.success()


class CpuUser(HttpUser):
    weight = 1
    wait_time = between(0.5, 1)

    @task
    def burn(self):
        self.client.get("/demo/cpu?ms=300", name="/demo/cpu")
