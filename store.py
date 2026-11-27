"""Storage layer.

Two interchangeable backends:
  - MemoryStore: for local development and tests (STORE=memory)
  - DynamoStore: for AWS (STORE=dynamodb). Single table, keys pk/sk.

DynamoDB item layout (table name from TABLE_NAME, default "attendance"):
  pk="COURSE"            sk=<course_id>                 course (name, roster map, created_at)
  pk="COURSE#<cid>"      sk="SESSION#<sid>"             session (title, start_ts, late_after_min, secret, closed)
  pk="SESSION#<sid>"     sk="META"                      lookup: session -> course_id
  pk="SESSION#<sid>"     sk="CHECKIN#<student_id>"      one check-in per student per session
  pk="SESSION#<sid>"     sk="DEVICE#<device_id>"        one check-in per device per session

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


class DuplicateCheckin(Exception):
    """reason is 'student' (ID already checked in) or 'device' (phone already used)."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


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
        self.courses: dict[str, dict] = {}
        self.sessions: dict[str, dict] = {}
        self.checkins: dict[str, dict[str, dict]] = {}
        self.devices: dict[str, set] = {}

    def create_course(self, name, roster):
        c = _new_course(name, roster)
        self.courses[c["course_id"]] = c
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
        self.devices[s["session_id"]] = set()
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
        with self._lock:
            if record["student_id"] in self.checkins[session_id]:
                raise DuplicateCheckin("student")
            if device_id in self.devices[session_id]:
                raise DuplicateCheckin("device")
            self.checkins[session_id][record["student_id"]] = dict(record)
            self.devices[session_id].add(device_id)

    def list_checkins(self, session_id):
        return sorted((dict(r) for r in self.checkins.get(session_id, {}).values()), key=lambda r: r["ts"])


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
        self._client = self._ddb.meta.client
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

    # check-ins: both writes succeed together or not at all.
    # (The resource's client serializes plain Python values itself.)
    def add_checkin(self, session_id, record, device_id):
        def put(item):
            return {
                "Put": {
                    "TableName": self._table_name,
                    "Item": item,
                    "ConditionExpression": "attribute_not_exists(pk)",
                }
            }

        pk = f"SESSION#{session_id}"
        try:
            self._client.transact_write_items(
                TransactItems=[
                    put({"pk": pk, "sk": f"CHECKIN#{record['student_id']}", **record}),
                    put({"pk": pk, "sk": f"DEVICE#{device_id}", "student_id": record["student_id"]}),
                ]
            )
        except self._client.exceptions.TransactionCanceledException as e:
            reasons = e.response.get("CancellationReasons", [])
            if reasons and reasons[0].get("Code") == "ConditionalCheckFailed":
                raise DuplicateCheckin("student") from e
            if len(reasons) > 1 and reasons[1].get("Code") == "ConditionalCheckFailed":
                raise DuplicateCheckin("device") from e
            raise

    def list_checkins(self, session_id):
        rows = [_strip_keys(i) for i in self._query_all(f"SESSION#{session_id}", "CHECKIN#")]
        return sorted(rows, key=lambda r: r["ts"])


def make_store():
    kind = os.environ.get("STORE", "memory").lower()
    if kind == "dynamodb":
        return DynamoStore(os.environ.get("TABLE_NAME", "attendance"), os.environ.get("AWS_REGION", "us-east-1"))
    return MemoryStore()
