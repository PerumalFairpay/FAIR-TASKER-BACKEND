from dataclasses import dataclass
from datetime import datetime, timedelta, time as _time
from typing import Optional, Tuple
from bson import ObjectId

from app.database import shifts_collection, departments_collection, system_configurations_collection
from app.utils import resolve_timezone


def parse_hhmm(time_str: Optional[str], fallback: str = "09:00") -> _time:
    """Parse HH:MM or HH:MM:SS string into a datetime.time object."""
    if time_str:
        for fmt in ("%H:%M", "%H:%M:%S"):
            try:
                return datetime.strptime(str(time_str).strip(), fmt).time()
            except ValueError:
                pass
    return datetime.strptime(fallback, "%H:%M").time()


def is_overnight_shift(shift: Optional[dict], default_start: str = "09:00", default_end: str = "18:00") -> bool:
    """Return True if the shift crosses midnight or is explicitly flagged as a night shift."""
    if not shift:
        return False
    if shift.get("is_night_shift"):
        return True
    start_t = parse_hhmm(shift.get("start_time"), default_start)
    end_t = parse_hhmm(shift.get("end_time"), default_end)
    return end_t <= start_t


@dataclass
class ShiftTimeline:
    anchor_date: str
    is_night_shift: bool
    shift_start_dt: datetime
    shift_end_dt: datetime
    mid_shift_dt: datetime
    cutoff_end_dt: datetime
    shift_duration_hours: float
    max_shift_hours: float
    late_grace_minutes: int


async def resolve_employee_shift(employee: Optional[dict]) -> Tuple[Optional[dict], str, str, int]:
    """Resolve an employee's effective shift document, start/end times, and late grace minutes."""
    shift = None
    if employee:
        shift_id = employee.get("shift_id")
        if shift_id and ObjectId.is_valid(str(shift_id)):
            shift = await shifts_collection.find_one(
                {"_id": ObjectId(str(shift_id)), "is_deleted": {"$ne": True}}
            )

        if not shift and (employee.get("department_id") or employee.get("department")):
            dept = None
            if employee.get("department_id") and ObjectId.is_valid(str(employee.get("department_id"))):
                dept = await departments_collection.find_one(
                    {"_id": ObjectId(str(employee.get("department_id"))), "is_deleted": {"$ne": True}}
                )
            elif employee.get("department"):
                dept = await departments_collection.find_one(
                    {"name": employee.get("department"), "is_deleted": {"$ne": True}}
                )
            if dept and dept.get("default_shift_id") and ObjectId.is_valid(str(dept["default_shift_id"])):
                shift = await shifts_collection.find_one(
                    {"_id": ObjectId(str(dept["default_shift_id"])), "is_deleted": {"$ne": True}}
                )

    work_start_time = "09:00"
    work_end_time = "18:00"
    late_grace_period = 15

    if shift:
        work_start_time = shift.get("start_time", "09:00")
        work_end_time = shift.get("end_time", "18:00")
        late_grace_period = int(shift.get("late_threshold_minutes", 15) or 15)
    else:
        w_conf = await system_configurations_collection.find_one({"key": "work_start_time"})
        l_conf = await system_configurations_collection.find_one({"key": "late_grace_period_minutes"})
        if w_conf and w_conf.get("value"):
            work_start_time = str(w_conf["value"])
        if l_conf and l_conf.get("value") is not None:
            late_grace_period = int(l_conf["value"])

    return shift, work_start_time, work_end_time, late_grace_period


def build_shift_timeline(
    shift: Optional[dict],
    anchor_date_str: str,
    tz_name: str,
    default_start: str = "09:00",
    default_end: str = "18:00",
    default_grace: int = 15,
) -> ShiftTimeline:
    """Build a timezone-aware ShiftTimeline anchored to anchor_date_str (YYYY-MM-DD)."""
    tz = resolve_timezone(tz_name)
    anchor_d = datetime.strptime(anchor_date_str, "%Y-%m-%d").date()

    start_str = shift.get("start_time", default_start) if shift else default_start
    end_str = shift.get("end_time", default_end) if shift else default_end
    grace = int(shift.get("late_threshold_minutes", default_grace) or default_grace) if shift else default_grace

    start_t = parse_hhmm(start_str, default_start)
    end_t = parse_hhmm(end_str, default_end)
    overnight = is_overnight_shift(shift, default_start, default_end) or (end_t <= start_t)

    shift_start_dt = datetime.combine(anchor_d, start_t, tzinfo=tz)
    end_date = anchor_d + timedelta(days=1) if overnight else anchor_d
    shift_end_dt = datetime.combine(end_date, end_t, tzinfo=tz)
    if shift_end_dt <= shift_start_dt:
        shift_end_dt += timedelta(days=1)

    duration_seconds = (shift_end_dt - shift_start_dt).total_seconds()
    computed_hours = round(duration_seconds / 3600, 2)
    shift_duration_hours = (
        float(shift["shift_duration"])
        if shift and shift.get("shift_duration") is not None
        else computed_hours
    )

    mid_shift_dt = shift_start_dt + timedelta(seconds=duration_seconds / 2)

    # Midpoint between this shift's end and the next day's shift start
    next_shift_start_dt = shift_start_dt + timedelta(days=1)
    off_gap = max(timedelta(0), next_shift_start_dt - shift_end_dt)
    cutoff_end_dt = shift_end_dt + (off_gap / 2)

    max_shift_hours = max(15.0, shift_duration_hours + 6.0)

    return ShiftTimeline(
        anchor_date=anchor_date_str,
        is_night_shift=overnight,
        shift_start_dt=shift_start_dt,
        shift_end_dt=shift_end_dt,
        mid_shift_dt=mid_shift_dt,
        cutoff_end_dt=cutoff_end_dt,
        shift_duration_hours=shift_duration_hours,
        max_shift_hours=max_shift_hours,
        late_grace_minutes=grace,
    )


