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
    pending_biometric_logs_collection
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
    async def get_dashboard_metrics(employee_id: Optional[str] = None) -> dict:
        try:
            today = (await get_company_now()).date()
            start_of_today = today.strftime("%Y-%m-%d")
            start_of_month = today.replace(day=1).strftime("%Y-%m-%d")
            start_of_year = today.replace(month=1, day=1).strftime("%Y-%m-%d")

            async def aggregate_stats(start_date: str, end_date: str = None):
                match_query = {"date": {"$gte": start_date}, "is_deleted": {"$ne": True}}
                if end_date:
                    match_query["date"]["$lte"] = end_date
                if employee_id:
                    match_query["employee_id"] = employee_id

                pipeline_status = [
                    {"$match": match_query},
                    {"$group": {"_id": "$status", "count": {"$sum": 1}}},
                ]
                pipeline_detail = [
                    {"$match": match_query},
                    {"$group": {"_id": "$attendance_status", "count": {"$sum": 1}}},
                ]

                status_cursor = await (await attendance_collection.aggregate(pipeline_status)).to_list(length=None) if hasattr(attendance_collection.aggregate(pipeline_status), "__await__") else await attendance_collection.aggregate(pipeline_status).to_list(length=None)
                detail_cursor = await (await attendance_collection.aggregate(pipeline_detail)).to_list(length=None) if hasattr(attendance_collection.aggregate(pipeline_detail), "__await__") else await attendance_collection.aggregate(pipeline_detail).to_list(length=None)

                present_total = 0
                absent = 0
                leave = 0
                holiday = 0

                for doc in status_cursor:
                    sk = str(doc["_id"] or "").lower()
                    count = doc["count"]
                    if sk == "present":
                        present_total = count
                    elif sk == "absent":
                        absent = count
                    elif sk == "leave":
                        leave = count
                    elif sk == "holiday":
                        holiday = count

                on_time = 0
                late = 0
                permission = 0
                half_day = 0

                for doc in detail_cursor:
                    sk = str(doc["_id"] or "").lower()
                    count = doc["count"]
                    if sk == "ontime":
                        on_time = count
                    elif sk == "late":
                        late = count
                    elif sk == "permission":
                        permission = count
                    elif sk == "half day":
                        half_day = count

                return {
                    "total_present": present_total,
                    "absent": absent,
                    "leave": leave,
                    "holiday": holiday,
                    "on_time": on_time,
                    "late": late,
                    "permission": permission,
                    "half_day": half_day,
                }

            today_stats = await aggregate_stats(start_of_today, start_of_today)
            month_stats = await aggregate_stats(start_of_month)
            year_stats = await aggregate_stats(start_of_year)

            return {"today": today_stats, "month": month_stats, "year": year_stats}
        except Exception as e:
            traceback.print_exc()
            return {}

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

            existing = await attendance_collection.find_one({
                "employee_id": target_emp_id,
                "date": attendance.date,
                "is_deleted": {"$ne": True}
            })

            attendance_data = attendance.dict()
            attendance_data["employee_id"] = target_emp_id
            attendance_data["is_deleted"] = False
            attendance_data["deleted_at"] = None
            attendance_data["updated_at"] = datetime.utcnow()

            # Shift calculation
            shift = None
            shift_id = emp.get("shift_id") if emp else None
            if shift_id and ObjectId.is_valid(shift_id):
                shift = await shifts_collection.find_one({"_id": ObjectId(shift_id), "is_deleted": {"$ne": True}})

            if not shift and emp and emp.get("department"):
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

            timezone_name = await get_company_timezone_name()
            tz = resolve_timezone(timezone_name)

            attendance_data["clock_in"] = to_utc_iso(attendance.clock_in, timezone_name)
            clock_in_dt = parse_to_utc_datetime(attendance_data["clock_in"], timezone_name)
            clock_in_local = clock_in_dt.astimezone(tz)
            clock_in_time = clock_in_local.time()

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
            mid_minutes = start_minutes + (end_minutes - start_minutes) // 2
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
                status = "Late"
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
                                "notes": f"Overrode {existing.get('status')} - Employee clocked in ({attendance_status})",
                                "updated_at": datetime.utcnow(),
                            }
                        }
                    )
                attendance_data["id"] = str(existing["_id"])
                res = {**existing, **attendance_data}
                if emp:
                    res["employee_details"] = get_employee_basic_details(emp)
                metrics = await AttendanceService.get_dashboard_metrics(employee_id=target_emp_id)
                return normalize(res), metrics, None

            attendance_data["created_at"] = datetime.utcnow()
            result = await attendance_collection.insert_one(attendance_data)
            attendance_data["id"] = str(result.inserted_id)
            if emp:
                attendance_data["employee_details"] = get_employee_basic_details(emp)

            metrics = await AttendanceService.get_dashboard_metrics(employee_id=target_emp_id)
            return normalize(attendance_data), metrics, None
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

                    if not shift and emp and emp.get("department"):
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

            metrics = await AttendanceService.get_dashboard_metrics(employee_id=target_emp_id)
            return res, metrics, None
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
    async def list(
        month: Optional[str] = None,
        employee_id: Optional[str] = None,
        status: Optional[str] = None,
        department: Optional[str] = None,
    ) -> Tuple[Optional[dict], Optional[str]]:
        try:
            # Determine start and end date based on month (format: YYYY-MM) or default to current month
            now = datetime.utcnow()
            if month:
                try:
                    dt = datetime.strptime(month, "%Y-%m")
                    start_date = dt.replace(day=1).strftime("%Y-%m-%d")
                    if dt.month == 12:
                        last_day = dt.replace(year=dt.year + 1, month=1, day=1) - timedelta(days=1)
                    else:
                        last_day = dt.replace(month=dt.month + 1, day=1) - timedelta(days=1)
                    end_date = last_day.strftime("%Y-%m-%d")
                except Exception:
                    start_date = now.replace(day=1).strftime("%Y-%m-%d")
                    if now.month == 12:
                        last_day = now.replace(year=now.year + 1, month=1, day=1) - timedelta(days=1)
                    else:
                        last_day = now.replace(month=now.month + 1, day=1) - timedelta(days=1)
                    end_date = last_day.strftime("%Y-%m-%d")
            else:
                start_date = now.replace(day=1).strftime("%Y-%m-%d")
                if now.month == 12:
                    last_day = now.replace(year=now.year + 1, month=1, day=1) - timedelta(days=1)
                else:
                    last_day = now.replace(month=now.month + 1, day=1) - timedelta(days=1)
                end_date = last_day.strftime("%Y-%m-%d")

            query = {
                "is_deleted": {"$ne": True},
                "date": {"$gte": start_date, "$lte": end_date}
            }

            if employee_id:
                emp = await employees_collection.find_one({
                    "$or": [
                        {"_id": ObjectId(employee_id) if ObjectId.is_valid(employee_id) else "000000000000000000000000"},
                        {"employee_no_id": employee_id},
                    ]
                })
                if emp:
                    emp_mongo_id = str(emp.get("_id"))
                    emp_bio_id = str(emp.get("employee_no_id"))
                    query["employee_id"] = {"$in": [emp_mongo_id, emp_bio_id]}
                else:
                    query["employee_id"] = employee_id

            if status:
                query["status"] = status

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
                query["employee_id"] = {"$in": dept_emp_ids}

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

            canonical_emp_id = emp_map[employee_id]["id"] if employee_id and employee_id in emp_map else employee_id
            metrics = await AttendanceService.get_dashboard_metrics(employee_id=canonical_emp_id)

            return {"data": result, "metrics": metrics}, None
        except Exception as e:
            traceback.print_exc()
            return None, str(e)

    @staticmethod
    async def get_employee_attendance(
        employee_id: str,
        month: Optional[str] = None
    ) -> Tuple[Optional[dict], Optional[str]]:
        try:
            return await AttendanceService.list(
                month=month, employee_id=employee_id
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

    @staticmethod
    async def bulk_sync_biometric_logs(logs: List[BiometricLogItem]) -> Tuple[Optional[dict], Optional[str]]:
        try:
            processed_count = 0
            errors = []
            sorted_logs = sorted(logs, key=lambda x: x.timestamp)
            tz_name = await get_company_timezone_name()
            tz = resolve_timezone(tz_name)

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

                    employee = await employees_collection.find_one({"biometric_id": bio_id_str, "is_deleted": {"$ne": True}})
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
                    attendance = await attendance_collection.find_one({"employee_id": employee_id, "date": date_str})

                    punch_val = str(log.punch).strip() if log.punch is not None else None
                    is_in_event = (punch_val == "0")
                    is_out_event = (punch_val == "1")

                    if not is_in_event and not is_out_event:
                        is_in_event = not attendance or not attendance.get("clock_in")
                        is_out_event = not is_in_event

                    if is_in_event:
                        if attendance and attendance.get("clock_in"):
                            continue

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

                        clock_in_time = log_time_local.time()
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
                        ci_min = clock_in_time.hour * 60 + clock_in_time.minute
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
                                            "clock_in": time_str,
                                            "device_type": "Biometric",
                                            "location": "At Office",
                                            "is_late": is_late,
                                            "notes": "Clocked in via Biometric while on Full Day Leave – balance preserved",
                                            "updated_at": datetime.utcnow(),
                                        }
                                    }
                                )
                            else:
                                await attendance_collection.update_one(
                                    {"_id": attendance["_id"]},
                                    {
                                        "$set": {
                                            "clock_in": time_str,
                                            "status": "Present",
                                            "attendance_status": attendance_status,
                                            "is_late": is_late,
                                            "is_permission": is_permission,
                                            "is_half_day": is_half_day,
                                            "leave_type_code": leave_type_code,
                                            "device_type": "Biometric",
                                            "location": "At Office",
                                            "updated_at": datetime.utcnow(),
                                        }
                                    }
                                )
                        else:
                            new_record = {
                                "employee_id": employee_id,
                                "date": date_str,
                                "clock_in": time_str,
                                "device_type": "Biometric",
                                "location": "At Office",
                                "status": "Present",
                                "attendance_status": attendance_status,
                                "is_late": is_late,
                                "is_permission": is_permission,
                                "is_half_day": is_half_day,
                                "leave_type_code": leave_type_code,
                                "is_deleted": False,
                                "deleted_at": None,
                                "created_at": datetime.utcnow(),
                            }
                            await attendance_collection.insert_one(new_record)

                        processed_count += 1

                    elif is_out_event:
                        if not attendance or not attendance.get("clock_in"):
                            continue

                        clock_in_time_dt = parse_to_utc_datetime(attendance["clock_in"], tz_name)
                        if log_time_utc > clock_in_time_dt:
                            should_update = True
                            if attendance.get("clock_out"):
                                current_clock_out = parse_to_utc_datetime(attendance["clock_out"], tz_name)
                                if log_time_utc <= current_clock_out:
                                    should_update = False

                            if should_update:
                                work_duration = log_time_utc - clock_in_time_dt
                                total_hours = round(work_duration.total_seconds() / 3600, 2)
                                await attendance_collection.update_one(
                                    {"_id": attendance["_id"]},
                                    {
                                        "$set": {
                                            "clock_out": time_str,
                                            "total_work_hours": total_hours,
                                            "device_type": "Biometric",
                                            "location": "At Office",
                                            "updated_at": datetime.utcnow(),
                                        }
                                    }
                                )
                                processed_count += 1
                except Exception as e:
                    errors.append(f"Error processing log for {log.user_id}: {str(e)}")
                    continue

            return {
                "processed": processed_count,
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
            today_str = datetime.now(ZoneInfo(tz_name)).strftime("%Y-%m-%d")

            existing = await attendance_collection.find_one({
                "employee_id": {"$in": valid_ids},
                "date": today_str,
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
            today_str = datetime.now(ZoneInfo(tz_name)).strftime("%Y-%m-%d")

            existing = await attendance_collection.find_one({
                "employee_id": {"$in": valid_ids},
                "date": today_str,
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

            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "Attendance Records"
            ws.views.sheetView[0].showGridLines = True

            # Styles definition (matching FleetGlide export sheets)
            title_font = Font(name="Calibri", size=14, bold=True, color="1E293B")
            meta_font = Font(name="Calibri", size=10, italic=True, color="64748B")
            header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
            header_fill = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")

            white_fill = PatternFill(start_color="FFFFFF", end_color="FFFFFF", fill_type="solid")
            zebra_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")
            cell_font = Font(name="Calibri", size=10, color="0F172A")

            thin_border = Border(
                left=Side(style="thin", color="E2E8F0"),
                right=Side(style="thin", color="E2E8F0"),
                top=Side(style="thin", color="E2E8F0"),
                bottom=Side(style="thin", color="E2E8F0"),
            )

            align_center = Alignment(horizontal="center", vertical="center")
            align_left = Alignment(horizontal="left", vertical="center")

            headers = [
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

            # Title & Metadata rows
            ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(headers))
            title_cell = ws.cell(row=1, column=1, value="Attendance Records Report")
            title_cell.font = title_font
            title_cell.alignment = align_left
            ws.row_dimensions[1].height = 24

            period_label = month or datetime.utcnow().strftime("%Y-%m")
            meta_text = f"Period: {period_label}  |  Generated: {datetime.utcnow().strftime('%Y-%m-%d %H:%M UTC')}  |  Total Records: {len(records)}"
            ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=len(headers))
            meta_cell = ws.cell(row=2, column=1, value=meta_text)
            meta_cell.font = meta_font
            meta_cell.alignment = align_left
            ws.row_dimensions[2].height = 18

            # Header row
            header_row_idx = 4
            ws.row_dimensions[header_row_idx].height = 24
            for col_idx, h in enumerate(headers, start=1):
                cell = ws.cell(row=header_row_idx, column=col_idx, value=h)
                cell.font = header_font
                cell.fill = header_fill
                cell.alignment = align_center
                cell.border = thin_border

            # Data rows
            for idx, item in enumerate(records):
                row_idx = header_row_idx + 1 + idx
                ws.row_dimensions[row_idx].height = 20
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
                    cell = ws.cell(row=row_idx, column=col_idx, value=val)
                    cell.font = cell_font
                    cell.fill = fill
                    cell.border = thin_border
                    cell.alignment = align_left if col_idx == 2 else align_center

            # Auto-adjust column widths
            for col_idx in range(1, len(headers) + 1):
                col_letter = get_column_letter(col_idx)
                max_len = len(headers[col_idx - 1])
                for r_idx in range(header_row_idx + 1, header_row_idx + 1 + len(records)):
                    val = ws.cell(row=r_idx, column=col_idx).value
                    if val is not None:
                        max_len = max(max_len, len(str(val)))
                ws.column_dimensions[col_letter].width = min(max_len + 4, 36)

            ws.freeze_panes = f"A{header_row_idx + 1}"

            output = io.BytesIO()
            wb.save(output)
            output.seek(0)
            return output, None
        except Exception as e:
            traceback.print_exc()
            return None, str(e)
