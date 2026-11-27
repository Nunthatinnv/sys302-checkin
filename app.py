"""CheckIn — class attendance with rotating QR codes.

Teacher: log in, create a course (with roster), start a session, show the
rotating QR on the projector, watch the live dashboard, export CSV.
Student: scan the QR, enter student ID, get on-time / late confirmation.

Every page footer shows which EC2 instance and AZ served it, which makes
load balancing, scaling and failover visible during the demo.
"""
from __future__ import annotations

import csv
import io
import os
import random
import re
import socket
import time
import urllib.request
import uuid
from functools import wraps

import segno
from flask import (Flask, Response, abort, jsonify, redirect, render_template,
                   request, session, url_for)

from codes import STEP, current_code, seconds_left, verify_code
from store import CheckinRejected, make_store


def instance_info() -> tuple[str, str]:
    """Return (instance-id, availability-zone) via IMDSv2, or hostname/local off EC2."""
    base = "http://169.254.169.254/latest"
    try:
        req = urllib.request.Request(f"{base}/api/token", method="PUT",
                                     headers={"X-aws-ec2-metadata-token-ttl-seconds": "300"})
        token = urllib.request.urlopen(req, timeout=0.5).read().decode()

        def meta(path):
            r = urllib.request.Request(f"{base}/meta-data/{path}", headers={"X-aws-ec2-metadata-token": token})
            return urllib.request.urlopen(r, timeout=0.5).read().decode()

        return meta("instance-id"), meta("placement/availability-zone")
    except Exception:
        return socket.gethostname(), "local"


def parse_roster(text: str) -> dict:
    """Lines like '65010001,Somchai Jaidee' or '65010001 Somchai Jaidee'."""
    roster = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        parts = re.split(r"[,\t]|\s+", line, maxsplit=1)
        sid = parts[0].strip()
        if sid:
            roster[sid] = parts[1].strip() if len(parts) > 1 else ""
    return roster


