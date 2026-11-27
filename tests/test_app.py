import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app, parse_roster  # noqa: E402
from codes import current_code, verify_code  # noqa: E402
from store import CheckinRejected, MemoryStore  # noqa: E402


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

    # spot check returns only checked-in students
    spot = t.get(f"/api/sessions/{sid}/spotcheck?n=3").get_json()["students"]
    assert [x["student_id"] for x in spot] == ["6501"]

    t.post(f"/sessions/{sid}/close")
    assert phone3.post(f"/c/{sid}", data={"student_id": "6502", "code": code}).status_code == 410


def test_device_binding_across_sessions(ctx):
    app, store = ctx
    t = app.test_client()
    login(t)
    c = store.create_course("C", {"6501": "Ann", "6502": "Ben"})
    cid = c["course_id"]
    phone_a, phone_b = app.test_client(), app.test_client()

    def checkin(phone, s, student):
        phone.get(f"/c/{s['session_id']}")
        return phone.post(f"/c/{s['session_id']}", data={"student_id": student, "code": current_code(s["secret"])})

    s1 = store.create_session(cid, "W1", 10)
    assert checkin(phone_a, s1, "6501").status_code == 200      # 6501 <-> phone A
    s2 = store.create_session(cid, "W2", 10)
    r = checkin(phone_b, s2, "6501")                             # friend's phone, Ann's ID
    assert r.status_code == 409 and b"Registered to another device" in r.data
    r = checkin(phone_a, s2, "6502")                             # Ann's phone, Ben's ID
    assert r.status_code == 409 and b"Device registered to another student" in r.data
    assert checkin(phone_a, s2, "6501").status_code == 200      # Ann, own phone: fine
    assert checkin(phone_b, s2, "6502").status_code == 200      # Ben binds phone B

    page = t.get(f"/courses/{cid}").get_data(as_text=True)
    assert "bound" in page and "reset" in page
    t.post(f"/courses/{cid}/students/6501/reset-device")       # Ann got a new phone
    assert "6501" not in store.list_bindings(cid)
    s3 = store.create_session(cid, "W3", 10)
    phone_c = app.test_client()
    assert checkin(phone_c, s3, "6501").status_code == 200      # re-binds to phone C
    assert checkin(phone_a, s3, "6502").status_code == 409      # old phone A is free, but Ben is bound to B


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
        rec = lambda sid_, ts: {"student_id": sid_, "name": "x", "ts": ts, "status": "on-time"}
        db.add_checkin(s["session_id"], rec("1", 1), "d1")
        with pytest.raises(CheckinRejected) as e:
            db.add_checkin(s["session_id"], rec("1", 2), "d1")
        assert e.value.reason == "student"
        with pytest.raises(CheckinRejected) as e:
            db.add_checkin(s["session_id"], rec("2", 3), "d1")
        assert e.value.reason == "device_taken"
        s2 = db.create_session(c["course_id"], "S2", 5)
        with pytest.raises(CheckinRejected) as e:
            db.add_checkin(s2["session_id"], rec("1", 4), "d2")
        assert e.value.reason == "bound_elsewhere"
        db.add_checkin(s2["session_id"], rec("1", 5), "d1")       # same pair again: ok
        assert db.list_bindings(c["course_id"])["1"]["bound_at"] == 1  # bound_at kept
        db.reset_binding(c["course_id"], "1")
        assert db.list_bindings(c["course_id"]) == {}
        db.add_checkin(s["session_id"], rec("2", 6), "d1")        # d1 is free again
        assert [r["student_id"] for r in db.list_checkins(s["session_id"])] == ["1", "2"]
        db.close_session(s["session_id"])
        assert db.get_session(s["session_id"])["closed"] is True
        assert len(db.list_sessions(c["course_id"])) == 2 and len(db.list_courses()) == 1
