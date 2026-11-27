import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app, parse_roster  # noqa: E402
from codes import current_code, verify_code  # noqa: E402
from store import DuplicateCheckin, MemoryStore  # noqa: E402


@pytest.fixture
def ctx():
    store = MemoryStore()
    app = create_app(store)
    app.config.update(TESTING=True, ADMIN_KEY="k")
    return app, store


def login(client):
    return client.post("/login", data={"key": "k"})


def test_codes_rotate_and_grace():
    assert verify_code("s", current_code("s", 1000), 1000)
    assert verify_code("s", current_code("s", 1000), 1030)      # previous window ok
    assert not verify_code("s", current_code("s", 1000), 1065)  # two windows later: expired
    assert not verify_code("s", "abc", 1000)


def test_parse_roster():
    assert parse_roster("1,A B\n2 C\n\n3") == {"1": "A B", "2": "C", "3": ""}


def test_teacher_pages_need_login(ctx):
    app, _ = ctx
    c = app.test_client()
    assert c.get("/dashboard").status_code == 302
    assert c.get("/api/sessions/X/live").status_code == 401
    assert login(c).status_code == 302
    assert c.get("/dashboard").status_code == 200


def test_full_flow(ctx):
    app, store = ctx
    t = app.test_client()
    login(t)
    t.post("/courses", data={"name": "SYS-302", "roster": "6501,Ann\n6502,Ben"})
    course = store.list_courses()[0]
    r = t.post(f"/courses/{course['course_id']}/sessions", data={"title": "W1", "late_after_min": "10"})
    sid = r.headers["Location"].split("/")[-2]
    live = t.get(f"/api/sessions/{sid}/live").get_json()
    assert live["counts"] == {"present": 0, "late": 0, "on_time": 0, "roster": 2, "absent": 2}
    code = live["code"]

    phone1, phone2, phone3 = app.test_client(), app.test_client(), app.test_client()
    phone1.get(f"/c/{sid}?k={code}")
    assert phone1.post(f"/c/{sid}", data={"student_id": "6501", "code": code}).status_code == 200
    # same student again from another phone -> rejected
    phone2.get(f"/c/{sid}")
    assert phone2.post(f"/c/{sid}", data={"student_id": "6501", "code": code}).status_code == 409
    # same phone, different student -> rejected (buddy punching)
    assert phone1.post(f"/c/{sid}", data={"student_id": "6502", "code": code}).status_code == 409
    # wrong code, not on roster
    phone3.get(f"/c/{sid}")
    assert phone3.post(f"/c/{sid}", data={"student_id": "6502", "code": "000000" if code != "000000" else "111111"}).status_code == 403
    assert phone3.post(f"/c/{sid}", data={"student_id": "9999", "code": code}).status_code == 403

    live = t.get(f"/api/sessions/{sid}/live").get_json()
    assert live["counts"]["present"] == 1 and live["counts"]["absent"] == 1
    assert live["checkins"][0]["name"] == "Ann"

    assert t.get(f"/courses/{course['course_id']}").status_code == 200
    csv_text = t.get(f"/courses/{course['course_id']}/export.csv").get_data(as_text=True)
    assert "6501,Ann,P,1,100" in csv_text and "6502,Ben,A,0,0" in csv_text

    t.post(f"/sessions/{sid}/close")
    assert phone3.post(f"/c/{sid}", data={"student_id": "6502", "code": code}).status_code == 410


def test_late_status(ctx):
    app, store = ctx
    c = store.create_course("C", {})
    s = store.create_session(c["course_id"], "S", 0)
    store.sessions[s["session_id"]]["start_ts"] -= 120
    p = app.test_client()
    p.get(f"/c/{s['session_id']}")
    p.post(f"/c/{s['session_id']}", data={"student_id": "1", "name": "X", "code": current_code(s["secret"])})
    assert store.list_checkins(s["session_id"])[0]["status"] == "late"


def test_dynamo_store():
    moto = pytest.importorskip("moto")
    import boto3

    from store import DynamoStore

    os.environ.setdefault("AWS_ACCESS_KEY_ID", "x")
    os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "x")
    with moto.mock_aws():
        boto3.client("dynamodb", region_name="us-east-1").create_table(
            TableName="t", BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"},
                                  {"AttributeName": "sk", "AttributeType": "S"}])
        db = DynamoStore("t", "us-east-1")
        c = db.create_course("C", {"1": "A"})
        assert db.get_course(c["course_id"])["roster"] == {"1": "A"}
        s = db.create_session(c["course_id"], "S", 5)
        assert db.get_session(s["session_id"])["late_after_min"] == 5
        db.add_checkin(s["session_id"], {"student_id": "1", "name": "A", "ts": 1, "status": "on-time"}, "d1")
        with pytest.raises(DuplicateCheckin) as e:
            db.add_checkin(s["session_id"], {"student_id": "1", "name": "A", "ts": 2, "status": "on-time"}, "d2")
        assert e.value.reason == "student"
        with pytest.raises(DuplicateCheckin) as e:
            db.add_checkin(s["session_id"], {"student_id": "2", "name": "B", "ts": 3, "status": "on-time"}, "d1")
        assert e.value.reason == "device"
        assert [r["student_id"] for r in db.list_checkins(s["session_id"])] == ["1"]
        db.close_session(s["session_id"])
        assert db.get_session(s["session_id"])["closed"] is True
        assert len(db.list_sessions(c["course_id"])) == 1 and len(db.list_courses()) == 1