def create_app(store=None) -> Flask:
    app = Flask(__name__)
    # SECRET_KEY must be identical on every instance, otherwise a teacher's login
    # cookie breaks when the load balancer routes them to a different server.
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-only-change-me")
    app.config["ADMIN_KEY"] = os.environ.get("ADMIN_KEY", "admin")
    app.config["DEMO_MODE"] = os.environ.get("DEMO_MODE", "0") == "1"
    app.config["PERMANENT_SESSION_LIFETIME"] = 60 * 60 * 12

    db = store or make_store()
    instance_id, az = instance_info()

    @app.context_processor
    def inject_instance():
        return {"instance_id": instance_id, "az": az}

    def teacher_required(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            if session.get("teacher") or request.headers.get("X-Admin-Key") == app.config["ADMIN_KEY"]:
                return f(*args, **kwargs)
            if request.path.startswith("/api/"):
                return jsonify(error="unauthorized"), 401
            return redirect(url_for("login", next=request.path))
        return wrapper

    def session_or_404(sid):
        s = db.get_session(sid.upper())
        if not s:
            abort(404)
        return s

    def course_report(course):
        """Per-session counts + per-student attendance rate for a course."""
        sessions = list(reversed(db.list_sessions(course["course_id"])))  # oldest first
        roster = course.get("roster") or {}
        attendance = {}  # student_id -> {session_id: status}
        names = dict(roster)
        summary = []
        for s in sessions:
            rows = db.list_checkins(s["session_id"])
            for r in rows:
                attendance.setdefault(r["student_id"], {})[s["session_id"]] = r["status"]
                names.setdefault(r["student_id"], r.get("name", ""))
            late = sum(1 for r in rows if r["status"] == "late")
            summary.append({**s, "present": len(rows), "late": late,
                            "absent": max(len(roster) - len(rows), 0) if roster else None})
        students = []
        for sid in sorted(names):
            marks = attendance.get(sid, {})
            rate = (len(marks) / len(sessions) * 100) if sessions else 0
            students.append({"student_id": sid, "name": names[sid], "marks": marks,
                             "attended": len(marks), "rate": rate})
        bindings = db.list_bindings(course["course_id"])
        for st in students:
            st["bound_at"] = (bindings.get(st["student_id"]) or {}).get("bound_at")
        return sessions, summary, students

    # ------------------------------------------------------------------ health / demo
    @app.get("/health")
    def health():
        return jsonify(status="ok", instance=instance_id, az=az)

    @app.get("/demo/cpu")
    def demo_cpu():
        """Burn CPU for ?ms=… so the scaling policy can be triggered in the demo."""
        if not app.config["DEMO_MODE"]:
            abort(404)
        ms = max(1, min(int(request.args.get("ms", 200)), 2000))
        end, n = time.perf_counter() + ms / 1000, 0
        while time.perf_counter() < end:
            n += 1
        return jsonify(burned_ms=ms, instance=instance_id, az=az)

    # ------------------------------------------------------------------ public
    @app.get("/")
    def index():
        return render_template("index.html")

    @app.post("/go")
    def go():
        sid = (request.form.get("session_id") or "").strip().upper()
        return redirect(url_for("checkin_form", sid=sid)) if sid else redirect(url_for("index"))

    @app.route("/login", methods=["GET", "POST"])
    def login():
        error = None
        if request.method == "POST":
            if request.form.get("key") == app.config["ADMIN_KEY"]:
                session.permanent = True
                session["teacher"] = True
                nxt = request.args.get("next") or ""
                return redirect(nxt if nxt.startswith("/") else url_for("dashboard"))
            error = "Wrong key"
        return render_template("login.html", error=error)

    @app.get("/logout")
    def logout():
        session.clear()
        return redirect(url_for("index"))

    # ------------------------------------------------------------------ teacher
    @app.get("/dashboard")
    @teacher_required
    def dashboard():
        courses = db.list_courses()
        for c in courses:
            sessions = db.list_sessions(c["course_id"])
            c["session_count"] = len(sessions)
            c["open_sessions"] = [s for s in sessions if not s["closed"]]
            c["roster_size"] = len(c.get("roster") or {})
        return render_template("dashboard.html", courses=courses)

    @app.post("/courses")
    @teacher_required
    def create_course():
        name = (request.form.get("name") or "").strip()
        if not name:
            return redirect(url_for("dashboard"))
        c = db.create_course(name, parse_roster(request.form.get("roster", "")))
        return redirect(url_for("course_page", cid=c["course_id"]))

    @app.get("/courses/<cid>")
    @teacher_required
    def course_page(cid):
        course = db.get_course(cid) or abort(404)
        sessions, summary, students = course_report(course)
        return render_template("course.html", course=course, sessions=sessions,
                               summary=list(reversed(summary)), students=students)

    @app.post("/courses/<cid>/sessions")
    @teacher_required
    def start_session(cid):
        db.get_course(cid) or abort(404)
        title = (request.form.get("title") or "").strip() or time.strftime("Class %Y-%m-%d")
        try:
            late = max(0, min(int(request.form.get("late_after_min", 10)), 180))
        except ValueError:
            late = 10
        s = db.create_session(cid, title, late)
        return redirect(url_for("live_page", sid=s["session_id"]))

    @app.get("/courses/<cid>/export.csv")
    @teacher_required
    def export_csv(cid):
        course = db.get_course(cid) or abort(404)
        sessions, _, students = course_report(course)
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["student_id", "name"] + [s["title"] for s in sessions] + ["attended", "rate_%"])
        for st in students:
            marks = [{"on-time": "P", "late": "L"}.get(st["marks"].get(s["session_id"]), "A") for s in sessions]
            w.writerow([st["student_id"], st["name"], *marks, st["attended"], f"{st['rate']:.0f}"])
        return Response(buf.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition": f"attachment; filename=attendance-{cid}.csv"})

    @app.get("/sessions/<sid>/live")
    @teacher_required
    def live_page(sid):
        s = session_or_404(sid)
        return render_template("live.html", s=s, course=db.get_course(s["course_id"]), step=STEP)

    @app.post("/sessions/<sid>/close")
    @teacher_required
    def close_session(sid):
        s = session_or_404(sid)
        db.close_session(s["session_id"])
        return redirect(url_for("course_page", cid=s["course_id"]))

    @app.post("/courses/<cid>/students/<student_id>/reset-device")
    @teacher_required
    def reset_device(cid, student_id):
        db.get_course(cid) or abort(404)
        db.reset_binding(cid, student_id)
        return redirect(url_for("course_page", cid=cid) + "#students")

    @app.get("/api/sessions/<sid>/spotcheck")
    @teacher_required
    def spot_check(sid):
        s = session_or_404(sid)
        rows = db.list_checkins(s["session_id"])
        n = max(1, min(int(request.args.get("n", 3)), 10))
        pick = random.sample(rows, min(n, len(rows)))
        return jsonify(students=[{"student_id": r["student_id"], "name": r.get("name", "")} for r in pick])

    @app.get("/api/sessions/<sid>/live")
    @teacher_required
    def live_api(sid):
        s = session_or_404(sid)
        course = db.get_course(s["course_id"]) or {}
        roster = course.get("roster") or {}
        rows = db.list_checkins(s["session_id"])
        code = current_code(s["secret"])
        url = url_for("checkin_form", sid=s["session_id"], k=code, _external=True)
        present = {r["student_id"] for r in rows}
        return jsonify(
            closed=s["closed"], code=code, seconds_left=seconds_left(), url=url,
            qr=segno.make(url, error="m").svg_data_uri(scale=8, border=2),
            counts={"present": len(rows), "late": sum(r["status"] == "late" for r in rows),
                    "on_time": sum(r["status"] == "on-time" for r in rows),
                    "roster": len(roster), "absent": len([x for x in roster if x not in present])},
            checkins=list(reversed(rows)),
            absent=[{"student_id": k, "name": v} for k, v in sorted(roster.items()) if k not in present],
            instance=instance_id, az=az,
        )

    @app.get("/api/sessions/<sid>/code")
    @teacher_required
    def code_api(sid):
        s = session_or_404(sid)
        return jsonify(code=current_code(s["secret"]), seconds_left=seconds_left())

    # ------------------------------------------------------------------ student
    def with_device_cookie(resp, device_id):
        resp.set_cookie("dev", device_id, max_age=60 * 60 * 24 * 365, httponly=True, samesite="Lax")
        return resp

    @app.get("/c/<sid>")
    def checkin_form(sid):
        s = session_or_404(sid)
        course = db.get_course(s["course_id"]) or {}
        device_id = request.cookies.get("dev") or uuid.uuid4().hex
        resp = app.make_response(render_template(
            "checkin.html", s=s, course=course, code=request.args.get("k", ""),
            has_roster=bool(course.get("roster"))))
        return with_device_cookie(resp, device_id)

    @app.post("/c/<sid>")
    def checkin_submit(sid):
        s = session_or_404(sid)
        course = db.get_course(s["course_id"]) or {}
        roster = course.get("roster") or {}
        device_id = request.cookies.get("dev") or uuid.uuid4().hex
        student_id = (request.form.get("student_id") or "").strip()
        name = (request.form.get("name") or "").strip()
        code = (request.form.get("code") or "").strip()

        def result(ok, title, detail, status=200, record=None):
            resp = app.make_response((render_template("result.html", ok=ok, title=title, detail=detail,
                                                      s=s, course=course, record=record), status))
            return with_device_cookie(resp, device_id)

        if s["closed"]:
            return result(False, "Session closed", "The teacher has closed this check-in.", 410)
        if not student_id:
            return result(False, "Missing student ID", "Go back and enter your student ID.", 400)
        if not verify_code(s["secret"], code):
            return result(False, "Code expired", "The code changes every 30 seconds. Scan the QR on screen again.", 403)
        if roster and student_id not in roster:
            return result(False, "Not on the roster", f"{student_id} is not registered in {course.get('name')}.", 403)

        now = int(time.time())
        status = "late" if now > s["start_ts"] + s["late_after_min"] * 60 else "on-time"
        record = {"student_id": student_id, "course_id": s["course_id"],
                  "name": roster.get(student_id) or name, "ts": now,
                  "status": status, "served_by": instance_id, "az": az}
        try:
            db.add_checkin(s["session_id"], record, device_id)
        except CheckinRejected as e:
            title, msg = {
                "student": ("Already checked in", "This student ID has already checked in to this session."),
                "bound_elsewhere": ("Registered to another device",
                                    f"{student_id} is registered to a different phone for this course. "
                                    "If you changed phones, ask your lecturer to reset your device."),
                "device_taken": ("Device registered to another student",
                                 "This phone is already registered to a different student in this course."),
            }[e.reason]
            return result(False, title, msg, 409)
        return result(True, "Checked in" if status == "on-time" else "Checked in (late)",
                      f"{record['name'] or student_id} · {time.strftime('%H:%M:%S', time.localtime(now))}",
                      record=record)

    @app.template_filter("clock")
    def clock(ts):
        return time.strftime("%H:%M:%S", time.localtime(int(ts)))

    @app.template_filter("datetime")
    def datetime_filter(ts):
        return time.strftime("%d %b %Y %H:%M", time.localtime(int(ts)))

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=True)
