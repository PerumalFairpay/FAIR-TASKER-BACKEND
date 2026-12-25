import logging
from datetime import datetime, time, timedelta
from typing import Any, Dict, List, Optional, Set
from zoneinfo import ZoneInfo

from app.core import config
from app.database import (
    attendance_collection,
    employees_collection,
    holidays_collection,
    leave_requests_collection,
    notification_logs_collection,
    shifts_collection,
)
from app.services.push_notification_service import PushNotificationService

logger = logging.getLogger("attendance_reminder_service")


def _parse_hhmm(value: Optional[str]) -> Optional[time]:
    """Parse 'HH:MM' or 'HH:MM:SS' into a datetime.time object."""
    if not value or not isinstance(value, str):
        return None
    parts = value.strip().split(":")
    try:
        hour = int(parts[0])
        minute = int(parts[1]) if len(parts) > 1 else 0
        return time(hour=hour, minute=minute)
    except (ValueError, IndexError):
        return None


class AttendanceReminderService:
    """
    Smart attendance & shift reminder service.
    Evaluates active employees against their assigned shifts, holidays, leaves,
    and today's attendance records, then dispatches deduplicated push notifications.
    """

    @classmethod
    async def _already_sent_today(cls, reminder_type: str, user_id: str, today_str: str) -> bool:
        """Check MongoDB notification logs to avoid sending duplicate reminders on the same day."""
        existing = await notification_logs_collection.find_one(
            {
                "data_payload": {"$regex": f'"reminder_key": "{reminder_type}:{user_id}:{today_str}"'},
                "status": {"$in": ["sent", "mock_sent"]},
            }
        )
        return existing is not None

    @classmethod
    async def _dispatch_reminder(
        cls,
        reminder_type: str,
        user_id: str,
        today_str: str,
        title: str,
        body: str,
        route: str = "/attendance",
    ) -> bool:
        if await cls._already_sent_today(reminder_type, user_id, today_str):
            return False

        result = await PushNotificationService.send_to_users(
            user_ids=[user_id],
            title=title,
            body=body,
            data={
                "type": reminder_type,
                "route": route,
                "date": today_str,
                "reminder_key": f"{reminder_type}:{user_id}:{today_str}",
            },
        )
        return result.success

    @classmethod
    async def run_reminders(cls) -> Dict[str, Any]:
        """Run all attendance & shift reminder checks for the current time."""
        if not config.ATTENDANCE_REMINDERS_ENABLED:
            logger.debug("Attendance reminders are disabled via config.")
            return {"enabled": False, "checkin_reminders": 0, "late_alerts": 0, "checkout_reminders": 0}

        tz = ZoneInfo(config.ATTENDANCE_REMINDER_TIMEZONE)
        now = datetime.now(tz)
        today_str = now.strftime("%Y-%m-%d")
        weekday_name = now.strftime("%A").lower()

        # 1. Skip company holidays
        holiday = await holidays_collection.find_one({"date": today_str, "is_deleted": {"$ne": True}})
        if holiday:
            logger.info(f"Skipping attendance reminders on holiday: {today_str}")
            return {"enabled": True, "skipped": "holiday", "checkin_reminders": 0, "late_alerts": 0, "checkout_reminders": 0}

        # 2. Load shifts into a lookup map
        shifts = await shifts_collection.find({"is_deleted": {"$ne": True}}).to_list(length=None)
        shift_map: Dict[str, Dict[str, Any]] = {str(s["_id"]): s for s in shifts}

        # 3. Load today's attendance records keyed by employee_id / user_id
        attendance_docs = await attendance_collection.find({"date": today_str}).to_list(length=None)
        attendance_by_emp: Dict[str, Dict[str, Any]] = {}
        for doc in attendance_docs:
            emp_key = str(doc.get("employee_id") or doc.get("user_id") or "")
            if emp_key:
                attendance_by_emp[emp_key] = doc

        # 4. Load approved full-day leaves covering today
        approved_leaves = await leave_requests_collection.find(
            {
                "status": {"$in": ["approved", "Approved"]},
                "start_date": {"$lte": today_str},
                "end_date": {"$gte": today_str},
                "is_deleted": {"$ne": True},
            }
        ).to_list(length=None)
        on_leave_ids: Set[str] = {
            str(lv.get("employee_id") or lv.get("user_id") or "") for lv in approved_leaves
        }

        # 5. Evaluate active employees
        employees = await employees_collection.find(
            {"is_deleted": {"$ne": True}, "status": {"$ne": "inactive"}}
        ).to_list(length=None)

        checkin_count = 0
        late_count = 0
        checkout_count = 0

        for emp in employees:
            emp_id = str(emp["_id"])
            user_id = str(emp.get("user_id") or emp_id)
            if emp_id in on_leave_ids or user_id in on_leave_ids:
                continue

            shift_id = str(emp.get("shift_id") or "")
            shift = shift_map.get(shift_id)
            if not shift:
                continue

            # Check working days if configured on shift
            working_days = shift.get("working_days")
            if isinstance(working_days, list) and working_days:
                normalized_days = [str(d).strip().lower() for d in working_days]
                if weekday_name not in normalized_days:
                    continue

            start_t = _parse_hhmm(shift.get("start_time"))
            end_t = _parse_hhmm(shift.get("end_time"))
            if not start_t or not end_t:
                continue

            shift_start = datetime.combine(now.date(), start_t, tzinfo=tz)
            shift_end = datetime.combine(now.date(), end_t, tzinfo=tz)
            if shift_end <= shift_start:
                shift_end += timedelta(days=1)

            att = attendance_by_emp.get(emp_id) or attendance_by_emp.get(user_id)
            has_checked_in = bool(att and (att.get("clock_in") or att.get("check_in")))
            has_checked_out = bool(att and (att.get("clock_out") or att.get("check_out")))

            # A. Check-in Reminder: [start - window, start]
            checkin_window_start = shift_start - timedelta(minutes=config.CHECKIN_REMINDER_MINUTES_BEFORE)
            if not has_checked_in and checkin_window_start <= now <= shift_start:
                sent = await cls._dispatch_reminder(
                    reminder_type="checkin_reminder",
                    user_id=user_id,
                    today_str=today_str,
                    title="Time to Check In",
                    body=f"Your shift starts at {shift.get('start_time')}. Don't forget to clock in!",
                )
                if sent:
                    checkin_count += 1

            # B. Late Check-in Alert: after start + grace
            late_threshold = shift_start + timedelta(minutes=config.LATE_CHECKIN_GRACE_MINUTES)
            if not has_checked_in and late_threshold < now < shift_end:
                sent = await cls._dispatch_reminder(
                    reminder_type="late_checkin_alert",
                    user_id=user_id,
                    today_str=today_str,
                    title="Missed Check-In",
                    body=f"You haven't clocked in yet for your {shift.get('start_time')} shift.",
                )
                if sent:
                    late_count += 1

            # C. Check-out Reminder: after end + window
            checkout_threshold = shift_end + timedelta(minutes=config.CHECKOUT_REMINDER_MINUTES_AFTER)
            if has_checked_in and not has_checked_out and now >= checkout_threshold:
                sent = await cls._dispatch_reminder(
                    reminder_type="checkout_reminder",
                    user_id=user_id,
                    today_str=today_str,
                    title="Time to Check Out",
                    body=f"Your shift ended at {shift.get('end_time')}. Please remember to clock out.",
                )
                if sent:
                    checkout_count += 1

        summary = {
            "enabled": True,
            "date": today_str,
            "checkin_reminders": checkin_count,
            "late_alerts": late_count,
            "checkout_reminders": checkout_count,
        }
        logger.info(f"Attendance reminders run completed: {summary}")
        return summary
