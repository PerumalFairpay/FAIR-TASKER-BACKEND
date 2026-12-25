"""
In-memory unit tests for biometric raw-punch logging & recompute flow.
Does NOT require MongoDB or third-party dependencies to be installed.

Run:
    python scripts/test_biometric_recompute.py
"""
import asyncio
import importlib.util
import sys
import types
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone


def _load_attendance_module():
    bson_mod = types.ModuleType("bson")

    class ObjectId:
        @staticmethod
        def is_valid(x):
            return False

        def __init__(self, x):
            self.x = x

    bson_mod.ObjectId = ObjectId
    sys.modules["bson"] = bson_mod

    pymongo_mod = types.ModuleType("pymongo")
    pymongo_mod.UpdateOne = lambda *a, **kw: None
    pymongo_mod.AsyncMongoClient = lambda *a, **kw: None
    sys.modules["pymongo"] = pymongo_mod

    for name in ("pandas", "openpyxl", "openpyxl.styles", "openpyxl.utils"):
        m = types.ModuleType(name)
        for attr in ("Font", "PatternFill", "Alignment", "Border", "Side", "get_column_letter"):
            setattr(m, attr, object)
        sys.modules[name] = m

    db_mod = types.ModuleType("app.database")
    for c in (
        "attendance_collection",
        "employees_collection",
        "shifts_collection",
        "departments_collection",
        "system_configurations_collection",
        "leave_requests_collection",
        "leave_types_collection",
        "pending_biometric_logs_collection",
        "biometric_logs_collection",
    ):
        setattr(db_mod, c, None)
    sys.modules["app.database"] = db_mod

    models_mod = types.ModuleType("app.models")

    @dataclass
    class BiometricLogItem:
        user_id: str
        timestamp: str
        status: object = None
        punch: object = None

    @dataclass
    class BreakRequest:
        date: str = None
        timestamp: str = None
        action: str = None
        break_type: str = "Break"
        notes: str = None

    for cls in (
        "AttendanceCreate",
        "AttendanceUpdate",
        "AttendanceAdminEdit",
        "OvertimeRequestCreate",
        "OvertimeReviewUpdate",
    ):
        setattr(models_mod, cls, object)
    models_mod.BiometricLogItem = BiometricLogItem
    models_mod.BreakRequest = BreakRequest
    sys.modules["app.models"] = models_mod

    def resolve_timezone(tz_name):
        return timezone(timedelta(hours=5, minutes=30))

    def parse_to_utc_datetime(val, tz_name="UTC"):
        s = str(val).strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=resolve_timezone(tz_name))
        return dt.astimezone(timezone.utc)

    def to_utc_iso(val, tz_name="UTC"):
        return parse_to_utc_datetime(val, tz_name).isoformat().replace("+00:00", "Z")

    utils_mod = types.ModuleType("app.utils")
    utils_mod.normalize = lambda x: x
    utils_mod.get_employee_basic_details = None
    utils_mod.get_company_now = None

    async def get_company_timezone_name():
        return "Asia/Kolkata"

    utils_mod.get_company_timezone_name = get_company_timezone_name
    utils_mod.parse_to_utc_datetime = parse_to_utc_datetime
    utils_mod.resolve_timezone = resolve_timezone
    utils_mod.to_utc_iso = to_utc_iso
    utils_mod.utc_now_iso = lambda: datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    sys.modules["app.utils"] = utils_mod

    spec = importlib.util.spec_from_file_location(
        "att_under_test",
        r"d:\@WORK SPACE\HRM\FAIR-TASKER-BACKEND\app\services\api\attendance.py",
    )
    att_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(att_mod)
    return att_mod, BiometricLogItem, BreakRequest


class FakeCursor:
    def __init__(self, docs):
        self._docs = docs

    async def to_list(self, length=None):
        return list(self._docs)


class FakeCollection:
    def __init__(self, docs=None):
        self.docs = list(docs or [])
        self._next_id = 1

    def _match(self, doc, q):
        for k, v in q.items():
            if isinstance(v, dict):
                if "$ne" in v and doc.get(k) == v["$ne"]:
                    return False
                if "$lte" in v and not (doc.get(k, "") <= v["$lte"]):
                    return False
                if "$gte" in v and not (doc.get(k, "") >= v["$gte"]):
                    return False
            elif doc.get(k) != v:
                return False
        return True

    async def create_index(self, *args, **kwargs):
        return "ok"

    async def find_one(self, q):
        for d in self.docs:
            if self._match(d, q):
                return dict(d)
        return None

    def find(self, q):
        return FakeCursor([dict(d) for d in self.docs if self._match(d, q)])

    async def insert_one(self, d):
        doc = dict(d)
        doc.setdefault("_id", f"id_{self._next_id}")
        self._next_id += 1
        self.docs.append(doc)
        return type("R", (), {"inserted_id": doc["_id"]})()

    async def update_one(self, q, upd, upsert=False):
        for d in self.docs:
            if self._match(d, q):
                if "$set" in upd:
                    d.update(upd["$set"])
                return
        if upsert:
            new_doc = dict(q)
            if "$setOnInsert" in upd:
                new_doc.update(upd["$setOnInsert"])
            if "$set" in upd:
                new_doc.update(upd["$set"])
            new_doc.setdefault("_id", f"id_{self._next_id}")
            self._next_id += 1
            self.docs.append(new_doc)


