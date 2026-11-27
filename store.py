"""Storage layer.

Two interchangeable backends:
  - MemoryStore: for local development and tests (STORE=memory)
  - DynamoStore: for AWS (STORE=dynamodb). Single table, keys pk/sk.

DynamoDB item layout (table name from TABLE_NAME, default "attendance"):
  pk="COURSE"            sk=<course_id>                 course (name, roster map, created_at)
  pk="COURSE#<cid>"      sk="SESSION#<sid>"             session (title, start_ts, late_after_min, secret, closed)
  pk="COURSE#<cid>"      sk="BIND#<student_id>"         student -> device binding (device_id, bound_at)
  pk="COURSE#<cid>"      sk="BINDDEV#<device_id>"       device -> student binding (student_id, bound_at)
  pk="SESSION#<sid>"     sk="META"                      lookup: session -> course_id
  pk="SESSION#<sid>"     sk="CHECKIN#<student_id>"      one check-in per student per session

Device binding (per course): the first check-in of a student ID pairs it with
the device (a random token kept in the browser). After that the ID only works
from that device, and that device only works for that ID, until the lecturer
resets the pair. All three writes (check-in + both bindings) happen in one
DynamoDB transaction, so the rules hold even when requests for the same
student land on different EC2 instances at the same moment.

The web tier keeps no state of its own, so any instance behind the load
balancer can serve any request (needed for scaling and high availability).
"""
from __future__ import annotations

import os
import secrets
import threading
import time
from decimal import Decimal

ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I confusion


def new_id(n: int = 6) -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(n))


class CheckinRejected(Exception):
    """reason:
    'student'         - this student ID already checked in to this session
    'bound_elsewhere' - this student ID is bound to a different device in this course
    'device_taken'    - this device is bound to a different student in this course
    """

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


DuplicateCheckin = CheckinRejected  # backwards-compatible name


def _new_course(name: str, roster: dict) -> dict:
    return {"course_id": new_id(8), "name": name, "roster": roster, "created_at": int(time.time())}


def _new_session(course_id: str, title: str, late_after_min: int) -> dict:
    return {
        "session_id": new_id(6),
        "course_id": course_id,
        "title": title,
        "start_ts": int(time.time()),
        "late_after_min": int(late_after_min),
        "secret": secrets.token_hex(16),
        "closed": False,
    }


# --------------------------------------------------------------------------- memory
class MemoryStore:
    def __init__(self):
        self._lock = threading.Lock()
        self.courses = {}
        self.sessions = {}
        self.checkins = {}        # session_id -> {student_id: record}
        self.bind_student = {}    # course_id -> {student_id: {device_id, bound_at}}
        self.bind_device = {}     # course_id -> {device_id: student_id}

    def create_course(self, name, roster):
        c = _new_course(name, roster)
        self.courses[c["course_id"]] = c
        self.bind_student[c["course_id"]] = {}
        self.bind_device[c["course_id"]] = {}
        return dict(c)

    def get_course(self, course_id):
        c = self.courses.get(course_id)
        return dict(c) if c else None

    def list_courses(self):
        return sorted((dict(c) for c in self.courses.values()), key=lambda c: c["created_at"], reverse=True)

    def create_session(self, course_id, title, late_after_min):
        s = _new_session(course_id, title, late_after_min)
        self.sessions[s["session_id"]] = s
        self.checkins[s["session_id"]] = {}
        return dict(s)

    def get_session(self, session_id):
        s = self.sessions.get(session_id)
        return dict(s) if s else None

    def list_sessions(self, course_id):
        rows = [dict(s) for s in self.sessions.values() if s["course_id"] == course_id]
        return sorted(rows, key=lambda s: s["start_ts"], reverse=True)

    def close_session(self, session_id):
        if session_id in self.sessions:
            self.sessions[session_id]["closed"] = True

    def add_checkin(self, session_id, record, device_id):
        cid = self.sessions[session_id]["course_id"]
        sid_ = record["student_id"]
        with self._lock:
            bs, bd = self.bind_student.setdefault(cid, {}), self.bind_device.setdefault(cid, {})
            if sid_ in self.checkins[session_id]:
                raise CheckinRejected("student")
            if sid_ in bs and bs[sid_]["device_id"] != device_id:
                raise CheckinRejected("bound_elsewhere")
            if device_id in bd and bd[device_id] != sid_:
                raise CheckinRejected("device_taken")
            self.checkins[session_id][sid_] = dict(record)
            bs.setdefault(sid_, {"device_id": device_id, "bound_at": record["ts"]})
            bd.setdefault(device_id, sid_)

    def list_checkins(self, session_id):
        return sorted((dict(r) for r in self.checkins.get(session_id, {}).values()), key=lambda r: r["ts"])

    def list_bindings(self, course_id):
        return {k: dict(v) for k, v in self.bind_student.get(course_id, {}).items()}

    def reset_binding(self, course_id, student_id):
        with self._lock:
            b = self.bind_student.get(course_id, {}).pop(student_id, None)
            if b:
                self.bind_device.get(course_id, {}).pop(b["device_id"], None)


