from typing import Dict, Any, List, Optional, Tuple
from datetime import datetime, timedelta, time as _time
from zoneinfo import ZoneInfo
from bson import ObjectId
from pymongo import UpdateOne
import pandas as pd
import io
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter
import traceback
import uuid
from app.database import (
    attendance_collection,
    employees_collection,
    shifts_collection,
    departments_collection,
    system_configurations_collection,
    leave_requests_collection,
    leave_types_collection,
    pending_biometric_logs_collection,
    biometric_logs_collection,
)
from app.models import (
    AttendanceCreate,
    AttendanceUpdate,
    AttendanceAdminEdit,
    BiometricLogItem,
    BreakRequest,
    OvertimeRequestCreate,
    OvertimeReviewUpdate,
)
from app.utils import (
    normalize,
    get_employee_basic_details,
    get_company_now,
    get_company_timezone_name,
    parse_to_utc_datetime,
    resolve_timezone,
    to_utc_iso,
    utc_now_iso,
)


class AttendanceService:

    @staticmethod
    async def clock_in(attendance: AttendanceCreate, employee_id: str) -> Tuple[Optional[dict], Optional[dict], Optional[str]]:
        try:
            target_emp_id = employee_id
            emp = await employees_collection.find_one({
                "is_deleted": {"$ne": True},
                "$or": [
                    {"employee_no_id": employee_id},
                    {"_id": ObjectId(employee_id) if ObjectId.is_valid(employee_id) else "000000000000000000000000"}
                ]
            })
            if emp:
                target_emp_id = str(emp["_id"])

            timezone_name = await get_company_timezone_name()
            tz = resolve_timezone(timezone_name)

            clock_in_utc = to_utc_iso(attendance.clock_in, timezone_name)
            clock_in_dt = parse_to_utc_datetime(clock_in_utc, timezone_name)
            clock_in_local = clock_in_dt.astimezone(tz)
            clock_in_time = clock_in_local.time()
            attendance_date = clock_in_local.strftime("%Y-%m-%d")

            existing = await attendance_collection.find_one({
                "employee_id": target_emp_id,
                "date": attendance_date,
                "is_deleted": {"$ne": True}
            })

            attendance_data = attendance.dict()
            attendance_data["employee_id"] = target_emp_id
            attendance_data["date"] = attendance_date
            attendance_data["clock_in"] = clock_in_utc
            attendance_data["is_deleted"] = False
            attendance_data["deleted_at"] = None
            attendance_data["updated_at"] = datetime.utcnow()

            # Shift calculation
            shift = None
            shift_id = emp.get("shift_id") if emp else None
            if shift_id and ObjectId.is_valid(shift_id):
                shift = await shifts_collection.find_one({"_id": ObjectId(shift_id), "is_deleted": {"$ne": True}})

            if not shift and emp and (emp.get("department_id") or emp.get("department")):
                if emp.get("department_id") and ObjectId.is_valid(emp.get("department_id")):
                    dept = await departments_collection.find_one({"_id": ObjectId(emp.get("department_id")), "is_deleted": {"$ne": True}})
                else:
                    dept = await departments_collection.find_one({"name": emp.get("department"), "is_deleted": {"$ne": True}})
                if dept and dept.get("default_shift_id") and ObjectId.is_valid(dept["default_shift_id"]):
                    shift = await shifts_collection.find_one({"_id": ObjectId(dept["default_shift_id"]), "is_deleted": {"$ne": True}})

            work_start_time = "09:00"
            work_end_time = "18:00"
            late_grace_period = 15

            if shift:
                work_start_time = shift.get("start_time", "09:00")
                work_end_time = shift.get("end_time", "18:00")
                late_grace_period = shift.get("late_threshold_minutes", 15)
            else:
                w_conf = await system_configurations_collection.find_one({"key": "work_start_time"})
                l_conf = await system_configurations_collection.find_one({"key": "late_grace_period_minutes"})
                if w_conf:
                    work_start_time = w_conf.get("value", "09:00")
                if l_conf:
                    late_grace_period = l_conf.get("value", 15)


            def _parse_time(t_str, fallback="09:00"):
                for fmt in ("%H:%M", "%H:%M:%S"):
                    try:
                        return datetime.strptime(t_str, fmt).time()
                    except ValueError:
                        pass
                return datetime.strptime(fallback, "%H:%M").time()

            work_start = _parse_time(work_start_time, "09:00")
            work_end = _parse_time(work_end_time, "18:00")

            start_minutes = work_start.hour * 60 + work_start.minute
            end_minutes = work_end.hour * 60 + work_end.minute
            if end_minutes <= start_minutes:
                end_minutes += 1440
            mid_minutes = (start_minutes + (end_minutes - start_minutes) // 2) % 1440
            mid_shift_hour, mid_shift_min = divmod(mid_minutes, 60)
            mid_shift_time = _time(mid_shift_hour, mid_shift_min)

            approved_leave = await leave_requests_collection.find_one({
                "employee_id": target_emp_id,
                "status": "Approved",
                "start_date": {"$lte": attendance.date},
                "end_date": {"$gte": attendance.date},
                "is_deleted": {"$ne": True}
            })

            leave_duration_type = approved_leave.get("leave_duration_type") if approved_leave else None
            half_day_session = approved_leave.get("half_day_session") if approved_leave else None

            leave_type_code = None
            if approved_leave and approved_leave.get("leave_type_id") and ObjectId.is_valid(approved_leave["leave_type_id"]):
                lt = await leave_types_collection.find_one({"_id": ObjectId(approved_leave["leave_type_id"])})
                if lt:
                    leave_type_code = lt.get("code")

            effective_start = work_start
            if leave_duration_type == "Half Day" and half_day_session == "First Half":
                effective_start = mid_shift_time

            is_late = False
            clock_in_minutes = clock_in_time.hour * 60 + clock_in_time.minute
            eff_start_minutes = effective_start.hour * 60 + effective_start.minute

            if clock_in_minutes > eff_start_minutes:
                minutes_late = clock_in_minutes - eff_start_minutes
                if minutes_late > late_grace_period:
                    is_late = True

            is_permission = False
            is_half_day = False

            if leave_duration_type == "Permission":
                is_permission = True
                status = "Present"
                attendance_status = "Permission"
            elif leave_duration_type == "Half Day":
                is_half_day = True
                status = "Present"
                attendance_status = "Half Day"
            elif is_late:
                status = "Present"
                attendance_status = "Late"
            else:
                status = "Present"
                attendance_status = "Ontime"

            attendance_data["status"] = status
            attendance_data["attendance_status"] = attendance_status
            attendance_data["is_late"] = is_late
            attendance_data["is_permission"] = is_permission
            attendance_data["is_half_day"] = is_half_day
            attendance_data["leave_type_code"] = leave_type_code

            if existing:
                if existing.get("status") in ["Present", "Late", "Overtime"]:
                    return None, None, "Already clocked in for this date"

                is_full_day_leave = (
                    existing.get("status") == "Leave"
                    and leave_duration_type not in ["Half Day", "Permission"]
                )

                if is_full_day_leave:
                    await attendance_collection.update_one(
                        {"_id": existing["_id"]},
                        {
                            "$set": {
                                "clock_in": attendance_data["clock_in"],
                                "device_type": attendance_data["device_type"],
                                "location": attendance_data.get("location"),
                                "is_late": is_late,
                                "notes": "Employee clocked in while on Full Day Leave – leave balance remains deducted",
                                "updated_at": datetime.utcnow(),
                            }
                        }
                    )
                else:
                    await attendance_collection.update_one(
                        {"_id": existing["_id"]},
                        {
                            "$set": {
                                "clock_in": attendance_data["clock_in"],
                                "device_type": attendance_data["device_type"],
                                "location": attendance_data.get("location"),
                                "status": status,
                                "attendance_status": attendance_status,
                                "is_late": is_late,
                                "is_permission": is_permission,
                                "is_half_day": is_half_day,
                                "leave_type_code": leave_type_code,
                                "shift_id": str(shift["_id"]) if shift else None,
                                "notes": f"Overrode {existing.get('status')} - Employee clocked in ({attendance_status})",
                                "updated_at": datetime.utcnow(),
                            }
                        }
                    )
                attendance_data["id"] = str(existing["_id"])
                res = {**existing, **attendance_data}
                if emp:
                    res["employee_details"] = get_employee_basic_details(emp)
                return normalize(res), None, None

            if shift:
                attendance_data["shift_id"] = str(shift["_id"])
            attendance_data["created_at"] = datetime.utcnow()
            result = await attendance_collection.insert_one(attendance_data)
            attendance_data["id"] = str(result.inserted_id)
            if emp:
                attendance_data["employee_details"] = get_employee_basic_details(emp)

            return normalize(attendance_data), None, None
        except Exception as e:
            traceback.print_exc()
            return None, None, str(e)

    @staticmethod
    async def _resolve_employee_and_attendance(employee_id: str, date: str) -> Tuple[Optional[dict], str, Optional[dict]]:
        """Resolve employee document, canonical employee_id, and active attendance record for a date."""
        target_emp_id = employee_id
        emp = await employees_collection.find_one({
            "is_deleted": {"$ne": True},
            "$or": [
                {"employee_no_id": employee_id},
                {"_id": ObjectId(employee_id) if ObjectId.is_valid(employee_id) else "000000000000000000000000"}
            ]
        })
        if emp:
            target_emp_id = str(emp["_id"])

        existing = await attendance_collection.find_one({
            "employee_id": target_emp_id,
            "date": date,
            "is_deleted": {"$ne": True}
        })
        if not existing:
            existing = await attendance_collection.find_one({
                "employee_id": employee_id,
                "date": date,
                "is_deleted": {"$ne": True}
            })
        return emp, target_emp_id, existing

    @staticmethod
    def _close_active_break(
        breaks: List[dict], end_time_str: str, notes: Optional[str] = None
    ) -> Tuple[List[dict], float, bool, Optional[str]]:
        """Close the active break entry and recompute total_break_hours without altering work hours."""
        updated_breaks = [dict(b) for b in (breaks or [])]
        active_idx = next((i for i, b in enumerate(updated_breaks) if not b.get("end_time")), None)
        if active_idx is None:
            total_hours = round(sum(float(b.get("duration_minutes", 0.0)) for b in updated_breaks) / 60, 2)
            return updated_breaks, total_hours, False, None

        active_break = updated_breaks[active_idx]
        start_dt = parse_to_utc_datetime(active_break["start_time"])
        normalized_end = to_utc_iso(end_time_str)
        end_dt = parse_to_utc_datetime(normalized_end)
        if end_dt < start_dt:
            return updated_breaks, 0.0, False, "Break end time cannot be earlier than start time"

        duration_minutes = round((end_dt - start_dt).total_seconds() / 60, 2)
        active_break["end_time"] = normalized_end
        active_break["duration_minutes"] = duration_minutes
        if notes is not None:
            active_break["notes"] = notes

        total_hours = round(sum(float(b.get("duration_minutes", 0.0)) for b in updated_breaks) / 60, 2)
        return updated_breaks, total_hours, True, None

    @staticmethod
    async def clock_out(attendance: AttendanceUpdate, employee_id: str, date: str) -> Tuple[Optional[dict], Optional[dict], Optional[str]]:
        try:
            emp, target_emp_id, existing = await AttendanceService._resolve_employee_and_attendance(employee_id, date)

            if not existing:
                try:
                    prev_date = (datetime.strptime(date, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
                    _, _, prev_existing = await AttendanceService._resolve_employee_and_attendance(employee_id, prev_date)
                    if prev_existing and prev_existing.get("clock_in") and not prev_existing.get("clock_out"):
                        existing = prev_existing
                except Exception:
                    pass

            if not existing:
                return None, None, "No clock-in record found for this date"

            tz_name = await get_company_timezone_name()
            update_data = {k: v for k, v in attendance.dict().items() if v is not None}
            if attendance.clock_out:
                update_data["clock_out"] = to_utc_iso(attendance.clock_out, tz_name)
            if attendance.location:
                update_data["location"] = attendance.location

            # Auto-close any open break at clock-out time (without subtracting from total_work_hours)
            if existing.get("is_on_break") or any(not b.get("end_time") for b in existing.get("breaks", [])):
                closed_breaks, total_break_hours, _, break_err = AttendanceService._close_active_break(
                    existing.get("breaks", []), update_data.get("clock_out", attendance.clock_out)
                )
                if not break_err:
                    update_data["breaks"] = closed_breaks
                    update_data["total_break_hours"] = total_break_hours
                    update_data["is_on_break"] = False

            start_str = existing.get("clock_in")
            end_str = update_data.get("clock_out")

            if start_str and end_str:
                try:
                    start_dt = parse_to_utc_datetime(start_str, tz_name)
                    end_dt = parse_to_utc_datetime(end_str, tz_name)
                    duration = (end_dt - start_dt).total_seconds() / 3600
                    total_work_hours = round(duration, 2)
                    update_data["total_work_hours"] = total_work_hours

                    shift = None
                    if emp and emp.get("shift_id") and ObjectId.is_valid(emp["shift_id"]):
                        shift = await shifts_collection.find_one({"_id": ObjectId(emp["shift_id"])})

                    if not shift and emp and (emp.get("department_id") or emp.get("department")):
                        if emp.get("department_id") and ObjectId.is_valid(emp.get("department_id")):
                            dept = await departments_collection.find_one({"_id": ObjectId(emp.get("department_id"))})
                        else:
                            dept = await departments_collection.find_one({"name": emp.get("department")})
                        if dept and dept.get("default_shift_id") and ObjectId.is_valid(dept["default_shift_id"]):
                            shift = await shifts_collection.find_one({"_id": ObjectId(dept["default_shift_id"])})

                    shift_duration = 9.00
                    if shift:
                        if shift.get("shift_duration") is not None:
                            shift_duration = float(shift["shift_duration"])
                        else:
                            try:
                                s_start = datetime.strptime(shift.get("start_time", "09:00"), "%H:%M")
                                s_end = datetime.strptime(shift.get("end_time", "18:00"), "%H:%M")
                                if s_end < s_start:
                                    s_end += timedelta(days=1)
                                shift_duration = (s_end - s_start).total_seconds() / 3600
                            except Exception:
                                shift_duration = 9.00

                    overtime = round(max(0.0, total_work_hours - shift_duration), 2)
                    update_data["overtime_hours"] = overtime
                    if overtime > 0:
                        if existing.get("ot_status") not in ("Approved", "Rejected"):
                            update_data["ot_status"] = "Pending"
                            update_data["approved_overtime_hours"] = 0.0
                    else:
                        update_data["ot_status"] = None
                        update_data["requested_overtime_hours"] = None
                        update_data["approved_overtime_hours"] = 0.0
                except Exception as e:
                    traceback.print_exc()

            update_data["updated_at"] = datetime.utcnow()
            await attendance_collection.update_one({"_id": existing["_id"]}, {"$set": update_data})

            updated_record = await attendance_collection.find_one({"_id": existing["_id"]})
            res = normalize(updated_record)
            if emp:
                res["employee_details"] = get_employee_basic_details(emp)

            return res, None, None
        except Exception as e:
            traceback.print_exc()
            return None, None, str(e)

    @staticmethod
    async def toggle_break(payload: BreakRequest, employee_id: str) -> Tuple[Optional[dict], Optional[str], Optional[str]]:
        try:
            tz_name = await get_company_timezone_name()
            ts = to_utc_iso(payload.timestamp, tz_name) if payload.timestamp else utc_now_iso()
            target_date = payload.date or parse_to_utc_datetime(ts).astimezone(resolve_timezone(tz_name)).strftime("%Y-%m-%d")

            emp, _, existing = await AttendanceService._resolve_employee_and_attendance(employee_id, target_date)
            if not existing or not existing.get("clock_in"):
                return None, None, "No active clock-in record found for this date"
            if existing.get("clock_out"):
                return None, None, "Cannot manage breaks after clocking out"

            breaks = list(existing.get("breaks") or [])
            has_active_break = bool(existing.get("is_on_break") or any(not b.get("end_time") for b in breaks))

            action = payload.action or ("end" if has_active_break else "start")

            if action == "start":
                if has_active_break:
                    return None, None, "You already have an active break"

                breaks.append({
                    "id": str(uuid.uuid4()),
                    "break_type": payload.break_type or "Break",
                    "start_time": ts,
                    "end_time": None,
                    "duration_minutes": 0.0,
                    "notes": payload.notes,
                })
                update_fields = {
                    "breaks": breaks,
                    "is_on_break": True,
                    "updated_at": datetime.utcnow(),
                }
                action_taken = "started"
            else:
                closed_breaks, total_break_hours, had_active, break_err = AttendanceService._close_active_break(
                    breaks, ts, notes=payload.notes
                )
                if break_err:
                    return None, None, break_err
                if not had_active:
                    return None, None, "No active break found to end"

                update_fields = {
                    "breaks": closed_breaks,
                    "total_break_hours": total_break_hours,
                    "is_on_break": False,
                    "updated_at": datetime.utcnow(),
                }
                action_taken = "ended"

            await attendance_collection.update_one({"_id": existing["_id"]}, {"$set": update_fields})
            updated_record = await attendance_collection.find_one({"_id": existing["_id"]})
            res = normalize(updated_record)
            if emp:
                res["employee_details"] = get_employee_basic_details(emp)
            return res, action_taken, None
        except Exception as e:
            traceback.print_exc()
            return None, None, str(e)

    @staticmethod
    def _resolve_month_range(month: Optional[str], reference_dt: datetime) -> Tuple[str, str, str]:
        """Return (YYYY-MM, start_date, end_date) for the given month or reference date."""
        dt = None
        if month:
            try:
                dt = datetime.strptime(month.strip(), "%Y-%m")
            except ValueError:
                dt = None
        if dt is None:
            dt = reference_dt.replace(tzinfo=None)

        start_dt = dt.replace(day=1)
        if dt.month == 12:
            last_day = dt.replace(year=dt.year + 1, month=1, day=1) - timedelta(days=1)
        else:
            last_day = dt.replace(month=dt.month + 1, day=1) - timedelta(days=1)
        return start_dt.strftime("%Y-%m"), start_dt.strftime("%Y-%m-%d"), last_day.strftime("%Y-%m-%d")

    @staticmethod
    def _resolve_date_range(
        month: Optional[str],
        start_date: Optional[str],
        end_date: Optional[str],
        reference_dt: datetime,
    ) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
        """Return (resolved_month, start_date, end_date, error) for a date range or month."""
        has_start = bool(start_date and str(start_date).strip())
        has_end = bool(end_date and str(end_date).strip())
        if not has_start and not has_end:
            resolved_month, m_start, m_end = AttendanceService._resolve_month_range(month, reference_dt)
            return resolved_month, m_start, m_end, None

        def _parse_date(val: str, label: str) -> Tuple[Optional[datetime], Optional[str]]:
            try:
                return datetime.strptime(val.strip(), "%Y-%m-%d"), None
            except ValueError:
                return None, f"Invalid {label} format. Use YYYY-MM-DD."

        today_dt = reference_dt.replace(tzinfo=None)
        start_dt = None
        end_dt = None

        if has_start:
            start_dt, err = _parse_date(str(start_date), "start_date")
            if err:
                return None, None, None, err
        if has_end:
            end_dt, err = _parse_date(str(end_date), "end_date")
            if err:
                return None, None, None, err

        if start_dt is not None and end_dt is None:
            end_dt = today_dt
        elif end_dt is not None and start_dt is None:
            start_dt = end_dt.replace(day=1)

        if start_dt > end_dt:
            return None, None, None, "start_date cannot be after end_date."

        return (
            start_dt.strftime("%Y-%m"),
            start_dt.strftime("%Y-%m-%d"),
            end_dt.strftime("%Y-%m-%d"),
            None,
        )

    @staticmethod
    def _build_status_filter(status: Optional[str]) -> Optional[Dict[str, Any]]:
        """Build a MongoDB filter matching both primary status and detailed attendance_status."""
        if not status:
            return None
        s = status.strip().lower()
        if not s or s == "all":
            return None
        if s == "present":
            return {"status": {"$in": ["Present", "Late", "Overtime"]}}
        if s in ("ontime", "on time", "on_time"):
            return {
                "status": "Present",
                "is_late": {"$ne": True},
                "is_permission": {"$ne": True},
                "is_half_day": {"$ne": True},
                "attendance_status": {"$nin": ["Late", "Permission", "Half Day"]},
            }
        if s == "late":
            return {
                "$or": [
                    {"status": "Late"},
                    {"attendance_status": "Late"},
                    {
                        "is_late": True,
                        "status": "Present",
                        "attendance_status": {"$nin": ["Permission", "Half Day"]},
                    },
                ]
            }
        if s == "permission":
            return {"$or": [{"attendance_status": "Permission"}, {"is_permission": True}]}
        if s in ("half day", "half-day", "half_day"):
            return {"$or": [{"attendance_status": "Half Day"}, {"is_half_day": True}]}
        if s == "absent":
            return {"status": "Absent"}
        if s in ("leave", "on leave"):
            return {"status": "Leave"}
        if s == "holiday":
            return {"status": "Holiday"}
        return {"status": status.strip()}

    @staticmethod
    async def _resolve_scope_employees(
        employee_id: Optional[Any] = None,
        department: Optional[str] = None,
    ) -> Tuple[List[dict], Optional[List[str]], Dict[str, dict], int]:
        """Resolve employees in scope, their candidate IDs, lookup map, and active headcount."""
        all_employees = await employees_collection.find({"is_deleted": {"$ne": True}}).to_list(length=None)
        emp_map: Dict[str, dict] = {}
        for e in all_employees:
            e_norm = normalize(e)
            emp_map[str(e["_id"])] = e_norm
            if e_norm.get("employee_no_id"):
                emp_map[str(e_norm["employee_no_id"])] = e_norm

        if employee_id is not None:
            raw_ids = (
                [str(v).strip() for v in employee_id if v]
                if isinstance(employee_id, (list, set, tuple))
                else [str(employee_id).strip()]
            )
            raw_ids = [v for v in raw_ids if v]
            matched_map: Dict[str, dict] = {}
            for cand in raw_ids:
                emp = emp_map.get(cand)
                if emp:
                    matched_map[str(emp["id"])] = emp

            scoped = list(matched_map.values())
            if department:
                scoped = [e for e in scoped if e.get("department") == department]

            candidate_ids = set(raw_ids) if not department else set()
            for emp in scoped:
                candidate_ids.add(str(emp["id"]))
                if emp.get("employee_no_id"):
                    candidate_ids.add(str(emp["employee_no_id"]))

            active_count = len([e for e in scoped if e.get("status", "Active") != "Inactive"])
            return scoped, list(candidate_ids), emp_map, active_count

        if department:
            scoped = [e for e in emp_map.values() if e.get("department") == department]
            # Deduplicate by canonical id
            unique_scoped = list({str(e["id"]): e for e in scoped}.values())
            candidate_ids = []
            for emp in unique_scoped:
                candidate_ids.append(str(emp["id"]))
                if emp.get("employee_no_id"):
                    candidate_ids.append(str(emp["employee_no_id"]))
            active_count = len([e for e in unique_scoped if e.get("status", "Active") != "Inactive"])
            return unique_scoped, candidate_ids, emp_map, active_count

        unique_all = list({str(e["id"]): e for e in emp_map.values()}.values())
        candidate_ids = list(emp_map.keys())
        active_count = len([e for e in unique_all if e.get("status", "Active") != "Inactive"])
        return unique_all, candidate_ids, emp_map, active_count

    @staticmethod
    def _summarize_attendance_records(
        records: List[dict],
        total_employees: int,
        is_today: bool = False,
    ) -> Dict[str, Any]:
        """Compute normalized attendance, work-hour, break, overtime, and device metrics."""
        on_time = 0
        late = 0
        permission = 0
        half_day = 0
        absent = 0
        leave = 0
        lop_days = 0
        holiday = 0

        active_clocked_in = 0
        clocked_out = 0
        on_break_now = 0
        unique_employees = set()

        total_work_hours = 0.0
        work_hour_records = 0
        total_break_hours = 0.0
        break_hour_records = 0

        ot_total_hours = 0.0
        ot_approved_hours = 0.0
        ot_pending_hours = 0.0
        ot_rejected_hours = 0.0
        ot_not_requested_hours = 0.0
        ot_approved_count = 0
        ot_pending_count = 0
        ot_rejected_count = 0
        ot_not_requested_count = 0

        device_breakdown: Dict[str, int] = {
            "Web": 0,
            "Biometric": 0,
            "Mobile": 0,
            "Auto Sync": 0,
        }

        for r in records:
            emp_key = str(r.get("employee_id") or "")
            if emp_key:
                unique_employees.add(emp_key)

            primary = str(r.get("status") or "").strip()
            sub = str(r.get("attendance_status") or "").strip()
            sub_lower = sub.lower()
            leave_code = str(r.get("leave_type_code") or "").strip().upper()

            if primary in ("Present", "Late", "Overtime"):
                if sub_lower == "permission" or r.get("is_permission"):
                    permission += 1
                elif sub_lower == "half day" or r.get("is_half_day"):
                    half_day += 1
                elif primary == "Late" or sub_lower == "late" or r.get("is_late"):
                    late += 1
                else:
                    on_time += 1
            elif primary == "Absent":
                absent += 1
            elif primary == "Leave":
                leave += 1
                if leave_code == "LOP" or sub_lower == "lop":
                    lop_days += 1
            elif primary == "Holiday":
                holiday += 1

            has_clock_in = bool(r.get("clock_in"))
            has_clock_out = bool(r.get("clock_out"))
            if has_clock_in and not has_clock_out:
                active_clocked_in += 1
            elif has_clock_in and has_clock_out:
                clocked_out += 1

            if r.get("is_on_break"):
                on_break_now += 1

            wh = float(r.get("total_work_hours") or 0.0)
            if wh > 0:
                total_work_hours += wh
                work_hour_records += 1

            bh = float(r.get("total_break_hours") or 0.0)
            if bh <= 0 and isinstance(r.get("breaks"), list) and r["breaks"]:
                bh = sum(float(b.get("duration_minutes") or 0.0) for b in r["breaks"]) / 60.0
            if bh > 0:
                total_break_hours += bh
                break_hour_records += 1

            ot_hrs = float(r.get("overtime_hours") or 0.0)
            ot_status = r.get("ot_status")
            ot_total_hours += ot_hrs
            if ot_status == "Approved":
                ot_approved_count += 1
                app_hrs = r.get("approved_overtime_hours")
                ot_approved_hours += float(app_hrs) if app_hrs is not None and float(app_hrs) > 0 else ot_hrs
            elif ot_status == "Pending":
                ot_pending_count += 1
                req_hrs = r.get("requested_overtime_hours")
                ot_pending_hours += float(req_hrs) if req_hrs is not None else ot_hrs
            elif ot_status == "Rejected":
                ot_rejected_count += 1
                req_hrs = r.get("requested_overtime_hours")
                ot_rejected_hours += float(req_hrs) if req_hrs is not None else ot_hrs
            elif ot_hrs > 0:
                ot_not_requested_count += 1
                ot_not_requested_hours += ot_hrs

            raw_device = str(r.get("device_type") or "Web").strip() or "Web"
            device_key = next(
                (k for k in device_breakdown if k.lower() == raw_device.lower()),
                raw_device,
            )
            device_breakdown[device_key] = device_breakdown.get(device_key, 0) + 1

        total_present = on_time + late + permission + half_day
        total_records = len(records)

        if is_today:
            scheduled_today = max(0, total_employees - holiday)
            attendance_rate = round((total_present / scheduled_today) * 100, 1) if scheduled_today > 0 else 0.0
        else:
            working_den = total_present + absent + leave
            attendance_rate = round((total_present / working_den) * 100, 1) if working_den > 0 else 0.0

        punctuality_rate = (
            round(((total_present - late) / total_present) * 100, 1)
            if total_present > 0
            else 0.0
        )

        summary: Dict[str, Any] = {
            "total_employees": total_employees,
            "total_records": total_records,
            "total_present": total_present,
            "on_time": on_time,
            "late": late,
            "permission": permission,
            "half_day": half_day,
            "absent": absent,
            "leave": leave,
            "lop_days": lop_days,
            "holiday": holiday,
            "attendance_rate": attendance_rate,
            "punctuality_rate": punctuality_rate,
            "total_work_hours": round(total_work_hours, 2),
            "avg_work_hours": round(total_work_hours / work_hour_records, 2) if work_hour_records > 0 else 0.0,
            "total_break_hours": round(total_break_hours, 2),
        }

        if is_today:
            summary.update({
                "not_marked": max(0, total_employees - len(unique_employees)),
                "active_clocked_in": active_clocked_in,
                "clocked_out": clocked_out,
                "on_break_now": on_break_now,
            })
        else:
            summary.update({
                "avg_break_hours": round(total_break_hours / break_hour_records, 2) if break_hour_records > 0 else 0.0,
                "overtime": {
                    "total_hours": round(ot_total_hours, 2),
                    "approved_hours": round(ot_approved_hours, 2),
                    "pending_hours": round(ot_pending_hours, 2),
                    "rejected_hours": round(ot_rejected_hours, 2),
                    "not_requested_hours": round(ot_not_requested_hours, 2),
                    "approved_count": ot_approved_count,
                    "pending_count": ot_pending_count,
                    "rejected_count": ot_rejected_count,
                    "not_requested_count": ot_not_requested_count,
                },
            })

        summary["device_breakdown"] = device_breakdown
        return summary

    @staticmethod
    async def get_metrics(
        month: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        employee_id: Optional[Any] = None,
        status: Optional[str] = None,
        department: Optional[str] = None,
        include_year: bool = True,
        scope: str = "admin",
        managed_department_ids: Optional[List[str]] = None,
    ) -> Tuple[Optional[dict], Optional[str]]:
        """Compute today, selected month/date-range, and optional year-to-date attendance metrics."""
        try:
            tz_name = await get_company_timezone_name()
            company_now = await get_company_now()
            today_str = company_now.strftime("%Y-%m-%d")

            resolved_month, month_start, month_end, date_err = AttendanceService._resolve_date_range(
                month, start_date, end_date, company_now
            )
            if date_err:
                return None, date_err
            year_str = resolved_month[:4]
            year_start = f"{year_str}-01-01"
            year_end = f"{year_str}-12-31"

            _, candidate_ids, emp_map, active_headcount = await AttendanceService._resolve_scope_employees(
                employee_id=employee_id,
                department=department,
            )

            if managed_department_ids is not None:
                allowed_depts = {str(d) for d in managed_department_ids}
                emp_map = {
                    eid: edoc for eid, edoc in emp_map.items()
                    if str(edoc.get("department_id") or edoc.get("department") or "") in allowed_depts
                }
                candidate_ids = list(emp_map.keys())
                active_headcount = len(emp_map)

            if scope == "self" and active_headcount == 0:
                total_employees = 1
            else:
                total_employees = active_headcount

            if employee_id is None and department and not candidate_ids:
                empty_today = AttendanceService._summarize_attendance_records([], 0, is_today=True)
                empty_today["date"] = today_str
                empty_month = AttendanceService._summarize_attendance_records([], 0, is_today=False)
                empty_year = AttendanceService._summarize_attendance_records([], 0, is_today=False) if include_year else None
                return {
                    "scope": scope,
                    "filters": {
                        "month": resolved_month,
                        "start_date": start_date,
                        "end_date": end_date,
                        "department": department,
                        "employee_id": None,
                        "status": status,
                    },
                    "period": {
                        "month": resolved_month,
                        "month_start_date": month_start,
                        "month_end_date": month_end,
                        "year": year_str,
                        "year_start_date": year_start,
                        "year_end_date": year_end,
                        "timezone": tz_name,
                    },
                    "today": empty_today,
                    "month": empty_month,
                    "year": empty_year,
                }, None

            date_window = (
                {
                    "$or": [
                        {"date": {"$gte": year_start, "$lte": year_end}},
                        {"date": {"$gte": month_start, "$lte": month_end}},
                        {"date": today_str},
                    ]
                }
                if include_year
                else {"$or": [{"date": {"$gte": month_start, "$lte": month_end}}, {"date": today_str}]}
            )

            conditions: List[Dict[str, Any]] = [
                {"is_deleted": {"$ne": True}},
                date_window,
            ]
            if candidate_ids is not None:
                conditions.append({"employee_id": {"$in": candidate_ids}})

            status_filter = AttendanceService._build_status_filter(status)
            if status_filter:
                conditions.append(status_filter)

            query = {"$and": conditions} if len(conditions) > 1 else conditions[0]
            projection = {
                "employee_id": 1,
                "date": 1,
                "status": 1,
                "attendance_status": 1,
                "is_late": 1,
                "is_permission": 1,
                "is_half_day": 1,
                "leave_type_code": 1,
                "clock_in": 1,
                "clock_out": 1,
                "total_work_hours": 1,
                "total_break_hours": 1,
                "breaks": 1,
                "is_on_break": 1,
                "overtime_hours": 1,
                "requested_overtime_hours": 1,
                "approved_overtime_hours": 1,
                "ot_status": 1,
                "device_type": 1,
            }

            raw_records = await attendance_collection.find(query, projection).to_list(length=None)

            # Deduplicate per canonical employee + date while excluding records of deleted employees
            # when scanning org-wide without explicit self IDs
            scoped_records: List[dict] = []
            for r in raw_records:
                emp_id_val = str(r.get("employee_id") or "")
                if emp_id_val in emp_map or scope == "self":
                    scoped_records.append(r)

            today_records = [r for r in scoped_records if r.get("date") == today_str]
            month_records = [r for r in scoped_records if month_start <= str(r.get("date") or "") <= month_end]
            year_records = [r for r in scoped_records if year_start <= str(r.get("date") or "") <= year_end] if include_year else []

            today_summary = AttendanceService._summarize_attendance_records(today_records, total_employees, is_today=True)
            today_summary["date"] = today_str
            month_summary = AttendanceService._summarize_attendance_records(month_records, total_employees, is_today=False)
            year_summary = (
                AttendanceService._summarize_attendance_records(year_records, total_employees, is_today=False)
                if include_year
                else None
            )

            filter_emp_val = (
                str(employee_id)
                if isinstance(employee_id, str)
                else (candidate_ids[0] if scope == "self" and candidate_ids else None)
            )

            return {
                "scope": scope,
                "filters": {
                    "month": resolved_month,
                    "start_date": start_date,
                    "end_date": end_date,
                    "department": department,
                    "employee_id": filter_emp_val,
                    "status": status,
                },
                "period": {
                    "month": resolved_month,
                    "month_start_date": month_start,
                    "month_end_date": month_end,
                    "year": year_str,
                    "year_start_date": year_start,
                    "year_end_date": year_end,
                    "timezone": tz_name,
                },
                "today": today_summary,
                "month": month_summary,
                "year": year_summary,
            }, None
        except Exception as e:
            traceback.print_exc()
            return None, str(e)

    @staticmethod
    async def list(
        month: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        employee_id: Optional[str] = None,
        status: Optional[str] = None,
        department: Optional[str] = None,
    ) -> Tuple[Optional[dict], Optional[str]]:
        try:
            company_now = await get_company_now()
            _, resolved_start, resolved_end, date_err = AttendanceService._resolve_date_range(
                month, start_date, end_date, company_now
            )
            if date_err:
                return None, date_err

            conditions: List[Dict[str, Any]] = [
                {"is_deleted": {"$ne": True}},
                {"date": {"$gte": resolved_start, "$lte": resolved_end}},
            ]

            if employee_id:
                emp = await employees_collection.find_one({
                    "$or": [
                        {"_id": ObjectId(employee_id) if ObjectId.is_valid(employee_id) else "000000000000000000000000"},
                        {"employee_no_id": employee_id},
                    ]
                })
                if emp:
                    emp_mongo_id = str(emp.get("_id"))
                    emp_bio_id = emp.get("employee_no_id")
                    emp_ids = [emp_mongo_id] + ([str(emp_bio_id)] if emp_bio_id else [])
                    conditions.append({"employee_id": {"$in": emp_ids}})
                else:
                    conditions.append({"employee_id": employee_id})

            status_filter = AttendanceService._build_status_filter(status)
            if status_filter:
                conditions.append(status_filter)

            if department and not employee_id:
                dept_emps = await employees_collection.find(
                    {"department": department, "is_deleted": {"$ne": True}},
                    {"_id": 1, "employee_no_id": 1}
                ).to_list(length=None)
                dept_emp_ids = []
                for de in dept_emps:
                    dept_emp_ids.append(str(de["_id"]))
                    if de.get("employee_no_id"):
                        dept_emp_ids.append(str(de["employee_no_id"]))
                conditions.append({"employee_id": {"$in": dept_emp_ids}})

            query = {"$and": conditions} if len(conditions) > 1 else conditions[0]

            records = (
                await attendance_collection.find(query)
                .sort("date", -1)
                .to_list(length=None)
            )

            employees = await employees_collection.find({"is_deleted": {"$ne": True}}).to_list(length=None)
            emp_map = {}
            for e in employees:
                e_norm = normalize(e)
                emp_map[str(e["_id"])] = e_norm
                if e_norm.get("employee_no_id"):
                    emp_map[str(e_norm["employee_no_id"])] = e_norm

            result = []
            for r in records:
                r_norm = normalize(r)
                emp_data = emp_map.get(str(r_norm.get("employee_id")))
                if not emp_data:
                    continue

                r_norm["employee_details"] = get_employee_basic_details(emp_data)

                # Get employee's assigned shift
                shift = None
                shift_id = emp_data.get("shift_id")

                if shift_id and ObjectId.is_valid(str(shift_id)):
                    shift = await shifts_collection.find_one({
                        "_id": ObjectId(str(shift_id)),
                        "is_deleted": {"$ne": True}
                    })

                # If no employee shift, check department default shift
                if not shift and emp_data.get("department"):
                    dept = await departments_collection.find_one({
                        "name": emp_data.get("department"),
                        "is_deleted": {"$ne": True}
                    })

                    if dept:
                        default_shift_id = dept.get("default_shift_id")

                        if default_shift_id and ObjectId.is_valid(str(default_shift_id)):
                            shift = await shifts_collection.find_one({
                                "_id": ObjectId(str(default_shift_id)),
                                "is_deleted": {"$ne": True}
                            })

                r_norm["shift"] = None

                if shift:
                    r_norm["shift"] = {
                        "id": str(shift["_id"]),
                        "name": shift.get("name"),
                        "start_time": shift.get("start_time"),
                        "end_time": shift.get("end_time"),
                    }

                result.append(r_norm)

            return {"data": result}, None
        except Exception as e:
            traceback.print_exc()
            return None, str(e)

    @staticmethod
    async def get_employee_attendance(
        employee_id: str,
        month: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
    ) -> Tuple[Optional[dict], Optional[str]]:
        try:
            return await AttendanceService.list(
                month=month,
                start_date=start_date,
                end_date=end_date,
                employee_id=employee_id,
            )
        except Exception as e:
            traceback.print_exc()
            return None, str(e)

    @staticmethod
    async def edit_attendance_record(
        attendance_id: str,
        data: AttendanceAdminEdit
    ) -> Tuple[Optional[dict], Optional[str]]:
        try:
            if not ObjectId.is_valid(attendance_id):
                return None, "Invalid attendance ID"

            existing = await attendance_collection.find_one({"_id": ObjectId(attendance_id), "is_deleted": {"$ne": True}})
            if not existing:
                return None, "Attendance record not found"

            tz_name = await get_company_timezone_name()
            update_fields = {}
            if data.clock_in is not None:
                update_fields["clock_in"] = to_utc_iso(data.clock_in, tz_name)
            if data.clock_out is not None:
                update_fields["clock_out"] = to_utc_iso(data.clock_out, tz_name)
            if data.status is not None:
                update_fields["status"] = data.status
            if data.attendance_status is not None:
                update_fields["attendance_status"] = data.attendance_status
            if data.notes is not None:
                update_fields["notes"] = data.notes

            c_in = update_fields.get("clock_in") if "clock_in" in update_fields else existing.get("clock_in")
            c_out = update_fields.get("clock_out") if "clock_out" in update_fields else existing.get("clock_out")

            if c_in and c_out:
                try:
                    dt_in = parse_to_utc_datetime(c_in, tz_name)
                    dt_out = parse_to_utc_datetime(c_out, tz_name)
                    if dt_out >= dt_in:
                        duration_h = round((dt_out - dt_in).total_seconds() / 3600, 2)
                        update_fields["total_work_hours"] = duration_h

                        emp_rec = await employees_collection.find_one({
                            "$or": [
                                {"_id": ObjectId(existing["employee_id"]) if ObjectId.is_valid(existing["employee_id"]) else "000000000000000000000000"},
                                {"employee_no_id": existing["employee_id"]},
                            ]
                        })
                        shift_dur = 9.0
                        if emp_rec and emp_rec.get("shift_id") and ObjectId.is_valid(emp_rec["shift_id"]):
                            s_doc = await shifts_collection.find_one({"_id": ObjectId(emp_rec["shift_id"])})
                            if s_doc:
                                try:
                                    s1 = datetime.strptime(s_doc.get("start_time", "09:00"), "%H:%M")
                                    s2 = datetime.strptime(s_doc.get("end_time", "18:00"), "%H:%M")
                                    if s2 < s1:
                                        s2 += timedelta(days=1)
                                    shift_dur = (s2 - s1).total_seconds() / 3600
                                except Exception:
                                    pass
                        overtime_val = max(0.0, round(duration_h - shift_dur, 2))
                        update_fields["overtime_hours"] = overtime_val
                        if overtime_val > 0:
                            if existing.get("ot_status") not in ("Approved", "Rejected"):
                                update_fields["ot_status"] = "Pending"
                                update_fields["approved_overtime_hours"] = 0.0
                        else:
                            update_fields["ot_status"] = None
                            update_fields["approved_overtime_hours"] = 0.0
                except Exception:
                    pass

            update_fields["updated_at"] = datetime.utcnow()
            await attendance_collection.update_one({"_id": ObjectId(attendance_id)}, {"$set": update_fields})

            updated = await attendance_collection.find_one({"_id": ObjectId(attendance_id)})
            r_norm = normalize(updated)

            emp_id = r_norm.get("employee_id")
            emp = None
            if emp_id:
                emp = await employees_collection.find_one({
                    "$or": [
                        {"_id": ObjectId(emp_id) if ObjectId.is_valid(emp_id) else "000000000000000000000000"},
                        {"employee_no_id": emp_id},
                    ]
                })
            r_norm["employee_details"] = get_employee_basic_details(normalize(emp)) if emp else None

            return r_norm, None
        except Exception as e:
            traceback.print_exc()
            return None, str(e)

    _biometric_indexes_ready = False
    BIOMETRIC_DEBOUNCE_SECONDS = 120

    @staticmethod
    async def _ensure_biometric_indexes() -> None:
        if AttendanceService._biometric_indexes_ready:
            return
        try:
            await biometric_logs_collection.create_index(
                [("biometric_id", 1), ("timestamp_utc", 1), ("punch", 1)],
                unique=True,
                name="uniq_biometric_punch",
            )
            await biometric_logs_collection.create_index(
                [("employee_id", 1), ("date", 1), ("timestamp_utc", 1)],
                name="idx_biometric_emp_date_ts",
            )
            AttendanceService._biometric_indexes_ready = True
        except Exception:
            traceback.print_exc()

    @staticmethod
    async def _recompute_attendance_from_biometric_logs(
        employee: dict, date_str: str, tz_name: str
    ) -> bool:
        """
        Deterministically rebuild an employee's attendance record for a date from
        all stored raw biometric punches (supports 0=IN / 1=OUT devices).
        - First IN becomes clock_in.
        - Intermediate OUT -> IN pairs become biometric breaks (source="biometric").
        - Final OUT (if after last IN) becomes clock_out; otherwise clock_out is None
          so the employee remains active and manual breaks work again.
        - total_work_hours uses gross duration (clock_out - clock_in) to match web/mobile logic.
        """
        employee_id = str(employee["_id"])
        tz = resolve_timezone(tz_name)

        raw_logs = await biometric_logs_collection.find(
            {"employee_id": employee_id, "date": date_str}
        ).to_list(length=None)
        if not raw_logs:
            return False

        parsed_logs = []
        for doc in raw_logs:
            ts_str = doc.get("timestamp_utc") or doc.get("timestamp")
            if not ts_str:
                continue
            try:
                ts_dt = parse_to_utc_datetime(ts_str, tz_name)
                normalized_ts = ts_dt.isoformat().replace("+00:00", "Z")
            except Exception:
                continue
            punch_raw = str(doc.get("punch")).strip() if doc.get("punch") is not None else None
            parsed_logs.append((ts_dt, normalized_ts, punch_raw))

        if not parsed_logs:
            return False

        parsed_logs.sort(key=lambda x: x[0])

        # Build debounced alternating IN/OUT sequence
        events: List[Tuple[datetime, str, str]] = []
        debounce_s = AttendanceService.BIOMETRIC_DEBOUNCE_SECONDS

        for ts_dt, normalized_ts, punch_raw in parsed_logs:
            if punch_raw == "0":
                direction = "in"
            elif punch_raw == "1":
                direction = "out"
            else:
                direction = "in" if (not events or events[-1][2] == "out") else "out"

            if not events:
                if direction == "in":
                    events.append((ts_dt, normalized_ts, direction))
                continue

            prev_dt, _, prev_dir = events[-1]
            gap_seconds = (ts_dt - prev_dt).total_seconds()

            if direction == prev_dir:
                if direction == "out":
                    # Keep the latest OUT timestamp for the same exit session
                    events[-1] = (ts_dt, normalized_ts, direction)
                # For duplicate IN without an intervening OUT, keep the earliest IN
                continue

            if prev_dir == "in" and direction == "out" and gap_seconds < debounce_s:
                # Ignore accidental OUT double-tap right after clocking in
                continue

            if prev_dir == "out" and direction == "in" and gap_seconds < debounce_s:
                # Cancel a brief OUT -> IN bounce instead of creating a sub-2-min break
                events.pop()
                continue

            events.append((ts_dt, normalized_ts, direction))

        if not events:
            return False

        clock_in_dt, clock_in_str, _ = events[0]
        clock_out_dt: Optional[datetime] = None
        clock_out_str: Optional[str] = None
        biometric_breaks: List[dict] = []

        idx = 1
        while idx < len(events):
            out_dt, out_str, ev_dir = events[idx]
            if ev_dir != "out":
                idx += 1
                continue
            if idx + 1 < len(events) and events[idx + 1][2] == "in":
                in_dt, in_str, _ = events[idx + 1]
                duration_minutes = round((in_dt - out_dt).total_seconds() / 60, 2)
                biometric_breaks.append({
                    "id": str(uuid.uuid5(
                        uuid.NAMESPACE_DNS,
                        f"{employee_id}:{date_str}:{out_str}:{in_str}"
                    )),
                    "break_type": "Biometric Break",
                    "start_time": out_str,
                    "end_time": in_str,
                    "duration_minutes": duration_minutes,
                    "source": "biometric",
                    "notes": "Auto-derived from biometric punch logs",
                })
                idx += 2
            else:
                clock_out_dt = out_dt
                clock_out_str = out_str
                idx += 1

        attendance = await attendance_collection.find_one(
            {"employee_id": employee_id, "date": date_str}
        )

        # Preserve manual breaks logged via web/mobile; replace only biometric-derived breaks
        existing_breaks = list((attendance or {}).get("breaks") or [])
        manual_breaks = [b for b in existing_breaks if b.get("source") != "biometric"]

        # Auto-close any open manual break when a biometric clock_out is active
        if clock_out_str and any(not b.get("end_time") for b in manual_breaks):
            closed_manual, _, _, close_err = AttendanceService._close_active_break(
                manual_breaks, clock_out_str
            )
            if not close_err:
                manual_breaks = closed_manual

        merged_breaks = manual_breaks + biometric_breaks
        try:
            merged_breaks.sort(key=lambda b: parse_to_utc_datetime(b["start_time"], tz_name))
        except Exception:
            pass

        total_break_hours = round(
            sum(float(b.get("duration_minutes", 0.0)) for b in merged_breaks) / 60, 2
        )
        is_on_break = bool(not clock_out_str and any(not b.get("end_time") for b in merged_breaks))

        # Gross work hours (clock_out - clock_in), matching web/mobile clock_out logic
        total_work_hours = 0.0
        if clock_out_dt and clock_out_dt > clock_in_dt:
            total_work_hours = round((clock_out_dt - clock_in_dt).total_seconds() / 3600, 2)

        # Shift / late / leave status calculation based on first clock_in
        shift = None
        shift_id = employee.get("shift_id")
        if shift_id and ObjectId.is_valid(shift_id):
            shift = await shifts_collection.find_one({"_id": ObjectId(shift_id)})

        if not shift and employee.get("department"):
            dept = await departments_collection.find_one({"name": employee.get("department")})
            if dept and dept.get("default_shift_id") and ObjectId.is_valid(dept["default_shift_id"]):
                shift = await shifts_collection.find_one({"_id": ObjectId(dept["default_shift_id"])})

        work_start_time = "09:00"
        work_end_time = "18:00"
        late_grace_period = 15

        if shift:
            work_start_time = shift.get("start_time", "09:00")
            work_end_time = shift.get("end_time", "18:00")
            late_grace_period = shift.get("late_threshold_minutes", 15)

        def _bio_parse_time(t_str, fallback="09:00"):
            for fmt in ("%H:%M", "%H:%M:%S"):
                try:
                    return datetime.strptime(t_str, fmt).time()
                except ValueError:
                    pass
            return datetime.strptime(fallback, "%H:%M").time()

        work_start = _bio_parse_time(work_start_time, "09:00")
        work_end = _bio_parse_time(work_end_time, "18:00")

        s_min = work_start.hour * 60 + work_start.minute
        e_min = work_end.hour * 60 + work_end.minute
        mid_min = s_min + (e_min - s_min) // 2
        mid_h, mid_m = divmod(mid_min, 60)
        mid_shift_time = _time(mid_h, mid_m)

        clock_in_local_time = clock_in_dt.astimezone(tz).time()
        approved_leave = await leave_requests_collection.find_one({
            "employee_id": employee_id,
            "status": "Approved",
            "start_date": {"$lte": date_str},
            "end_date": {"$gte": date_str},
        })

        leave_duration_type = approved_leave.get("leave_duration_type") if approved_leave else None
        half_day_session = approved_leave.get("half_day_session") if approved_leave else None

        leave_type_code = None
        if approved_leave and approved_leave.get("leave_type_id") and ObjectId.is_valid(approved_leave["leave_type_id"]):
            lt = await leave_types_collection.find_one({"_id": ObjectId(approved_leave["leave_type_id"])})
            if lt:
                leave_type_code = lt.get("code")

        effective_start = work_start
        if leave_duration_type == "Half Day" and half_day_session == "First Half":
            effective_start = mid_shift_time

        is_late = False
        ci_min = clock_in_local_time.hour * 60 + clock_in_local_time.minute
        es_min = effective_start.hour * 60 + effective_start.minute
        if ci_min > es_min:
            minutes_late = ci_min - es_min
            if minutes_late > late_grace_period:
                is_late = True

        is_permission = False
        is_half_day = False

        if leave_duration_type == "Permission":
            is_permission = True
            attendance_status = "Permission"
        elif leave_duration_type == "Half Day":
            is_half_day = True
            attendance_status = "Half Day"
        elif is_late:
            attendance_status = "Late"
        else:
            attendance_status = "Ontime"

        common_fields = {
            "clock_in": clock_in_str,
            "clock_out": clock_out_str,
            "total_work_hours": total_work_hours,
            "breaks": merged_breaks,
            "total_break_hours": total_break_hours,
            "is_on_break": is_on_break,
            "device_type": "Biometric",
            "location": "At Office",
            "is_late": is_late,
            "updated_at": datetime.utcnow(),
        }

        if attendance:
            is_full_day_leave_bio = (
                attendance.get("status") == "Leave"
                and leave_duration_type not in ["Half Day", "Permission"]
            )
            if is_full_day_leave_bio:
                await attendance_collection.update_one(
                    {"_id": attendance["_id"]},
                    {
                        "$set": {
                            **common_fields,
                            "notes": "Clocked in via Biometric while on Full Day Leave – balance preserved",
                        }
                    },
                )
            else:
                await attendance_collection.update_one(
                    {"_id": attendance["_id"]},
                    {
                        "$set": {
                            **common_fields,
                            "status": "Present",
                            "attendance_status": attendance_status,
                            "is_permission": is_permission,
                            "is_half_day": is_half_day,
                            "leave_type_code": leave_type_code,
                        }
                    },
                )
        else:
            new_record = {
                "employee_id": employee_id,
                "date": date_str,
                **common_fields,
                "status": "Present",
                "attendance_status": attendance_status,
                "is_permission": is_permission,
                "is_half_day": is_half_day,
                "leave_type_code": leave_type_code,
                "shift_id": str(shift["_id"]) if shift else None,
                "is_deleted": False,
                "deleted_at": None,
                "created_at": datetime.utcnow(),
            }
            await attendance_collection.insert_one(new_record)

        return True

    @staticmethod
    async def bulk_sync_biometric_logs(logs: List[BiometricLogItem]) -> Tuple[Optional[dict], Optional[str]]:
        try:
            await AttendanceService._ensure_biometric_indexes()
            processed_count = 0
            errors = []
            sorted_logs = sorted(logs, key=lambda x: x.timestamp)
            tz_name = await get_company_timezone_name()
            tz = resolve_timezone(tz_name)
            affected_days: Dict[Tuple[str, str], dict] = {}

            for log in sorted_logs:
                try:
                    try:
                        log_time_utc = parse_to_utc_datetime(log.timestamp, tz_name)
                    except Exception:
                        continue

                    log_time_local = log_time_utc.astimezone(tz)
                    date_str = log_time_local.strftime("%Y-%m-%d")
                    time_str = log_time_utc.isoformat().replace("+00:00", "Z")
                    bio_id_str = str(log.user_id).strip()
                    punch_val = str(log.punch).strip() if log.punch is not None else None

                    employee = await employees_collection.find_one(
                        {"biometric_id": bio_id_str, "is_deleted": {"$ne": True}}
                    )
                    if not employee:
                        pending_log = {
                            "user_id": bio_id_str,
                            "timestamp": log.timestamp,
                            "status": log.status,
                            "punch": log.punch,
                            "created_at": datetime.utcnow()
                        }
                        exists = await pending_biometric_logs_collection.find_one({
                            "user_id": bio_id_str,
                            "timestamp": log.timestamp,
                            "punch": log.punch
                        })
                        if not exists:
                            await pending_biometric_logs_collection.insert_one(pending_log)
                        processed_count += 1
                        continue

                    employee_id = str(employee["_id"])
                    raw_doc = {
                        "employee_id": employee_id,
                        "biometric_id": bio_id_str,
                        "date": date_str,
                        "timestamp": log.timestamp,
                        "timestamp_utc": time_str,
                        "punch": punch_val,
                        "status": log.status,
                        "created_at": datetime.utcnow(),
                    }
                    await biometric_logs_collection.update_one(
                        {
                            "biometric_id": bio_id_str,
                            "timestamp_utc": time_str,
                            "punch": punch_val,
                        },
                        {"$setOnInsert": raw_doc},
                        upsert=True,
                    )
                    affected_days[(employee_id, date_str)] = employee
                    processed_count += 1
                except Exception as e:
                    errors.append(f"Error processing log for {log.user_id}: {str(e)}")
                    continue

            recomputed_days = 0
            for (employee_id, date_str), employee in affected_days.items():
                try:
                    updated = await AttendanceService._recompute_attendance_from_biometric_logs(
                        employee, date_str, tz_name
                    )
                    if updated:
                        recomputed_days += 1
                except Exception as e:
                    errors.append(f"Error recomputing attendance for {employee_id} on {date_str}: {str(e)}")

            return {
                "processed": processed_count,
                "recomputed_days": recomputed_days,
                "total_received": len(logs),
                "errors": errors,
            }, None
        except Exception as e:
            traceback.print_exc()
            return None, str(e)

    @staticmethod
    async def bulk_import_attendance(records: List[dict]) -> Tuple[Optional[dict], Optional[str]]:
        try:
            operations = []
            for rec in records:
                dt = rec.get("date")
                emp_id = rec.get("employee_id")
                if dt and emp_id:
                    rec["is_deleted"] = False
                    rec["deleted_at"] = None
                    operations.append(
                        UpdateOne(
                            {"employee_id": emp_id, "date": dt},
                            {"$set": {**rec, "updated_at": datetime.utcnow()}},
                            upsert=True,
                        )
                    )

            if operations:
                result = await attendance_collection.bulk_write(operations)
                return {
                    "success": True,
                    "matched": result.matched_count,
                    "upserted": result.upserted_count,
                    "modified": result.modified_count,
                }, None

            return {"success": True, "count": 0}, None
        except Exception as e:
            traceback.print_exc()
            return None, str(e)

    @staticmethod
    async def start_overtime(
        employee_id: Any,
        ot_reason: Optional[str] = None,
    ) -> Tuple[Optional[dict], Optional[str]]:
        try:
            valid_ids = (
                [str(v) for v in employee_id if v]
                if isinstance(employee_id, (list, set, tuple))
                else [str(employee_id)]
            )
            tz_name = await get_company_timezone_name()
            from zoneinfo import ZoneInfo
            now_tz = datetime.now(ZoneInfo(tz_name))
            today_str = now_tz.strftime("%Y-%m-%d")

            existing = await attendance_collection.find_one({
                "employee_id": {"$in": valid_ids},
                "date": today_str,
                "is_deleted": {"$ne": True},
            })
            if not existing:
                yesterday_str = (now_tz - timedelta(days=1)).strftime("%Y-%m-%d")
                existing = await attendance_collection.find_one({
                    "employee_id": {"$in": valid_ids},
                    "date": yesterday_str,
                    "ot_start_time": {"$exists": True, "$ne": None},
                    "ot_end_time": {"$in": [None, ""]},
                    "is_deleted": {"$ne": True},
                })
            if not existing:
                return None, "No attendance record found for today"

            if not existing.get("clock_out"):
                return None, "You can only start overtime after clocking out"

            if existing.get("ot_status") == "Approved":
                return None, "Overtime for this attendance record has already been approved"

            if existing.get("ot_start_time") and not existing.get("ot_end_time"):
                return None, "Overtime is already in progress"

            update_fields: Dict[str, Any] = {
                "ot_start_time": utc_now_iso(),
                "ot_end_time": None,
                "updated_at": datetime.utcnow(),
            }
            if ot_reason and ot_reason.strip():
                update_fields["ot_reason"] = ot_reason.strip()

            await attendance_collection.update_one({"_id": existing["_id"]}, {"$set": update_fields})
            updated = await attendance_collection.find_one({"_id": existing["_id"]})
            return normalize(updated), None
        except Exception as e:
            traceback.print_exc()
            return None, str(e)

    @staticmethod
    async def stop_overtime(
        employee_id: Any,
        ot_reason: Optional[str] = None,
    ) -> Tuple[Optional[dict], Optional[str]]:
        try:
            valid_ids = (
                [str(v) for v in employee_id if v]
                if isinstance(employee_id, (list, set, tuple))
                else [str(employee_id)]
            )
            tz_name = await get_company_timezone_name()
            from zoneinfo import ZoneInfo
            now_tz = datetime.now(ZoneInfo(tz_name))
            today_str = now_tz.strftime("%Y-%m-%d")

            existing = await attendance_collection.find_one({
                "employee_id": {"$in": valid_ids},
                "date": today_str,
                "is_deleted": {"$ne": True},
            })
            if not existing:
                yesterday_str = (now_tz - timedelta(days=1)).strftime("%Y-%m-%d")
                existing = await attendance_collection.find_one({
                    "employee_id": {"$in": valid_ids},
                    "date": yesterday_str,
                    "ot_start_time": {"$exists": True, "$ne": None},
                    "ot_end_time": {"$in": [None, ""]},
                    "is_deleted": {"$ne": True},
                })
            if not existing:
                return None, "No attendance record found for today"

            ot_start = existing.get("ot_start_time")
            if not ot_start or existing.get("ot_end_time"):
                return None, "No active overtime session found"

            ot_end = utc_now_iso()
            start_dt = datetime.fromisoformat(str(ot_start).replace("Z", "+00:00"))
            end_dt = datetime.fromisoformat(str(ot_end).replace("Z", "+00:00"))
            session_hours = round(max(0.0, (end_dt - start_dt).total_seconds() / 3600.0), 2)
            new_ot = round(float(existing.get("overtime_hours") or 0.0) + session_hours, 2)

            resolved_reason = (ot_reason.strip() if ot_reason and ot_reason.strip() else existing.get("ot_reason"))

            update_fields: Dict[str, Any] = {
                "ot_end_time": ot_end,
                "overtime_hours": new_ot,
                "requested_overtime_hours": new_ot,
                "ot_status": "Pending",
                "ot_rejection_reason": None,
                "approved_overtime_hours": 0.0,
                "updated_at": datetime.utcnow(),
            }
            if resolved_reason:
                update_fields["ot_reason"] = resolved_reason

            await attendance_collection.update_one({"_id": existing["_id"]}, {"$set": update_fields})
            updated = await attendance_collection.find_one({"_id": existing["_id"]})
            return normalize(updated), None
        except Exception as e:
            traceback.print_exc()
            return None, str(e)

    @staticmethod
    async def submit_overtime_request(
        attendance_id: str,
        employee_id: str,
        payload: OvertimeRequestCreate,
    ) -> Tuple[Optional[dict], Optional[str]]:
        try:
            if not ObjectId.is_valid(attendance_id):
                return None, "Invalid attendance ID"

            existing = await attendance_collection.find_one({
                "_id": ObjectId(attendance_id),
                "is_deleted": {"$ne": True},
            })
            if not existing:
                return None, "Attendance record not found"

            valid_ids = (
                {str(v) for v in employee_id if v}
                if isinstance(employee_id, (list, set, tuple))
                else {str(employee_id)}
            )
            if str(existing.get("employee_id")) not in valid_ids:
                return None, "You can only submit overtime requests for your own attendance records"

            if existing.get("ot_status") == "Approved":
                return None, "Overtime for this attendance record has already been approved"

            if not existing.get("clock_out"):
                return None, "You can only request overtime after clocking out"

            calculated_ot = round(float(existing.get("overtime_hours") or 0.0), 2)
            if calculated_ot <= 0:
                return None, "No overtime hours recorded for this attendance record"

            if payload.overtime_hours is not None:
                requested_ot = round(float(payload.overtime_hours), 2)
                if requested_ot <= 0:
                    return None, "Requested overtime hours must be greater than 0"
                if requested_ot > calculated_ot:
                    return None, f"Requested overtime hours ({requested_ot}) cannot exceed calculated overtime hours ({calculated_ot})"
            else:
                requested_ot = calculated_ot

            update_fields: Dict[str, Any] = {
                "ot_reason": payload.ot_reason.strip(),
                "requested_overtime_hours": requested_ot,
                "ot_status": "Pending",
                "ot_rejection_reason": None,
                "approved_overtime_hours": 0.0,
                "updated_at": datetime.utcnow(),
            }

            await attendance_collection.update_one({"_id": existing["_id"]}, {"$set": update_fields})
            updated = await attendance_collection.find_one({"_id": existing["_id"]})
            return normalize(updated), None
        except Exception as e:
            traceback.print_exc()
            return None, str(e)

    @staticmethod
    async def review_overtime(
        attendance_id: str,
        review: OvertimeReviewUpdate,
        reviewed_by: str,
    ) -> Tuple[Optional[dict], Optional[str]]:
        try:
            if not ObjectId.is_valid(attendance_id):
                return None, "Invalid attendance ID"

            existing = await attendance_collection.find_one({
                "_id": ObjectId(attendance_id),
                "is_deleted": {"$ne": True},
            })
            if not existing:
                return None, "Attendance record not found"

            calc_ot = float(existing.get("overtime_hours") or 0.0)
            if calc_ot <= 0 and not existing.get("ot_status"):
                return None, "No overtime recorded on this attendance record"

            now_iso = utc_now_iso()
            update_fields: Dict[str, Any] = {
                "ot_status": review.status,
                "ot_reviewed_by": reviewed_by,
                "ot_reviewed_at": now_iso,
                "updated_at": datetime.utcnow(),
            }

            if review.status == "Approved":
                default_ot = (
                    float(existing["requested_overtime_hours"])
                    if existing.get("requested_overtime_hours") is not None
                    else calc_ot
                )
                approved_hrs = (
                    float(review.approved_overtime_hours)
                    if review.approved_overtime_hours is not None
                    else default_ot
                )
                update_fields["approved_overtime_hours"] = round(max(0.0, approved_hrs), 2)
                update_fields["ot_rejection_reason"] = None
            else:
                update_fields["approved_overtime_hours"] = 0.0
                update_fields["ot_rejection_reason"] = review.rejection_reason

            await attendance_collection.update_one({"_id": existing["_id"]}, {"$set": update_fields})
            updated = await attendance_collection.find_one({"_id": existing["_id"]})
            res = normalize(updated)

            emp_id = res.get("employee_id")
            if emp_id:
                emp = await employees_collection.find_one({
                    "$or": [
                        {"_id": ObjectId(emp_id)} if ObjectId.is_valid(emp_id) else {"_id": None},
                        {"employee_id": emp_id},
                        {"id": emp_id},
                    ]
                })
                if emp:
                    res["employee_details"] = get_employee_basic_details(emp)

            return res, None
        except Exception as e:
            traceback.print_exc()
            return None, str(e)

    @staticmethod
    async def export_attendance_excel(
        month: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        employee_id: Optional[str] = None,
        status: Optional[str] = None,
        department: Optional[str] = None,
        search: Optional[str] = None,
    ) -> Tuple[Optional[io.BytesIO], Optional[str]]:
        """
        Exports attendance records as a styled Excel workbook (.xlsx),
        matching the FleetGlide check-in/out export sheet style.
        """
        try:
            result, error = await AttendanceService.list(
                month=month,
                start_date=start_date,
                end_date=end_date,
                employee_id=employee_id,
                status=status,
                department=department,
            )
            if error:
                return None, error

            records: List[Dict[str, Any]] = (result or {}).get("data", [])

            if search:
                q = search.strip().lower()
                records = [
                    r for r in records
                    if q in str((r.get("employee_details") or {}).get("name", "")).lower()
                    or q in str((r.get("employee_details") or {}).get("employee_no_id", "")).lower()
                ]

            import calendar
            from datetime import date as date_cls, timedelta

            def _parse_date_str(val: Optional[str]) -> Optional[date_cls]:
                if not val:
                    return None
                try:
                    return datetime.strptime(val.strip()[:10], "%Y-%m-%d").date()
                except Exception:
                    return None

            # Determine date range for matrix columns
            parsed_start = _parse_date_str(start_date)
            parsed_end = _parse_date_str(end_date)
            if parsed_start and parsed_end:
                range_start, range_end = parsed_start, parsed_end
            elif parsed_start:
                last_day = calendar.monthrange(parsed_start.year, parsed_start.month)[1]
                range_start = parsed_start
                range_end = date_cls(parsed_start.year, parsed_start.month, last_day)
            elif parsed_end:
                range_start = date_cls(parsed_end.year, parsed_end.month, 1)
                range_end = parsed_end
            else:
                period_str = month or datetime.utcnow().strftime("%Y-%m")
                try:
                    yr, mo = [int(p) for p in period_str.split("-")[:2]]
                except Exception:
                    now_dt = datetime.utcnow()
                    yr, mo = now_dt.year, now_dt.month
                last_day = calendar.monthrange(yr, mo)[1]
                range_start = date_cls(yr, mo, 1)
                range_end = date_cls(yr, mo, last_day)

            all_dates: List[date_cls] = []
            cur_d = range_start
            while cur_d <= range_end:
                all_dates.append(cur_d)
                cur_d += timedelta(days=1)

            # Group records by employee -> date string
            emp_map: Dict[str, Dict[str, Any]] = {}
            for r in records:
                emp = r.get("employee_details") or {}
                emp_key = str(emp.get("id") or emp.get("employee_no_id") or emp.get("name") or "unknown")
                if emp_key not in emp_map:
                    emp_map[emp_key] = {
                        "name": emp.get("name") or "Employee",
                        "employee_no_id": emp.get("employee_no_id") or "-",
                        "by_date": {},
                    }
                r_date = str(r.get("date") or "")[:10]
                if r_date:
                    emp_map[emp_key]["by_date"][r_date] = r

            employees_sorted = sorted(
                emp_map.values(),
                key=lambda e: (e["employee_no_id"], e["name"].lower()),
            )

            def _status_marker(item: Optional[Dict[str, Any]], is_weekend: bool) -> Tuple[str, str, Optional[str]]:
                """Returns (symbol, font_color_hex, optional_fill_hex)."""
                if not item:
                    return ("-", "94A3B8", None) if is_weekend else ("", "94A3B8", None)

                primary = str(item.get("status") or "").strip()
                sub = str(item.get("attendance_status") or "").strip()
                type_code = str(item.get("leave_type_code") or "").strip()

                if primary == "Present":
                    if sub == "Half Day" or item.get("is_half_day"):
                        return ("½", "2563EB", "EFF6FF")
                    if sub == "Permission" or item.get("is_permission"):
                        return ("PR", "7C3AED", "F5F3FF")
                    if sub == "Late" or item.get("is_late"):
                        return ("L", "D97706", "FFFBEB")
                    return ("✓", "059669", "ECFDF5")
                if primary == "Late":
                    return ("L", "D97706", "FFFBEB")
                if primary == "Half-Day" or primary == "Half Day":
                    return ("½", "2563EB", "EFF6FF")
                if primary == "Absent":
                    return ("A", "DC2626", "FEF2F2")
                if primary == "Leave" or primary == "On Leave":
                    if sub == "Half Day":
                        return ("½", "D97706", "FFFBEB")
                    return (type_code or "LV", "D97706", "FFFBEB")
                if primary == "Holiday":
                    return ("H", "4F46E5", "EEF2FF")
                return ("-", "64748B", None)

            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "Attendance Calendar"
            ws.views.sheetView[0].showGridLines = True

            # Styles definition
            title_font = Font(name="Calibri", size=14, bold=True, color="1E293B")
            meta_font = Font(name="Calibri", size=10, italic=True, color="64748B")
            legend_font = Font(name="Calibri", size=9, color="475569")

            header_font = Font(name="Calibri", size=9, bold=True, color="FFFFFF")
            header_fill = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")
            weekend_header_fill = PatternFill(start_color="4C1D2D", end_color="4C1D2D", fill_type="solid")

            white_fill = PatternFill(start_color="FFFFFF", end_color="FFFFFF", fill_type="solid")
            zebra_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")
            weekend_cell_fill = PatternFill(start_color="FDF2F4", end_color="FDF2F4", fill_type="solid")

            emp_name_font = Font(name="Calibri", size=10, bold=True, color="0F172A")

            thin_border = Border(
                left=Side(style="thin", color="E2E8F0"),
                right=Side(style="thin", color="E2E8F0"),
                top=Side(style="thin", color="E2E8F0"),
                bottom=Side(style="thin", color="E2E8F0"),
            )

            align_center = Alignment(horizontal="center", vertical="center", wrap_text=True)
            align_left = Alignment(horizontal="left", vertical="center", wrap_text=True)

            summary_headers = [
                ("PRESENT", "059669", "ECFDF5"),
                ("LATE", "D97706", "FFFBEB"),
                ("HALF DAY", "2563EB", "EFF6FF"),
                ("PERM.", "7C3AED", "F5F3FF"),
                ("ABSENT", "DC2626", "FEF2F2"),
                ("LEAVE", "D97706", "FFFBEB"),
                ("HOLIDAY", "4F46E5", "EEF2FF"),
            ]
            summary_start_col = 2 + len(all_dates)
            total_cols = 1 + len(all_dates) + len(summary_headers)

            # Title & Metadata rows
            ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=total_cols)
            title_cell = ws.cell(row=1, column=1, value="Attendance Calendar Report")
            title_cell.font = title_font
            title_cell.alignment = align_left
            ws.row_dimensions[1].height = 24

            period_label = (
                f"{range_start.strftime('%Y-%m-%d')} to {range_end.strftime('%Y-%m-%d')}"
                if (start_date or end_date)
                else range_start.strftime("%B %Y")
            )
            meta_text = f"Period: {period_label}  |  Generated: {datetime.utcnow().strftime('%Y-%m-%d %H:%M UTC')}  |  Employees: {len(employees_sorted)}"
            ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=total_cols)
            meta_cell = ws.cell(row=2, column=1, value=meta_text)
            meta_cell.font = meta_font
            meta_cell.alignment = align_left
            ws.row_dimensions[2].height = 18

            legend_text = "Legend:   ✓ = Present (On Time)   |   L = Late   |   ½ = Half Day   |   PR = Permission   |   A = Absent   |   LV = Leave   |   H = Holiday   |   - = Weekend"
            ws.merge_cells(start_row=3, start_column=1, end_row=3, end_column=total_cols)
            legend_cell = ws.cell(row=3, column=1, value=legend_text)
            legend_cell.font = legend_font
            legend_cell.alignment = align_left
            ws.row_dimensions[3].height = 16

            # Header row
            header_row_idx = 5
            ws.row_dimensions[header_row_idx].height = 30

            emp_header = ws.cell(row=header_row_idx, column=1, value="EMPLOYEE")
            emp_header.font = header_font
            emp_header.fill = header_fill
            emp_header.alignment = Alignment(horizontal="left", vertical="center")
            emp_header.border = thin_border
            ws.column_dimensions["A"].width = 28

            for offset, d in enumerate(all_dates, start=2):
                is_weekend = d.weekday() in (5, 6)  # Sat, Sun
                label = f"{d.strftime('%a').upper()}\n{d.day}"
                cell = ws.cell(row=header_row_idx, column=offset, value=label)
                cell.font = header_font
                cell.fill = weekend_header_fill if is_weekend else header_fill
                cell.alignment = align_center
                cell.border = thin_border
                ws.column_dimensions[get_column_letter(offset)].width = 6

            for s_idx, (s_label, _, _) in enumerate(summary_headers):
                col_idx = summary_start_col + s_idx
                s_cell = ws.cell(row=header_row_idx, column=col_idx, value=s_label)
                s_cell.font = header_font
                s_cell.fill = header_fill
                s_cell.alignment = align_center
                s_cell.border = thin_border
                ws.column_dimensions[get_column_letter(col_idx)].width = 10

            # Data rows
            for idx, emp in enumerate(employees_sorted):
                row_idx = header_row_idx + 1 + idx
                ws.row_dimensions[row_idx].height = 30
                base_fill = white_fill if idx % 2 == 0 else zebra_fill

                emp_label = f"{emp['name']}\n{emp['employee_no_id']}"
                emp_cell = ws.cell(row=row_idx, column=1, value=emp_label)
                emp_cell.font = emp_name_font
                emp_cell.fill = base_fill
                emp_cell.alignment = align_left
                emp_cell.border = thin_border

                counts = {
                    "present": 0,
                    "late": 0,
                    "half_day": 0,
                    "permission": 0,
                    "absent": 0,
                    "leave": 0,
                    "holiday": 0,
                }

                for offset, d in enumerate(all_dates, start=2):
                    is_weekend = d.weekday() in (5, 6)
                    rec = emp["by_date"].get(d.strftime("%Y-%m-%d"))
                    symbol, color_hex, fill_hex = _status_marker(rec, is_weekend)

                    if symbol == "✓":
                        counts["present"] += 1
                    elif symbol == "L":
                        counts["late"] += 1
                    elif symbol == "½":
                        counts["half_day"] += 1
                    elif symbol == "PR":
                        counts["permission"] += 1
                    elif symbol == "A":
                        counts["absent"] += 1
                    elif symbol == "H":
                        counts["holiday"] += 1
                    elif symbol not in ("-", ""):
                        counts["leave"] += 1

                    cell = ws.cell(row=row_idx, column=offset, value=symbol)
                    cell.font = Font(name="Calibri", size=10, bold=(symbol != "-"), color=color_hex)
                    if fill_hex:
                        cell.fill = PatternFill(start_color=fill_hex, end_color=fill_hex, fill_type="solid")
                    elif is_weekend:
                        cell.fill = weekend_cell_fill
                    else:
                        cell.fill = base_fill
                    cell.alignment = align_center
                    cell.border = thin_border

                summary_values = [
                    counts["present"],
                    counts["late"],
                    counts["half_day"],
                    counts["permission"],
                    counts["absent"],
                    counts["leave"],
                    counts["holiday"],
                ]
                for s_idx, (_, s_color, s_fill) in enumerate(summary_headers):
                    col_idx = summary_start_col + s_idx
                    val = summary_values[s_idx]
                    s_cell = ws.cell(row=row_idx, column=col_idx, value=val)
                    s_cell.font = Font(name="Calibri", size=10, bold=True, color=s_color if val else "94A3B8")
                    s_cell.fill = PatternFill(start_color=s_fill, end_color=s_fill, fill_type="solid") if val else base_fill
                    s_cell.alignment = align_center
                    s_cell.border = thin_border

            ws.freeze_panes = f"B{header_row_idx + 1}"

            # -----------------------------------------------------------------
            # Sheet 2: Attendance Records (detailed row-by-row log)
            # -----------------------------------------------------------------
            def _fmt_time(val: Any) -> str:
                if not val:
                    return "-"
                if isinstance(val, datetime):
                    return val.strftime("%I:%M %p")
                try:
                    dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
                    return dt.strftime("%I:%M %p")
                except Exception:
                    return str(val)

            ws_records = wb.create_sheet(title="Attendance Records")
            ws_records.views.sheetView[0].showGridLines = True

            rec_headers = [
                "Date",
                "Employee Name",
                "Employee ID",
                "Clock-In Time",
                "Clock-Out Time",
                "Total Work Hours",
                "Break (mins)",
                "Overtime Hours",
                "Overtime Status",
                "Status",
                "Device Type",
            ]
            rec_header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
            rec_cell_font = Font(name="Calibri", size=10, color="0F172A")
            rec_align_center = Alignment(horizontal="center", vertical="center")
            rec_align_left = Alignment(horizontal="left", vertical="center")

            ws_records.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(rec_headers))
            r_title = ws_records.cell(row=1, column=1, value="Attendance Records Report")
            r_title.font = title_font
            r_title.alignment = rec_align_left
            ws_records.row_dimensions[1].height = 24

            r_meta_text = f"Period: {period_label}  |  Generated: {datetime.utcnow().strftime('%Y-%m-%d %H:%M UTC')}  |  Total Records: {len(records)}"
            ws_records.merge_cells(start_row=2, start_column=1, end_row=2, end_column=len(rec_headers))
            r_meta = ws_records.cell(row=2, column=1, value=r_meta_text)
            r_meta.font = meta_font
            r_meta.alignment = rec_align_left
            ws_records.row_dimensions[2].height = 18

            rec_header_row = 4
            ws_records.row_dimensions[rec_header_row].height = 24
            for col_idx, h in enumerate(rec_headers, start=1):
                cell = ws_records.cell(row=rec_header_row, column=col_idx, value=h)
                cell.font = rec_header_font
                cell.fill = header_fill
                cell.alignment = rec_align_center
                cell.border = thin_border

            for idx, item in enumerate(records):
                row_idx = rec_header_row + 1 + idx
                ws_records.row_dimensions[row_idx].height = 20
                fill = white_fill if idx % 2 == 0 else zebra_fill

                emp = item.get("employee_details") or {}
                breaks = item.get("breaks") or []
                total_break_mins = item.get("total_break_minutes")
                if total_break_mins is None and isinstance(breaks, list):
                    total_break_mins = sum(b.get("duration_minutes", 0) or 0 for b in breaks)

                work_hours = item.get("total_work_hours")
                ot_hours = item.get("overtime_hours")

                row_values = [
                    item.get("date") or "-",
                    emp.get("name") or "Employee",
                    emp.get("employee_no_id") or "-",
                    _fmt_time(item.get("clock_in")),
                    _fmt_time(item.get("clock_out")),
                    f"{work_hours} hrs" if work_hours is not None else "-",
                    total_break_mins if total_break_mins else 0,
                    f"{ot_hours} hrs" if ot_hours else "-",
                    item.get("overtime_status") or "-",
                    item.get("status") or "-",
                    item.get("device_type") or "Web",
                ]

                for col_idx, val in enumerate(row_values, start=1):
                    cell = ws_records.cell(row=row_idx, column=col_idx, value=val)
                    cell.font = rec_cell_font
                    cell.fill = fill
                    cell.border = thin_border
                    cell.alignment = rec_align_left if col_idx == 2 else rec_align_center

            for col_idx in range(1, len(rec_headers) + 1):
                col_letter = get_column_letter(col_idx)
                max_len = len(rec_headers[col_idx - 1])
                for r_idx in range(rec_header_row + 1, rec_header_row + 1 + len(records)):
                    val = ws_records.cell(row=r_idx, column=col_idx).value
                    if val is not None:
                        max_len = max(max_len, len(str(val)))
                ws_records.column_dimensions[col_letter].width = min(max_len + 4, 36)

            ws_records.freeze_panes = f"A{rec_header_row + 1}"

            output = io.BytesIO()
            wb.save(output)
            output.seek(0)
            return output, None
        except Exception as e:
            traceback.print_exc()
            return None, str(e)

    @staticmethod
    async def update_attendance(
        attendance_id: str,
        update_payload: dict,
        updated_by: str,
    ) -> Tuple[Optional[dict], Optional[str]]:
        try:
            if not ObjectId.is_valid(attendance_id):
                return None, "Invalid attendance ID"

            existing = await attendance_collection.find_one(
                {"_id": ObjectId(attendance_id), "is_deleted": {"$ne": True}}
            )
            if not existing:
                return None, "Attendance record not found"

            new_status = update_payload.get("status")
            if new_status == "Leave":
                return None, "Cannot manually set status to Leave. Please submit and approve a leave request instead."

            old_status = existing.get("status")
            update_fields: Dict[str, Any] = {
                k: v for k, v in update_payload.items() if v is not None
            }

            clock_in_val = update_fields.get("clock_in", existing.get("clock_in"))
            clock_out_val = update_fields.get("clock_out", existing.get("clock_out"))

            if (
                ("clock_in" in update_fields or "clock_out" in update_fields)
                and "total_work_hours" not in update_fields
                and clock_in_val
                and clock_out_val
            ):
                try:
                    t_in = datetime.fromisoformat(str(clock_in_val).replace("Z", "+00:00"))
                    t_out = datetime.fromisoformat(str(clock_out_val).replace("Z", "+00:00"))
                    diff_secs = (t_out - t_in).total_seconds()
                    if diff_secs < 0:
                        return None, "Clock out time cannot be earlier than clock in time."
                    update_fields["total_work_hours"] = round(diff_secs / 3600.0, 2)
                except ValueError:
                    pass

            if new_status == "Absent":
                update_fields["attendance_status"] = update_fields.get("attendance_status", "Absent")
                update_fields["is_late"] = False
                update_fields["is_half_day"] = False
                update_fields["is_permission"] = False
                update_fields["total_work_hours"] = 0.0
                update_fields["overtime_hours"] = 0.0
            elif new_status == "Holiday":
                update_fields["is_late"] = False
                update_fields["is_half_day"] = False
                update_fields["is_permission"] = False
            elif new_status in ("Present", "Half Day"):
                if new_status == "Half Day":
                    update_fields["status"] = "Present"
                    update_fields["attendance_status"] = "Half Day"
                    update_fields["is_late"] = False
                    update_fields["is_half_day"] = True
                    update_fields["is_permission"] = False
                else:
                    att_status = update_fields.get("attendance_status", "Present")
                    update_fields["attendance_status"] = att_status
                    if "is_late" not in update_fields:
                        update_fields["is_late"] = att_status == "Late"
                    if "is_half_day" not in update_fields:
                        update_fields["is_half_day"] = att_status == "Half Day"
                    if "is_permission" not in update_fields:
                        update_fields["is_permission"] = att_status == "Permission"
            elif "attendance_status" in update_fields:
                att_status = update_fields["attendance_status"]
                if "is_late" not in update_fields:
                    update_fields["is_late"] = att_status == "Late"
                if "is_half_day" not in update_fields:
                    update_fields["is_half_day"] = att_status == "Half Day"
                if "is_permission" not in update_fields:
                    update_fields["is_permission"] = att_status == "Permission"

            if old_status == "Leave" and new_status in ("Present", "Half Day"):
                update_fields["leave_type_code"] = None
                emp_id = existing.get("employee_id")
                att_date = existing.get("date")
                if emp_id and att_date:
                    linked_leave = await leave_requests_collection.find_one(
                        {
                            "employee_id": emp_id,
                            "status": "Approved",
                            "start_date": {"$lte": att_date},
                            "end_date": {"$gte": att_date},
                            "is_deleted": {"$ne": True},
                        }
                    )
                    if linked_leave:
                        deduct = 0.5 if linked_leave.get("leave_duration_type") == "Half Day" else 1.0
                        new_total = max(0.0, float(linked_leave.get("total_days", 0)) - deduct)
                        leave_update: Dict[str, Any] = {
                            "total_days": new_total,
                            "updated_at": datetime.utcnow(),
                        }
                        if new_total <= 0:
                            leave_update["status"] = "Cancelled"
                            leave_update["notes"] = f"Marked {new_status} manually in attendance on {att_date}"
                        await leave_requests_collection.update_one(
                            {"_id": linked_leave["_id"]},
                            {"$set": leave_update},
                        )

            update_fields["edited_manually"] = True
            update_fields["updated_at"] = datetime.utcnow()
            update_fields["updated_by"] = updated_by

            await attendance_collection.update_one(
                {"_id": ObjectId(attendance_id)},
                {"$set": update_fields},
            )
            updated = await attendance_collection.find_one({"_id": ObjectId(attendance_id)})
            return normalize(updated), None
        except Exception as e:
            traceback.print_exc()
            return None, str(e)
