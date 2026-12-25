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
from app.helper.department_scope import filter_records_by_managed_departments
from app.helper.shift_helper import (
    resolve_employee_shift,
    build_shift_timeline,
    resolve_punch_shift_date,
    evaluate_shift_attendance,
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

            shift, default_start, default_end, default_grace = await resolve_employee_shift(emp)
            attendance_date = resolve_punch_shift_date(
                shift, clock_in_local, timezone_name, default_start, default_end, default_grace
            )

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

            timeline = build_shift_timeline(
                shift, attendance_date, timezone_name, default_start, default_end, default_grace
            )

            approved_leave = await leave_requests_collection.find_one({
                "employee_id": target_emp_id,
                "status": "Approved",
                "start_date": {"$lte": attendance_date},
                "end_date": {"$gte": attendance_date},
                "is_deleted": {"$ne": True}
            })

            leave_duration_type = approved_leave.get("leave_duration_type") if approved_leave else None

            leave_type_code = None
            if approved_leave and approved_leave.get("leave_type_id") and ObjectId.is_valid(approved_leave["leave_type_id"]):
                lt = await leave_types_collection.find_one({"_id": ObjectId(approved_leave["leave_type_id"])})
                if lt:
                    leave_type_code = lt.get("code")

            eval_res = evaluate_shift_attendance(
                timeline=timeline,
                clock_in_utc=clock_in_dt,
                clock_out_utc=None,
                approved_leave=approved_leave,
                leave_type_code=leave_type_code,
                tz_name=timezone_name,
            )

            is_late = eval_res["is_late"]
            is_permission = eval_res["is_permission"]
            is_half_day = eval_res["is_half_day"]
            status = "Present"
            attendance_status = eval_res["attendance_status"]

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
                    shift, default_start, default_end, default_grace = await resolve_employee_shift(emp)
                    record_date = existing.get("date") or date
                    timeline = build_shift_timeline(
                        shift, record_date, tz_name, default_start, default_end, default_grace
                    )

                    approved_leave = await leave_requests_collection.find_one({
                        "employee_id": target_emp_id,
                        "status": "Approved",
                        "start_date": {"$lte": record_date},
                        "end_date": {"$gte": record_date},
                        "is_deleted": {"$ne": True},
                    })

                    eval_res = evaluate_shift_attendance(
                        timeline=timeline,
                        clock_in_utc=start_dt,
                        clock_out_utc=end_dt,
                        approved_leave=approved_leave,
                        leave_type_code=existing.get("leave_type_code"),
                        tz_name=tz_name,
                    )

                    update_data["total_work_hours"] = eval_res["total_work_hours"]
                    overtime = eval_res["overtime_hours"]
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
                try:
                    prev_date = (datetime.strptime(target_date, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
                    _, _, prev_existing = await AttendanceService._resolve_employee_and_attendance(employee_id, prev_date)
                    if prev_existing and prev_existing.get("clock_in") and not prev_existing.get("clock_out"):
                        existing = prev_existing
                except Exception:
                    pass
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
        if s == "weekly off":
            return {"status": "Weekly Off"}
        return {"status": status.strip()}

    @staticmethod
    async def _resolve_scope_employees(
        employee_id: Optional[Any] = None,
        department: Optional[str] = None,
        work_mode: Optional[str] = None,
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
            if work_mode:
                scoped = [e for e in scoped if e.get("work_mode") == work_mode]

            candidate_ids = set(raw_ids) if not (department or work_mode) else set()
            for emp in scoped:
                candidate_ids.add(str(emp["id"]))
                if emp.get("employee_no_id"):
                    candidate_ids.add(str(emp["employee_no_id"]))

            active_count = len([e for e in scoped if e.get("status", "Active") != "Inactive"])
            return scoped, list(candidate_ids), emp_map, active_count

        if department or work_mode:
            scoped = list(emp_map.values())
            if department:
                scoped = [e for e in scoped if e.get("department") == department]
            if work_mode:
                scoped = [e for e in scoped if e.get("work_mode") == work_mode]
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
        weekly_off = 0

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
            elif primary == "Weekly Off":
                weekly_off += 1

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
            scheduled_today = max(0, total_employees - holiday - weekly_off)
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
            "weekly_off": weekly_off,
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
        work_mode: Optional[str] = None,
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
                work_mode=work_mode,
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

            if employee_id is None and (department or work_mode) and not candidate_ids:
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
                        "work_mode": work_mode,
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
                    "work_mode": work_mode,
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
        work_mode: Optional[str] = None,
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

            if work_mode and not employee_id:
                wm_emps = await employees_collection.find(
                    {"work_mode": work_mode, "is_deleted": {"$ne": True}},
                    {"_id": 1, "employee_no_id": 1}
                ).to_list(length=None)
                wm_emp_ids = []
                for we in wm_emps:
                    wm_emp_ids.append(str(we["_id"]))
                    if we.get("employee_no_id"):
                        wm_emp_ids.append(str(we["employee_no_id"]))
                conditions.append({"employee_id": {"$in": wm_emp_ids}})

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

                # Get shift stored on the attendance record
                shift = None
                shift_id = r_norm.get("shift_id")

                if shift_id and ObjectId.is_valid(str(shift_id)):
                    shift = await shifts_collection.find_one({
                        "_id": ObjectId(str(shift_id)),
                        "is_deleted": {"$ne": True}
                    })

                # If no attendance shift, check department default shift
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

        shift, default_start, default_end, default_grace = await resolve_employee_shift(employee)
        timeline = build_shift_timeline(
            shift, date_str, tz_name, default_start, default_end, default_grace
        )

        clock_in_dt, clock_in_str, _ = events[0]
        clock_out_dt: Optional[datetime] = None
        clock_out_str: Optional[str] = None
        biometric_breaks: List[dict] = []

        idx = 1
        while idx < len(events):
            ev_dt, ev_str, ev_dir = events[idx]
            if (ev_dt - clock_in_dt).total_seconds() / 3600 > timeline.max_shift_hours:
                break
            if ev_dir != "out":
                idx += 1
                continue
            if idx + 1 < len(events) and events[idx + 1][2] == "in":
                in_dt, in_str, _ = events[idx + 1]
                if (in_dt - clock_in_dt).total_seconds() / 3600 > timeline.max_shift_hours:
                    clock_out_dt = ev_dt
                    clock_out_str = ev_str
                    break
                duration_minutes = round((in_dt - ev_dt).total_seconds() / 60, 2)
                biometric_breaks.append({
                    "id": str(uuid.uuid5(
                        uuid.NAMESPACE_DNS,
                        f"{employee_id}:{date_str}:{ev_str}:{in_str}"
                    )),
                    "break_type": "Biometric Break",
                    "start_time": ev_str,
                    "end_time": in_str,
                    "duration_minutes": duration_minutes,
                    "source": "biometric",
                    "notes": "Auto-derived from biometric punch logs",
                })
                idx += 2
            else:
                clock_out_dt = ev_dt
                clock_out_str = ev_str
                idx += 1

        attendance = await attendance_collection.find_one(
            {"employee_id": employee_id, "date": date_str, "is_deleted": {"$ne": True}}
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

        approved_leave = await leave_requests_collection.find_one({
            "employee_id": employee_id,
            "status": "Approved",
            "start_date": {"$lte": date_str},
            "end_date": {"$gte": date_str},
            "is_deleted": {"$ne": True},
        })

        leave_duration_type = approved_leave.get("leave_duration_type") if approved_leave else None

        leave_type_code = None
        if approved_leave and approved_leave.get("leave_type_id") and ObjectId.is_valid(approved_leave["leave_type_id"]):
            lt = await leave_types_collection.find_one({"_id": ObjectId(approved_leave["leave_type_id"])})
            if lt:
                leave_type_code = lt.get("code")

        eval_res = evaluate_shift_attendance(
            timeline=timeline,
            clock_in_utc=clock_in_dt,
            clock_out_utc=clock_out_dt,
            approved_leave=approved_leave,
            leave_type_code=leave_type_code,
            tz_name=tz_name,
        )

        overtime = eval_res["overtime_hours"]
        existing_ot_status = (attendance or {}).get("ot_status")
        if overtime > 0:
            ot_status = existing_ot_status if existing_ot_status in ("Approved", "Rejected") else "Pending"
            approved_ot_hours = (attendance or {}).get("approved_overtime_hours", 0.0) if ot_status == "Approved" else 0.0
        else:
            ot_status = None
            approved_ot_hours = 0.0

        common_fields = {
            "clock_in": clock_in_str,
            "clock_out": clock_out_str,
            "total_work_hours": eval_res["total_work_hours"],
            "overtime_hours": overtime,
            "ot_status": ot_status,
            "approved_overtime_hours": approved_ot_hours,
            "breaks": merged_breaks,
            "total_break_hours": total_break_hours,
            "is_on_break": is_on_break,
            "device_type": "Biometric",
            "location": "At Office",
            "is_late": eval_res["is_late"],
            "updated_at": datetime.utcnow(),
        }

        is_permission = eval_res["is_permission"]
        is_half_day = eval_res["is_half_day"]
        attendance_status = eval_res["attendance_status"]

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
            shift_cache: Dict[str, Tuple[Optional[dict], str, str, int]] = {}

            for log in sorted_logs:
                try:
                    try:
                        log_time_utc = parse_to_utc_datetime(log.timestamp, tz_name)
                    except Exception:
                        continue

                    log_time_local = log_time_utc.astimezone(tz)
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
                    if employee_id not in shift_cache:
                        shift_cache[employee_id] = await resolve_employee_shift(employee)
                    shift, default_start, default_end, default_grace = shift_cache[employee_id]

                    date_str = resolve_punch_shift_date(
                        shift, log_time_local, tz_name, default_start, default_end, default_grace
                    )

                    await biometric_logs_collection.update_one(
                        {
                            "biometric_id": bio_id_str,
                            "timestamp_utc": time_str,
                            "punch": punch_val,
                        },
                        {
                            "$set": {"date": date_str},
                            "$setOnInsert": {
                                "employee_id": employee_id,
                                "biometric_id": bio_id_str,
                                "timestamp": log.timestamp,
                                "timestamp_utc": time_str,
                                "punch": punch_val,
                                "status": log.status,
                                "created_at": datetime.utcnow(),
                            },
                        },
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
        work_mode: Optional[str] = None,
        search: Optional[str] = None,
        current_user: Optional[dict] = None,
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
                work_mode=work_mode,
            )
            if error:
                return None, error

            records: List[Dict[str, Any]] = (result or {}).get("data", [])

            if current_user is not None:
                records = await filter_records_by_managed_departments(current_user, records)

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

            from openpyxl.comments import Comment
            from openpyxl.chart import BarChart, Reference

            month_name = range_start.strftime("%B")
            period_title = f"{month_name.upper()} {range_start.year}"
            working_days = sum(1 for d in all_dates if d.weekday() != 6)

            def _status_marker(item: Optional[Dict[str, Any]]) -> Tuple[str, str, Optional[str]]:
                """Returns (code, font_color_hex, optional_fill_hex)."""
                if not item:
                    return ("", "64748B", None)

                primary = str(item.get("status") or "").strip()
                sub = str(item.get("attendance_status") or "").strip()

                if primary == "Present":
                    if sub == "Half Day" or item.get("is_half_day"):
                        return ("HD", "7030A0", "EFE6F7")
                    return ("P", "00B050", "E8F6EE")
                if primary == "Late":
                    return ("P", "00B050", "E8F6EE")
                if primary in ("Half-Day", "Half Day"):
                    return ("HD", "7030A0", "EFE6F7")
                if primary == "Absent":
                    return ("A", "FF0000", "FDE4E4")
                if primary in ("Leave", "On Leave"):
                    if sub == "Half Day":
                        return ("HD", "7030A0", "EFE6F7")
                    return ("L", "BF9000", "FFFBEB")
                if primary == "Weekly Off":
                    return ("WO", "FF8C00", "FFF1E0")
                if primary == "Holiday":
                    return ("H", "0070C0", "E3EEF9")
                return ("", "64748B", None)

            # Pre-compute per-employee stats and daily totals
            emp_rows: List[Dict[str, Any]] = []
            present_per_day = [0] * len(all_dates)
            absent_per_day = [0] * len(all_dates)

            for emp in employees_sorted:
                counts = {
                    "present": 0,
                    "absent": 0,
                    "leave": 0,
                    "half_day": 0,
                    "weekly_off": 0,
                    "holiday": 0,
                    "not_marked": 0,
                }
                day_cells: List[Tuple[str, str, Optional[str], Optional[str]]] = []
                for idx_d, d in enumerate(all_dates):
                    rec = emp["by_date"].get(d.strftime("%Y-%m-%d"))
                    code, color_hex, fill_hex = _status_marker(rec)
                    note = (rec.get("notes") or "").strip() if rec else None
                    day_cells.append((code, color_hex, fill_hex, note))

                    if code == "P":
                        counts["present"] += 1
                        present_per_day[idx_d] += 1
                    elif code == "A":
                        counts["absent"] += 1
                        absent_per_day[idx_d] += 1
                    elif code == "L":
                        counts["leave"] += 1
                    elif code == "HD":
                        counts["half_day"] += 1
                    elif code == "WO":
                        counts["weekly_off"] += 1
                    elif code == "H":
                        counts["holiday"] += 1
                    else:
                        counts["not_marked"] += 1

                days_paid = (
                    counts["present"]
                    + 0.5 * counts["half_day"]
                    + counts["weekly_off"]
                    + counts["holiday"]
                )
                att_den = counts["present"] + counts["absent"] + counts["leave"] + counts["half_day"]
                att_pct = ((counts["present"] + 0.5 * counts["half_day"]) / att_den) if att_den > 0 else 0.0
                emp_rows.append({
                    "name": emp["name"],
                    "counts": counts,
                    "days_paid": days_paid,
                    "att_pct": att_pct,
                    "day_cells": day_cells,
                })

            total_present = sum(r["counts"]["present"] for r in emp_rows)
            total_absent = sum(r["counts"]["absent"] for r in emp_rows)
            total_leave = sum(r["counts"]["leave"] for r in emp_rows)
            total_half_day = sum(r["counts"]["half_day"] for r in emp_rows)
            total_weekly_off = sum(r["counts"]["weekly_off"] for r in emp_rows)
            total_holiday = sum(r["counts"]["holiday"] for r in emp_rows)
            total_not_marked = sum(r["counts"]["not_marked"] for r in emp_rows)
            total_days_paid = sum(r["days_paid"] for r in emp_rows)
            total_att_den = total_present + total_absent + total_leave + total_half_day
            avg_att_pct = ((total_present + 0.5 * total_half_day) / total_att_den) if total_att_den > 0 else 0.0
            below_75_count = sum(1 for r in emp_rows if r["att_pct"] < 0.75)

            wb = openpyxl.Workbook()

            # Shared styles
            navy_fill = PatternFill(start_color="1F3864", end_color="1F3864", fill_type="solid")
            blue_fill = PatternFill(start_color="2F5496", end_color="2F5496", fill_type="solid")
            white_fill = PatternFill(start_color="FFFFFF", end_color="FFFFFF", fill_type="solid")
            zebra_fill = PatternFill(start_color="F5F7FB", end_color="F5F7FB", fill_type="solid")
            thin_border = Border(
                left=Side(style="thin", color="D9E1F2"),
                right=Side(style="thin", color="D9E1F2"),
                top=Side(style="thin", color="D9E1F2"),
                bottom=Side(style="thin", color="D9E1F2"),
            )
            align_center = Alignment(horizontal="center", vertical="center", wrap_text=True)
            align_left = Alignment(horizontal="left", vertical="center", wrap_text=True)

            # -----------------------------------------------------------------
            # Sheet 1: <Month> Summary
            # -----------------------------------------------------------------
            ws_sum = wb.active
            ws_sum.title = f"{month_name} Summary"[:31]
            ws_sum.views.sheetView[0].showGridLines = True

            ws_sum.merge_cells("A1:J1")
            c1 = ws_sum.cell(row=1, column=1, value="FAIRPAY TECH WORKS INDIA PVT LTD")
            c1.font = Font(name="Calibri", size=14, bold=True, color="FFFFFF")
            c1.fill = navy_fill
            c1.alignment = align_center
            ws_sum.row_dimensions[1].height = 26

            ws_sum.merge_cells("A2:J2")
            c2 = ws_sum.cell(row=2, column=1, value=f"{period_title}  •  ATTENDANCE SUMMARY")
            c2.font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
            c2.fill = blue_fill
            c2.alignment = align_center
            ws_sum.row_dimensions[2].height = 20
            ws_sum.row_dimensions[3].height = 8

            kpis = [
                ("A", "B", "EMPLOYEES", len(emp_rows), "E9EEF7", "1F3864", "0"),
                ("C", "D", "WORKING DAYS", working_days, "E9EEF7", "1F3864", "0"),
                ("E", "F", "AVG ATTENDANCE", avg_att_pct, "E8F6EE", "00B050", "0.0%"),
                ("G", "H", "ABSENT DAYS", total_absent, "FDE4E4", "FF0000", "0"),
                ("I", "J", "BELOW 75%", below_75_count, "FFF1E0", "FF8C00", "0"),
            ]
            ws_sum.row_dimensions[4].height = 18
            ws_sum.row_dimensions[5].height = 24
            for c_start, c_end, label, val, bg_hex, fg_hex, num_fmt in kpis:
                ws_sum.merge_cells(f"{c_start}4:{c_end}4")
                ws_sum.merge_cells(f"{c_start}5:{c_end}5")
                lbl_cell = ws_sum[f"{c_start}4"]
                lbl_cell.value = label
                lbl_cell.font = Font(name="Calibri", size=9, bold=True, color="475569")
                lbl_cell.fill = PatternFill(start_color=bg_hex, end_color=bg_hex, fill_type="solid")
                lbl_cell.alignment = align_center

                val_cell = ws_sum[f"{c_start}5"]
                val_cell.value = val
                val_cell.font = Font(name="Calibri", size=13, bold=True, color=fg_hex)
                val_cell.fill = PatternFill(start_color=bg_hex, end_color=bg_hex, fill_type="solid")
                val_cell.alignment = align_center
                val_cell.number_format = num_fmt

            sum_headers = [
                ("S.NO", "1F3864"),
                ("EMPLOYEE NAME", "1F3864"),
                ("PRESENT", "00B050"),
                ("ABSENT", "FF0000"),
                ("LEAVE", "BF9000"),
                ("HALF DAY", "7030A0"),
                ("WEEKLY OFF", "FF8C00"),
                ("HOLIDAY", "0070C0"),
                ("DAYS PAID*", "1F3864"),
                ("ATTENDANCE %", "1F3864"),
            ]
            ws_sum.row_dimensions[6].height = 24
            for col_idx, (h_text, h_bg) in enumerate(sum_headers, start=1):
                h_cell = ws_sum.cell(row=6, column=col_idx, value=h_text)
                h_cell.font = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
                h_cell.fill = PatternFill(start_color=h_bg, end_color=h_bg, fill_type="solid")
                h_cell.alignment = align_center
                h_cell.border = thin_border

            for idx, r in enumerate(emp_rows, start=1):
                row_idx = 6 + idx
                ws_sum.row_dimensions[row_idx].height = 20
                row_fill = white_fill if idx % 2 == 1 else zebra_fill
                c = r["counts"]
                vals = [
                    idx,
                    r["name"],
                    c["present"],
                    c["absent"],
                    c["leave"],
                    c["half_day"],
                    c["weekly_off"],
                    c["holiday"],
                    r["days_paid"],
                    r["att_pct"],
                ]
                for col_idx, val in enumerate(vals, start=1):
                    cell = ws_sum.cell(row=row_idx, column=col_idx, value=val)
                    cell.font = Font(name="Calibri", size=10, bold=(col_idx == 2), color="0F172A")
                    cell.fill = row_fill
                    cell.border = thin_border
                    cell.alignment = align_left if col_idx == 2 else align_center
                    if col_idx == 9:
                        cell.number_format = "0.0"
                    elif col_idx == 10:
                        cell.number_format = "0.0%"

            total_row_idx = 7 + len(emp_rows)
            ws_sum.row_dimensions[total_row_idx].height = 22
            total_vals = [
                "",
                "TOTAL",
                total_present,
                total_absent,
                total_leave,
                total_half_day,
                total_weekly_off,
                total_holiday,
                total_days_paid,
                avg_att_pct,
            ]
            for col_idx, val in enumerate(total_vals, start=1):
                cell = ws_sum.cell(row=total_row_idx, column=col_idx, value=val)
                if col_idx >= 2:
                    cell.font = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
                    cell.fill = navy_fill
                cell.border = thin_border
                cell.alignment = align_left if col_idx == 2 else align_center
                if col_idx == 9:
                    cell.number_format = "0.0"
                elif col_idx == 10:
                    cell.number_format = "0.0%"

            footer_codes_fill = PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid")
            footer_note_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")

            codes_row = total_row_idx + 2
            ws_sum.row_dimensions[codes_row].height = 20
            ws_sum.merge_cells(start_row=codes_row, start_column=1, end_row=codes_row, end_column=10)
            c_codes = ws_sum.cell(
                row=codes_row,
                column=1,
                value="CODES:   P = Present   •   A = Absent   •   L = Leave   •   HD = Half Day   •   WO = Weekly Off   •   H = Holiday   •   Blank = Not marked",
            )
            c_codes.font = Font(name="Calibri", size=9, bold=True, color="1E293B")
            c_codes.fill = footer_codes_fill
            c_codes.alignment = align_left

            note_row = total_row_idx + 3
            ws_sum.row_dimensions[note_row].height = 18
            ws_sum.merge_cells(start_row=note_row, start_column=1, end_row=note_row, end_column=10)
            c_note = ws_sum.cell(
                row=note_row,
                column=1,
                value="* Days Paid = Present + ½ × Half Day + Weekly Off + Holiday (Leave not included — adjust if leave is paid).",
            )
            c_note.font = Font(name="Calibri", size=9, italic=True, color="475569")
            c_note.fill = footer_note_fill
            c_note.alignment = align_left

            sum_widths = [8, 28, 12, 12, 12, 12, 13, 12, 13, 15]
            for col_idx, w in enumerate(sum_widths, start=1):
                ws_sum.column_dimensions[get_column_letter(col_idx)].width = w
            ws_sum.freeze_panes = "C7"

            if emp_rows:
                chart = BarChart()
                chart.type = "bar"
                chart.style = 2
                chart.title = "ATTENDANCE % BY EMPLOYEE"
                chart.legend = None
                chart.gapWidth = 60
                chart.x_axis.scaling.orientation = "maxMin"
                chart.y_axis.scaling.min = 0
                chart.y_axis.scaling.max = 1.0
                chart.y_axis.number_format = "0%"
                chart.x_axis.delete = False
                chart.y_axis.delete = False
                data_ref = Reference(ws_sum, min_col=10, min_row=6, max_row=6 + len(emp_rows))
                cats_ref = Reference(ws_sum, min_col=2, min_row=7, max_row=6 + len(emp_rows))
                chart.add_data(data_ref, titles_from_data=True)
                chart.set_categories(cats_ref)
                if chart.series:
                    chart.series[0].graphicalProperties.solidFill = "2F5496"
                chart.width = 24
                chart.height = max(9, len(emp_rows) * 0.7 + 3)
                ws_sum.add_chart(chart, "L4")

            # -----------------------------------------------------------------
            # Sheet 2: <Month Year> Attendance Register
            # -----------------------------------------------------------------
            ws_reg = wb.create_sheet(title=f"{month_name} {range_start.year}"[:31])
            ws_reg.views.sheetView[0].showGridLines = True

            reg_summary_headers = [
                ("PRESENT", "00B050"),
                ("ABSENT", "FF0000"),
                ("LEAVE", "BF9000"),
                ("HALF DAY", "7030A0"),
                ("WEEKLY OFF", "FF8C00"),
                ("HOLIDAY", "0070C0"),
                ("NOT MARKED", "64748B"),
                ("ATTENDANCE %", "1F3864"),
            ]
            date_start_col = 3
            reg_sum_start_col = date_start_col + len(all_dates)
            reg_total_cols = 2 + len(all_dates) + len(reg_summary_headers)

            ws_reg.merge_cells(start_row=1, start_column=1, end_row=1, end_column=reg_total_cols)
            r1 = ws_reg.cell(row=1, column=1, value="FAIRPAY TECH WORKS INDIA PVT LTD")
            r1.font = Font(name="Calibri", size=14, bold=True, color="FFFFFF")
            r1.fill = navy_fill
            r1.alignment = align_center
            ws_reg.row_dimensions[1].height = 26

            ws_reg.merge_cells(start_row=2, start_column=1, end_row=2, end_column=reg_total_cols)
            r2 = ws_reg.cell(
                row=2,
                column=1,
                value=f"{period_title}  ATTENDANCE REGISTER     •     EMPLOYEES: {len(emp_rows)}     •     WORKING DAYS (MON–SAT): {working_days}",
            )
            r2.font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
            r2.fill = blue_fill
            r2.alignment = align_center
            ws_reg.row_dimensions[2].height = 20
            ws_reg.row_dimensions[3].height = 8

            ws_reg.row_dimensions[4].height = 20
            ws_reg.row_dimensions[5].height = 18

            for fixed_col, fixed_label in [(1, "S.NO"), (2, "EMPLOYEE NAME")]:
                ws_reg.merge_cells(start_row=4, start_column=fixed_col, end_row=5, end_column=fixed_col)
                fc = ws_reg.cell(row=4, column=fixed_col, value=fixed_label)
                fc.font = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
                fc.fill = navy_fill
                fc.alignment = align_center
                fc.border = thin_border
                ws_reg.cell(row=5, column=fixed_col).border = thin_border

            sun_top_fill = PatternFill(start_color="FF8C00", end_color="FF8C00", fill_type="solid")
            sun_sub_fill = PatternFill(start_color="FFC27A", end_color="FFC27A", fill_type="solid")
            wk_sub_fill = PatternFill(start_color="8EA9DB", end_color="8EA9DB", fill_type="solid")

            for offset, d in enumerate(all_dates):
                col_idx = date_start_col + offset
                is_sun = d.weekday() == 6
                d_cell = ws_reg.cell(row=4, column=col_idx, value=d.strftime("%d"))
                d_cell.font = Font(name="Calibri", size=9, bold=True, color="FFFFFF")
                d_cell.fill = sun_top_fill if is_sun else blue_fill
                d_cell.alignment = align_center
                d_cell.border = thin_border

                w_cell = ws_reg.cell(row=5, column=col_idx, value=d.strftime("%a").upper())
                w_cell.font = Font(name="Calibri", size=8, bold=True, color="0F172A" if is_sun else "FFFFFF")
                w_cell.fill = sun_sub_fill if is_sun else wk_sub_fill
                w_cell.alignment = align_center
                w_cell.border = thin_border

            for s_idx, (s_title, s_bg) in enumerate(reg_summary_headers):
                col_idx = reg_sum_start_col + s_idx
                ws_reg.merge_cells(start_row=4, start_column=col_idx, end_row=5, end_column=col_idx)
                sc = ws_reg.cell(row=4, column=col_idx, value=s_title)
                sc.font = Font(name="Calibri", size=9, bold=True, color="FFFFFF")
                sc.fill = PatternFill(start_color=s_bg, end_color=s_bg, fill_type="solid")
                sc.alignment = align_center
                sc.border = thin_border
                ws_reg.cell(row=5, column=col_idx).border = thin_border

            for idx, r in enumerate(emp_rows, start=1):
                row_idx = 5 + idx
                ws_reg.row_dimensions[row_idx].height = 20
                row_fill = white_fill if idx % 2 == 1 else zebra_fill

                sno_c = ws_reg.cell(row=row_idx, column=1, value=idx)
                sno_c.font = Font(name="Calibri", size=10, color="0F172A")
                sno_c.fill = row_fill
                sno_c.alignment = align_center
                sno_c.border = thin_border

                name_c = ws_reg.cell(row=row_idx, column=2, value=r["name"])
                name_c.font = Font(name="Calibri", size=10, bold=True, color="0F172A")
                name_c.fill = row_fill
                name_c.alignment = align_left
                name_c.border = thin_border

                for offset, (code, color_hex, fill_hex, note) in enumerate(r["day_cells"]):
                    col_idx = date_start_col + offset
                    dc = ws_reg.cell(row=row_idx, column=col_idx, value=code)
                    dc.font = Font(name="Calibri", size=9, bold=bool(code), color=color_hex)
                    dc.fill = PatternFill(start_color=fill_hex, end_color=fill_hex, fill_type="solid") if fill_hex else row_fill
                    dc.alignment = align_center
                    dc.border = thin_border
                    if code == "H" and note:
                        dc.comment = Comment(f"Holiday: {note}", "FairPAY")

                c = r["counts"]
                reg_sum_vals = [
                    c["present"],
                    c["absent"],
                    c["leave"],
                    c["half_day"],
                    c["weekly_off"],
                    c["holiday"],
                    c["not_marked"],
                    r["att_pct"],
                ]
                for s_idx, val in enumerate(reg_sum_vals):
                    col_idx = reg_sum_start_col + s_idx
                    sc = ws_reg.cell(row=row_idx, column=col_idx, value=val)
                    sc.font = Font(name="Calibri", size=10, color="0F172A")
                    sc.fill = row_fill
                    sc.alignment = align_center
                    sc.border = thin_border
                    if s_idx == len(reg_sum_vals) - 1:
                        sc.number_format = "0.0%"

            m_total_row = 6 + len(emp_rows)
            ws_reg.row_dimensions[m_total_row].height = 22
            mt_lbl = ws_reg.cell(row=m_total_row, column=2, value="MONTHLY TOTAL")
            mt_lbl.font = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
            mt_lbl.fill = navy_fill
            mt_lbl.alignment = align_left
            mt_lbl.border = thin_border

            reg_total_vals = [
                total_present,
                total_absent,
                total_leave,
                total_half_day,
                total_weekly_off,
                total_holiday,
                total_not_marked,
                avg_att_pct,
            ]
            for s_idx, val in enumerate(reg_total_vals):
                col_idx = reg_sum_start_col + s_idx
                sc = ws_reg.cell(row=m_total_row, column=col_idx, value=val)
                sc.font = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
                sc.fill = navy_fill
                sc.alignment = align_center
                sc.border = thin_border
                if s_idx == len(reg_total_vals) - 1:
                    sc.number_format = "0.0%"

            for row_offset, label, per_day_vals, row_bg, row_fg in [
                (2, "PRESENT PER DAY", present_per_day, "E8F6EE", "00B050"),
                (3, "ABSENT PER DAY", absent_per_day, "FDE4E4", "FF0000"),
            ]:
                r_idx = m_total_row + row_offset
                ws_reg.row_dimensions[r_idx].height = 19
                row_fill = PatternFill(start_color=row_bg, end_color=row_bg, fill_type="solid")
                lbl_c = ws_reg.cell(row=r_idx, column=2, value=label)
                lbl_c.font = Font(name="Calibri", size=9, bold=True, color=row_fg)
                lbl_c.fill = row_fill
                lbl_c.alignment = align_left
                lbl_c.border = thin_border
                for offset, val in enumerate(per_day_vals):
                    dc = ws_reg.cell(row=r_idx, column=date_start_col + offset, value=val)
                    dc.font = Font(name="Calibri", size=9, bold=True, color=row_fg if val else "94A3B8")
                    dc.fill = row_fill
                    dc.alignment = align_center
                    dc.border = thin_border

            reg_codes_row = m_total_row + 5
            ws_reg.row_dimensions[reg_codes_row].height = 20
            ws_reg.merge_cells(start_row=reg_codes_row, start_column=1, end_row=reg_codes_row, end_column=reg_total_cols)
            rc = ws_reg.cell(
                row=reg_codes_row,
                column=1,
                value="CODES:   P = Present   •   A = Absent   •   L = Leave   •   HD = Half Day   •   WO = Weekly Off   •   H = Holiday   •   Blank = Not marked",
            )
            rc.font = Font(name="Calibri", size=9, bold=True, color="1E293B")
            rc.fill = footer_codes_fill
            rc.alignment = align_left

            reg_note_row = m_total_row + 6
            ws_reg.row_dimensions[reg_note_row].height = 18
            ws_reg.merge_cells(start_row=reg_note_row, start_column=1, end_row=reg_note_row, end_column=reg_total_cols)
            rn = ws_reg.cell(
                row=reg_note_row,
                column=1,
                value="Attendance % = (Present + ½ × Half Day) ÷ (Present + Absent + Leave + Half Day).",
            )
            rn.font = Font(name="Calibri", size=9, italic=True, color="475569")
            rn.fill = footer_note_fill
            rn.alignment = align_left

            ws_reg.column_dimensions["A"].width = 7
            ws_reg.column_dimensions["B"].width = 28
            for offset in range(len(all_dates)):
                ws_reg.column_dimensions[get_column_letter(date_start_col + offset)].width = 5
            for s_idx in range(len(reg_summary_headers)):
                ws_reg.column_dimensions[get_column_letter(reg_sum_start_col + s_idx)].width = 13
            ws_reg.freeze_panes = "C6"

            # -----------------------------------------------------------------
            # Sheet 3: Attendance Records (detailed row-by-row log)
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

            ws_records.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(rec_headers))
            rec_title = ws_records.cell(row=1, column=1, value="FAIRPAY TECH WORKS INDIA PVT LTD")
            rec_title.font = Font(name="Calibri", size=14, bold=True, color="FFFFFF")
            rec_title.fill = navy_fill
            rec_title.alignment = align_center
            ws_records.row_dimensions[1].height = 26

            ws_records.merge_cells(start_row=2, start_column=1, end_row=2, end_column=len(rec_headers))
            rec_meta = ws_records.cell(
                row=2,
                column=1,
                value=f"{period_title}  •  ATTENDANCE RECORDS  •  TOTAL RECORDS: {len(records)}",
            )
            rec_meta.font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
            rec_meta.fill = blue_fill
            rec_meta.alignment = align_center
            ws_records.row_dimensions[2].height = 20
            ws_records.row_dimensions[3].height = 8

            rec_header_row = 4
            ws_records.row_dimensions[rec_header_row].height = 26
            for col_idx, h_text in enumerate(rec_headers, start=1):
                cell = ws_records.cell(row=rec_header_row, column=col_idx, value=h_text)
                cell.font = rec_header_font
                cell.fill = navy_fill
                cell.alignment = align_center
                cell.border = thin_border

            for idx, item in enumerate(records, start=1):
                row_idx = rec_header_row + idx
                ws_records.row_dimensions[row_idx].height = 20
                fill = white_fill if idx % 2 == 1 else zebra_fill
                emp = item.get("employee_details") or {}
                work_hours = item.get("total_work_hours")
                ot_hours = item.get("overtime_hours") or 0
                breaks = item.get("breaks") or []
                total_break_mins = round(sum(b.get("duration_minutes") or 0 for b in breaks), 1)

                row_values = [
                    item.get("date") or "-",
                    emp.get("name") or "Employee",
                    emp.get("employee_no_id") or "-",
                    _fmt_time(item.get("clock_in")),
                    _fmt_time(item.get("clock_out")),
                    f"{work_hours} hrs" if work_hours is not None else "-",
                    total_break_mins if total_break_mins else 0,
                    f"{ot_hours} hrs" if ot_hours else "-",
                    item.get("ot_status") or item.get("overtime_status") or "-",
                    item.get("status") or "-",
                    item.get("device_type") or "Web",
                ]

                for col_idx, val in enumerate(row_values, start=1):
                    cell = ws_records.cell(row=row_idx, column=col_idx, value=val)
                    cell.font = rec_cell_font
                    cell.fill = fill
                    cell.border = thin_border
                    cell.alignment = align_left if col_idx == 2 else align_center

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
            elif new_status in ("Holiday", "Weekly Off"):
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