# --------------------------------------------------------------------------- dynamodb
def _plain(value):
    """Convert DynamoDB Decimals back to int/float."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def _strip_keys(item):
    return {k: v for k, v in _plain(item).items() if k not in ("pk", "sk")}


class DynamoStore:
    def __init__(self, table_name: str, region: str):
        import boto3

        self._ddb = boto3.resource("dynamodb", region_name=region)
        self._client = self._ddb.meta.client  # serializes plain Python values itself
        self._table = self._ddb.Table(table_name)
        self._table_name = table_name

    def _query_all(self, pk, prefix=None):
        from boto3.dynamodb.conditions import Key

        cond = Key("pk").eq(pk)
        if prefix:
            cond = cond & Key("sk").begins_with(prefix)
        items, kwargs = [], {"KeyConditionExpression": cond}
        while True:
            resp = self._table.query(**kwargs)
            items.extend(resp.get("Items", []))
            if "LastEvaluatedKey" not in resp:
                return items
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]

    # courses
    def create_course(self, name, roster):
        c = _new_course(name, roster)
        self._table.put_item(Item={"pk": "COURSE", "sk": c["course_id"], **c})
        return c

    def get_course(self, course_id):
        item = self._table.get_item(Key={"pk": "COURSE", "sk": course_id}).get("Item")
        return _strip_keys(item) if item else None

    def list_courses(self):
        rows = [_strip_keys(i) for i in self._query_all("COURSE")]
        return sorted(rows, key=lambda c: c["created_at"], reverse=True)

    # sessions
    def create_session(self, course_id, title, late_after_min):
        s = _new_session(course_id, title, late_after_min)
        sid = s["session_id"]
        with self._table.batch_writer() as batch:
            batch.put_item(Item={"pk": f"COURSE#{course_id}", "sk": f"SESSION#{sid}", **s})
            batch.put_item(Item={"pk": f"SESSION#{sid}", "sk": "META", "course_id": course_id})
        return s

    def get_session(self, session_id):
        meta = self._table.get_item(Key={"pk": f"SESSION#{session_id}", "sk": "META"}).get("Item")
        if not meta:
            return None
        item = self._table.get_item(
            Key={"pk": f"COURSE#{meta['course_id']}", "sk": f"SESSION#{session_id}"}, ConsistentRead=True
        ).get("Item")
        return _strip_keys(item) if item else None

    def list_sessions(self, course_id):
        rows = [_strip_keys(i) for i in self._query_all(f"COURSE#{course_id}", "SESSION#")]
        return sorted(rows, key=lambda s: s["start_ts"], reverse=True)

    def close_session(self, session_id):
        s = self.get_session(session_id)
        if s:
            self._table.update_item(
                Key={"pk": f"COURSE#{s['course_id']}", "sk": f"SESSION#{session_id}"},
                UpdateExpression="SET closed = :t",
                ExpressionAttributeValues={":t": True},
            )

    # check-in + device binding: one all-or-nothing transaction
    def add_checkin(self, session_id, record, device_id):
        cid = record.get("course_id") or self.get_session(session_id)["course_id"]
        student_id, now = record["student_id"], record["ts"]
        cpk = f"COURSE#{cid}"
        items = [
            {"Put": {  # 0: one check-in per student per session
                "TableName": self._table_name,
                "Item": {"pk": f"SESSION#{session_id}", "sk": f"CHECKIN#{student_id}", **record},
                "ConditionExpression": "attribute_not_exists(pk)",
            }},
            {"Update": {  # 1: student -> device (create, or must match)
                "TableName": self._table_name,
                "Key": {"pk": cpk, "sk": f"BIND#{student_id}"},
                "UpdateExpression": "SET device_id = :d, bound_at = if_not_exists(bound_at, :t)",
                "ConditionExpression": "attribute_not_exists(pk) OR device_id = :d",
                "ExpressionAttributeValues": {":d": device_id, ":t": now},
            }},
            {"Update": {  # 2: device -> student (create, or must match)
                "TableName": self._table_name,
                "Key": {"pk": cpk, "sk": f"BINDDEV#{device_id}"},
                "UpdateExpression": "SET student_id = :s, bound_at = if_not_exists(bound_at, :t)",
                "ConditionExpression": "attribute_not_exists(pk) OR student_id = :s",
                "ExpressionAttributeValues": {":s": student_id, ":t": now},
            }},
        ]
        try:
            self._client.transact_write_items(TransactItems=items)
        except self._client.exceptions.TransactionCanceledException as e:
            codes = [r.get("Code") for r in e.response.get("CancellationReasons", [])]
            for i, reason in enumerate(("student", "bound_elsewhere", "device_taken")):
                if i < len(codes) and codes[i] == "ConditionalCheckFailed":
                    raise CheckinRejected(reason) from e
            raise

    def list_checkins(self, session_id):
        rows = [_strip_keys(i) for i in self._query_all(f"SESSION#{session_id}", "CHECKIN#")]
        return sorted(rows, key=lambda r: r["ts"])

    def list_bindings(self, course_id):
        rows = self._query_all(f"COURSE#{course_id}", "BIND#")
        return {r["sk"].split("#", 1)[1]: _strip_keys(r) for r in rows}

    def reset_binding(self, course_id, student_id):
        cpk = f"COURSE#{course_id}"
        b = self._table.get_item(Key={"pk": cpk, "sk": f"BIND#{student_id}"}, ConsistentRead=True).get("Item")
        if not b:
            return
        self._client.transact_write_items(TransactItems=[
            {"Delete": {"TableName": self._table_name, "Key": {"pk": cpk, "sk": f"BIND#{student_id}"}}},
            {"Delete": {"TableName": self._table_name, "Key": {"pk": cpk, "sk": f"BINDDEV#{b['device_id']}"}}},
        ])


def make_store():
    kind = os.environ.get("STORE", "memory").lower()
    if kind == "dynamodb":
        return DynamoStore(os.environ.get("TABLE_NAME", "attendance"), os.environ.get("AWS_REGION", "us-east-1"))
    return MemoryStore()