def resolve_punch_shift_date(
    shift: Optional[dict],
    punch_local_dt: datetime,
    tz_name: str,
    default_start: str = "09:00",
    default_end: str = "18:00",
    default_grace: int = 15,
) -> str:
    """
    Determine which shift date (YYYY-MM-DD) a local punch datetime belongs to.
    For overnight shifts, punches before yesterday's cutoff_end_dt belong to yesterday.
    """
    today_str = punch_local_dt.strftime("%Y-%m-%d")
    if not is_overnight_shift(shift, default_start, default_end):
        return today_str

    yesterday_str = (punch_local_dt.date() - timedelta(days=1)).strftime("%Y-%m-%d")
    yesterday_tl = build_shift_timeline(
        shift, yesterday_str, tz_name, default_start, default_end, default_grace
    )
    if punch_local_dt <= yesterday_tl.cutoff_end_dt:
        return yesterday_str
    return today_str


def anchor_time_to_shift(time_str: str, timeline: ShiftTimeline) -> datetime:
    """Anchor an HH:MM string onto the shift's local timeline (rolling past midnight if overnight)."""
    t = parse_hhmm(time_str)
    tz = timeline.shift_start_dt.tzinfo
    anchor_d = datetime.strptime(timeline.anchor_date, "%Y-%m-%d").date()
    dt = datetime.combine(anchor_d, t, tzinfo=tz)
    if timeline.is_night_shift and dt < timeline.shift_start_dt:
        dt += timedelta(days=1)
    return dt


def evaluate_shift_attendance(
    timeline: ShiftTimeline,
    clock_in_utc: Optional[datetime],
    clock_out_utc: Optional[datetime],
    approved_leave: Optional[dict],
    leave_type_code: Optional[str],
    tz_name: str,
) -> dict:
    """
    Evaluate late status, attendance_status, expected_hours, and overtime_hours
    using full timezone-aware datetimes on the ShiftTimeline.
    """
    tz = resolve_timezone(tz_name)
    leave_duration_type = approved_leave.get("leave_duration_type") if approved_leave else None
    half_day_session = approved_leave.get("half_day_session") if approved_leave else None

    effective_start_dt = timeline.shift_start_dt
    expected_hours = timeline.shift_duration_hours

    if leave_duration_type == "Half Day":
        expected_hours = round(timeline.shift_duration_hours / 2, 2)
        if half_day_session == "First Half":
            effective_start_dt = timeline.mid_shift_dt
    elif leave_duration_type == "Permission" and approved_leave:
        p_start_str = approved_leave.get("start_time")
        p_end_str = approved_leave.get("end_time")
        if p_start_str and p_end_str:
            perm_start_dt = anchor_time_to_shift(p_start_str, timeline)
            perm_end_dt = anchor_time_to_shift(p_end_str, timeline)
            if perm_end_dt <= perm_start_dt:
                perm_end_dt += timedelta(days=1)
            perm_hours = max(0.0, (perm_end_dt - perm_start_dt).total_seconds() / 3600)
            expected_hours = round(max(0.0, timeline.shift_duration_hours - perm_hours), 2)
            # Start-of-shift permission shifts the expected arrival time
            grace_delta = timedelta(minutes=timeline.late_grace_minutes)
            if perm_start_dt <= timeline.shift_start_dt + grace_delta:
                effective_start_dt = max(timeline.shift_start_dt, perm_end_dt)

    is_late = False
    if clock_in_utc is not None:
        clock_in_local = clock_in_utc.astimezone(tz)
        if clock_in_local > effective_start_dt + timedelta(minutes=timeline.late_grace_minutes):
            is_late = True

    is_permission = leave_duration_type == "Permission"
    is_half_day = leave_duration_type == "Half Day"

    if is_permission:
        attendance_status = "Permission"
    elif is_half_day:
        attendance_status = "Half Day"
    elif is_late:
        attendance_status = "Late"
    else:
        attendance_status = "Ontime"

    total_work_hours = 0.0
    overtime_hours = 0.0
    if clock_in_utc is not None and clock_out_utc is not None and clock_out_utc > clock_in_utc:
        total_work_hours = round((clock_out_utc - clock_in_utc).total_seconds() / 3600, 2)
        overtime_hours = round(max(0.0, total_work_hours - expected_hours), 2)

    return {
        "is_late": is_late,
        "is_permission": is_permission,
        "is_half_day": is_half_day,
        "leave_type_code": leave_type_code,
        "attendance_status": attendance_status,
        "expected_hours": expected_hours,
        "total_work_hours": total_work_hours,
        "overtime_hours": overtime_hours,
    }