async def run_tests():
    att_mod, BiometricLogItem, BreakRequest = _load_attendance_module()

    emp_id = "emp_1"
    bio_col = FakeCollection()
    att_col = FakeCollection()
    att_mod.biometric_logs_collection = bio_col
    att_mod.attendance_collection = att_col
    att_mod.employees_collection = FakeCollection(
        [{"_id": emp_id, "biometric_id": "101", "shift_id": None, "department": None}]
    )
    att_mod.pending_biometric_logs_collection = FakeCollection()
    att_mod.shifts_collection = FakeCollection()
    att_mod.departments_collection = FakeCollection()
    att_mod.leave_requests_collection = FakeCollection()
    att_mod.leave_types_collection = FakeCollection()

    svc = att_mod.AttendanceService
    svc._biometric_indexes_ready = False

    # Case 1: Initial clock-in via biometric
    res, err = await svc.bulk_sync_biometric_logs([
        BiometricLogItem(user_id="101", timestamp="2026-12-25T09:00:00+05:30", punch=0),
    ])
    assert err is None, err
    rec = att_col.docs[0]
    assert rec["clock_in"] == "2026-12-25T03:30:00Z"
    assert rec["clock_out"] is None
    assert rec["breaks"] == []
    print("PASS 1: Initial IN sets clock_in and keeps clock_out=None")

    # Case 2: Exit 30 minutes later sets clock_out (gross 0.5h)
    res, err = await svc.bulk_sync_biometric_logs([
        BiometricLogItem(user_id="101", timestamp="2026-12-25T09:30:00+05:30", punch=1),
    ])
    rec = att_col.docs[0]
    assert rec["clock_out"] == "2026-12-25T04:00:00Z"
    assert rec["total_work_hours"] == 0.5
    print("PASS 2: OUT after 30m sets clock_out (total_work_hours=0.5)")

    # Case 3: Re-entry IN at 09:45 converts 09:30->09:45 into biometric break & clears clock_out
    res, err = await svc.bulk_sync_biometric_logs([
        BiometricLogItem(user_id="101", timestamp="2026-12-25T09:45:00+05:30", punch=0),
    ])
    rec = att_col.docs[0]
    assert rec["clock_out"] is None
    assert rec["total_work_hours"] == 0.0
    assert len(rec["breaks"]) == 1
    assert rec["breaks"][0]["source"] == "biometric"
    assert rec["breaks"][0]["duration_minutes"] == 15.0
    assert rec["total_break_hours"] == 0.25
    print("PASS 3: Re-entry IN converts gap to 15m biometric break & clears clock_out")

    # Case 4: Duplicate IN + 40s OUT->IN bounce debounced + manual break preserved + final OUT
    rec["breaks"].append({
        "id": "manual-1",
        "break_type": "Break",
        "start_time": "2026-12-25T05:30:00Z",
        "end_time": "2026-12-25T05:40:00Z",
        "duration_minutes": 10.0,
        "notes": "tea",
    })
    res, err = await svc.bulk_sync_biometric_logs([
        BiometricLogItem(user_id="101", timestamp="2026-12-25T09:45:00+05:30", punch=0),
        BiometricLogItem(user_id="101", timestamp="2026-12-25T13:00:00+05:30", punch=1),
        BiometricLogItem(user_id="101", timestamp="2026-12-25T13:00:40+05:30", punch=0),
        BiometricLogItem(user_id="101", timestamp="2026-12-25T18:00:00+05:30", punch=1),
    ])
    rec = att_col.docs[0]
    assert rec["clock_out"] == "2026-12-25T12:30:00Z"
    assert rec["total_work_hours"] == 9.0  # gross clock_out - clock_in
    assert len(rec["breaks"]) == 2
    assert rec["total_break_hours"] == round(25.0 / 60, 2)
    assert any(b["id"] == "manual-1" for b in rec["breaks"])
    print("PASS 4: Duplicate ignored, 40s bounce debounced, manual break preserved, gross hours=9.0")

    # Case 5: Out-of-order re-sync is idempotent
    res, err = await svc.bulk_sync_biometric_logs([
        BiometricLogItem(user_id="101", timestamp="2026-12-25T18:00:00+05:30", punch=1),
        BiometricLogItem(user_id="101", timestamp="2026-12-25T09:00:00+05:30", punch=0),
        BiometricLogItem(user_id="101", timestamp="2026-12-25T09:45:00+05:30", punch=0),
        BiometricLogItem(user_id="101", timestamp="2026-12-25T09:30:00+05:30", punch=1),
    ])
    rec2 = att_col.docs[0]
    assert len(rec2["breaks"]) == 2
    assert rec2["total_work_hours"] == 9.0
    assert rec2["total_break_hours"] == round(25.0 / 60, 2)
    assert len(bio_col.docs) == 6
    print("PASS 5: Out-of-order re-sync is idempotent")

    # Case 6: Double-tap IN (15s) and immediate OUT (30s) debounced
    res, err = await svc.bulk_sync_biometric_logs([
        BiometricLogItem(user_id="101", timestamp="2026-12-26T09:00:00+05:30", punch=0),
        BiometricLogItem(user_id="101", timestamp="2026-12-26T09:00:15+05:30", punch=0),
        BiometricLogItem(user_id="101", timestamp="2026-12-26T09:00:30+05:30", punch=1),
    ])
    rec3 = [d for d in att_col.docs if d["date"] == "2026-12-26"][0]
    assert rec3["clock_out"] is None
    assert rec3["breaks"] == []
    print("PASS 6: Double-tap IN (15s) and immediate OUT (30s) debounced")

    print("\nALL 6 TEST CASES PASSED")


if __name__ == "__main__":
    asyncio.run(run_tests())
