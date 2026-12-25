from typing import Dict, Any, List, Optional, Tuple
from datetime import datetime, timedelta
from bson import ObjectId
from app.database import (
    leave_requests_collection,
    leave_types_collection,
    employees_collection,
    holidays_collection,
    attendance_collection,
    leave_comments_collection,
    users_collection,
    wfh_requests_collection
)
from app.models import LeaveRequestCreate, LeaveRequestUpdate
from app.utils import normalize, get_employee_basic_details, get_company_now
import traceback


class LeaveRequestService:

    @staticmethod
    async def get_employee_leave_balances(employee_id: str) -> List[dict]:
        try:
            if not ObjectId.is_valid(employee_id):
                return []

            employee = await employees_collection.find_one({
                "_id": ObjectId(employee_id),
                "is_deleted": {"$ne": True}
            })
            if not employee:
                return []

            leave_types = await leave_types_collection.find({
                "status": "Active",
                "is_deleted": {"$ne": True}
            }).to_list(length=None)
            current_year = str(datetime.utcnow().year)

            # Use both Approved and Pending to calculate used balance so employees don't overbook
            requests = await leave_requests_collection.find(
                {
                    "employee_id": employee_id,
                    "status": {"$in": ["Approved", "Pending"]},
                    "start_date": {"$regex": f"^{current_year}"},
                    "is_deleted": {"$ne": True}
                }
            ).to_list(length=None)

            # Calculate Tenure
            doj_str = employee.get("date_of_joining")
            months_of_service = 12
            days_of_service = 365
            if doj_str:
                try:
                    doj = datetime.strptime(doj_str[:10], "%Y-%m-%d")
                    delta = datetime.utcnow() - doj
                    days_of_service = delta.days
                    months_of_service = max(0, days_of_service // 30)

                    # If joining in current year, calculate prorated months for this year
                    if doj.year == datetime.utcnow().year:
                        months_in_current_year = 12 - doj.month + 1
                    else:
                        months_in_current_year = 12
                except Exception:
                    months_in_current_year = 12
            else:
                months_in_current_year = 12

            balances = []
            for lt in leave_types:
                lt_id = str(lt["_id"])
                code = lt.get("code")
                base_allowed = lt.get("number_of_days", 0)

                if lt.get("tracking_unit") == "count":
                    # Count instances, not days, for Permissions. Track monthly total.
                    used = sum([
                        1 for r in requests
                        if r.get("leave_type_id") == lt_id and r.get("start_date", "").startswith(f"{datetime.utcnow().year}-{datetime.utcnow().month:02d}")
                    ])
                    total_allowed = lt.get("monthly_allowed", 0)
                    monthly_cap_remaining = total_allowed - used
                else:
                    used = sum([
                        float(r.get("total_days", 0))
                        for r in requests
                        if r.get("leave_type_id") == lt_id
                    ])
                    total_allowed = base_allowed

                    # Handle monthly cap if specified
                    monthly_allowed = lt.get("monthly_allowed", 0)
                    if monthly_allowed > 0:
                        monthly_used = sum([
                            float(r.get("total_days", 0))
                            for r in requests
                            if r.get("leave_type_id") == lt_id and r.get("start_date", "").startswith(f"{datetime.utcnow().year}-{datetime.utcnow().month:02d}")
                        ])
                        monthly_cap_remaining = monthly_allowed - monthly_used
                    else:
                        monthly_cap_remaining = 999  # No monthly cap

                probation_months = lt.get("probation_period_months", 0)
                min_service_days = lt.get("min_service_days", 0)

                if probation_months > 0 and months_of_service < probation_months:
                    total_allowed = 0
                elif min_service_days > 0 and days_of_service < min_service_days:
                    total_allowed = 0

                available = max(0, total_allowed - used)
                if lt.get("tracking_unit") != "count":
                    available = max(0, min(available, monthly_cap_remaining))

                balances.append(
                    {
                        "leave_type": lt.get("name"),
                        "code": code,
                        "total_allowed": total_allowed,
                        "used": used,
                        "available": available,
                        "allowed_hours": lt.get("allowed_hours", 0),
                        "monthly_allowed": lt.get("monthly_allowed", 0),
                    }
                )
            return balances
        except Exception as e:
            traceback.print_exc()
            return []

    @staticmethod
    async def cleanup_leave_attendance_records(leave_req: dict):
        try:
            start_date = leave_req.get("start_date")
            end_date = leave_req.get("end_date")
            emp_mongo_id = leave_req.get("employee_id")

            if not emp_mongo_id or not ObjectId.is_valid(emp_mongo_id):
                return

            employee = await employees_collection.find_one({"_id": ObjectId(emp_mongo_id)})
            if not employee:
                return

            emp_no_id = str(employee.get("_id"))

            # 1. Remove "Leave" records for this employee in the date range if clock_in is None
            await attendance_collection.delete_many(
                {
                    "employee_id": emp_no_id,
                    "date": {"$gte": start_date, "$lte": end_date},
                    "status": "Leave",
                    "clock_in": None,
                }
            )

            # 2. Revert "Permission" and "Half Day" detailed status back to "Present"
            await attendance_collection.update_many(
                {
                    "employee_id": emp_no_id,
                    "date": {"$gte": start_date, "$lte": end_date},
                    "status": "Present",
                    "attendance_status": {"$in": ["Permission", "Half Day"]}
                },
                {
                    "$set": {
                        "attendance_status": "Present",
                        "is_half_day": False,
                        "notes": "",
                        "updated_at": datetime.utcnow()
                    }
                }
            )

            # 3. Revert "Leave" records back to "Present" if they have a clock-in
            await attendance_collection.update_many(
                {
                    "employee_id": emp_no_id,
                    "date": {"$gte": start_date, "$lte": end_date},
                    "status": "Leave",
                    "clock_in": {"$ne": None},
                },
                {
                    "$set": {
                        "status": "Present",
                        "attendance_status": "Present",
                        "notes": "Reverted Leave to Present after leave rejection",
                        "updated_at": datetime.utcnow()
                    }
                }
            )
        except Exception as e:
            traceback.print_exc()

    @staticmethod
    async def handle_approved_leave_impact(leave_req: dict):
        try:
            start_date = leave_req.get("start_date")
            end_date = leave_req.get("end_date")
            emp_mongo_id = leave_req.get("employee_id")
            reason = leave_req.get("reason", "On Leave")

            today = datetime.utcnow().strftime("%Y-%m-%d")

            if start_date and end_date and start_date <= today:
                sync_end = min(end_date, today)
                start_dt = datetime.strptime(start_date[:10], "%Y-%m-%d")
                end_dt = datetime.strptime(sync_end[:10], "%Y-%m-%d")
                duration_type = leave_req.get("leave_duration_type")

                leave_type_code = None
                lt_id = leave_req.get("leave_type_id")
                if lt_id and ObjectId.is_valid(lt_id):
                    lt = await leave_types_collection.find_one({"_id": ObjectId(lt_id)})
                    if lt:
                        leave_type_code = lt.get("code")

                attendance_status = leave_type_code or "Leave"
                is_half_day = False
                if duration_type == "Half Day":
                    attendance_status = "Half Day"
                    is_half_day = True
                elif duration_type == "Permission":
                    attendance_status = "Permission"

                if not emp_mongo_id or not ObjectId.is_valid(emp_mongo_id):
                    return

                employee = await employees_collection.find_one({"_id": ObjectId(emp_mongo_id)})
                if not employee:
                    return

                emp_standard_id = str(employee.get("_id"))
                curr_dt = start_dt
                while curr_dt <= end_dt:
                    target_date = curr_dt.strftime("%Y-%m-%d")
                    curr_dt += timedelta(days=1)

                    existing = await attendance_collection.find_one({"employee_id": emp_standard_id, "date": target_date})

                    if not existing:
                        if duration_type == "Permission":
                            continue

                        await attendance_collection.insert_one(
                            {
                                "employee_id": emp_standard_id,
                                "date": target_date,
                                "status": "Leave",
                                "attendance_status": attendance_status,
                                "is_half_day": is_half_day,
                                "leave_type_code": leave_type_code,
                                "notes": reason,
                                "clock_in": None,
                                "clock_out": None,
                                "total_work_hours": 0.0,
                                "overtime_hours": 0.0,
                                "device_type": "Auto Sync",
                                "created_at": datetime.utcnow(),
                            }
                        )
                    else:
                        if existing.get("edited_manually"):
                            continue
                        current_status = existing.get("status")
                        update_fields = {
                            "device_type": "Auto Sync",
                            "updated_at": datetime.utcnow()
                        }

                        if current_status == "Absent":
                            if duration_type != "Permission":
                                update_fields["status"] = "Leave"

                        if duration_type == "Permission":
                            update_fields["attendance_status"] = "Permission"
                            update_fields["notes"] = f"Approved Permission: {reason}"
                        elif duration_type == "Half Day":
                            update_fields["is_half_day"] = True
                            update_fields["attendance_status"] = "Half Day"
                            update_fields["notes"] = f"Approved Half Day: {reason}"
                        else:
                            update_fields["status"] = "Leave"
                            update_fields["attendance_status"] = attendance_status
                            update_fields["is_half_day"] = False
                            update_fields["leave_type_code"] = leave_type_code
                            update_fields["notes"] = f"Approved Leave: {reason}"

                        await attendance_collection.update_one(
                            {"_id": existing["_id"]},
                            {"$set": update_fields}
                        )
        except Exception as e:
            traceback.print_exc()

    @staticmethod
    async def create(
        leave_request: LeaveRequestCreate,
        attachment_path: Optional[str] = None
    ) -> Tuple[Optional[dict], Optional[str]]:
        try:
            leave_request_data = leave_request.dict()

            # Check for overlapping leave requests
            existing_leave = await leave_requests_collection.find_one(
                {
                    "employee_id": leave_request.employee_id,
                    "status": {"$in": ["Approved", "Pending"]},
                    "is_deleted": {"$ne": True},
                    "$or": [
                        {
                            "start_date": {"$lte": leave_request.end_date},
                            "end_date": {"$gte": leave_request.start_date},
                        }
                    ],
                }
            )

            if existing_leave:
                return None, f"A leave request already exists for the selected dates (Status: {existing_leave.get('status')})"

            # Rule: Casual Leave cannot be combined with other types
            if not ObjectId.is_valid(leave_request.leave_type_id):
                return None, "Invalid leave type ID"

            requested_type = await leave_types_collection.find_one({
                "_id": ObjectId(leave_request.leave_type_id),
                "is_deleted": {"$ne": True}
            })
            if not requested_type:
                return None, "Invalid leave type selected"

            requested_code = requested_type.get("code")

            try:
                start_dt = datetime.strptime(leave_request.start_date, "%Y-%m-%d")
                end_dt = datetime.strptime(leave_request.end_date, "%Y-%m-%d")
            except ValueError:
                return None, "Invalid date format. Use YYYY-MM-DD."

            # Rule: Only one active uncompensated request allowed
            if requested_type.get("requires_compensation"):
                uncompensated_permission = await leave_requests_collection.find_one({
                    "employee_id": leave_request.employee_id,
                    "leave_type_id": str(requested_type["_id"]),
                    "status": {"$in": ["Approved", "Pending"]},
                    "is_compensated": False,
                    "is_deleted": {"$ne": True}
                })

                if uncompensated_permission:
                    return None, (
                        "You already have an active permission that has not been compensated yet. "
                        "Please compensate your previous permission before applying for a new one."
                    )

            # Rule: Notice Period validation
            notice_period = requested_type.get("notice_period_days", 0)
            if notice_period > 0:
                today = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
                if (start_dt - today).days < notice_period:
                    return None, (
                        f"Prior approval of {notice_period} days is required for {requested_type.get('name')}. "
                        f"Earliest possible start date is {(today + timedelta(days=notice_period)).strftime('%Y-%m-%d')}."
                    )

            # Rule: Adjacent to Holiday / Weekend validation
            allow_adjacent = requested_type.get("allow_adjacent_to_holiday", True)
            if allow_adjacent is False and leave_request.leave_duration_type != "Permission":
                emp_for_off = await employees_collection.find_one({"_id": ObjectId(leave_request.employee_id)})
                lop_rule_01_exempt = emp_for_off.get("lop_rule_01", False) if emp_for_off else False

                # If employee has lop_rule_01 enabled, they are exempt from the adjacent holiday/weekend restriction
                if not lop_rule_01_exempt:
                    prev_check_day = (start_dt - timedelta(days=1)).strftime("%Y-%m-%d")
                    next_check_day = (end_dt + timedelta(days=1)).strftime("%Y-%m-%d")

                    adj_holiday = await holidays_collection.find_one({
                        "date": {"$in": [prev_check_day, next_check_day]},
                        "status": "Active",
                        "is_deleted": {"$ne": True}
                    })
                    if adj_holiday:
                        holiday_name = adj_holiday.get("name", "Holiday")
                        return None, f"{requested_type.get('name')} cannot be applied adjacent to a holiday ({holiday_name})."

                    emp_weekly_off = emp_for_off.get("weekly_off", [6]) if emp_for_off else [6]
                    prev_is_off = (start_dt - timedelta(days=1)).weekday() in emp_weekly_off
                    next_is_off = (end_dt + timedelta(days=1)).weekday() in emp_weekly_off
                    if prev_is_off or next_is_off:
                        return None, f"{requested_type.get('name')} cannot be applied adjacent to a weekly off/weekend."

            # Server-Side Day Recalculation
            calculated_days = 0.0
            if leave_request.leave_duration_type == "Single":
                calculated_days = 1.0
            elif leave_request.leave_duration_type == "Half Day":
                calculated_days = 0.5
            elif leave_request.leave_duration_type == "Permission":
                calculated_days = 0.0
            elif leave_request.leave_duration_type == "Multiple":
                employee = await employees_collection.find_one({"_id": ObjectId(leave_request.employee_id)})
                weekly_off = employee.get("weekly_off", [6]) if employee else [6]

                holidays_cursor = await holidays_collection.find({"status": "Active", "is_deleted": {"$ne": True}}).to_list(length=None)
                holiday_dates = [h.get("date") for h in holidays_cursor if h.get("date")]

                current_dt = start_dt
                total = 0.0
                while current_dt <= end_dt:
                    is_holiday = current_dt.strftime("%Y-%m-%d") in holiday_dates
                    is_weekly_off = current_dt.weekday() in weekly_off

                    if not is_holiday and not is_weekly_off:
                        total += 1.0

                    current_dt += timedelta(days=1)

                if leave_request.start_session == "Second Half":
                    total -= 0.5
                if leave_request.end_session == "First Half":
                    total -= 0.5

                calculated_days = max(0.0, total)

            leave_request_data["total_days"] = calculated_days
            requested_days = calculated_days

            balances = await LeaveRequestService.get_employee_leave_balances(leave_request.employee_id)
            balance_info = next((b for b in balances if b["code"] == requested_code), None)

            if not balance_info:
                return None, f"Eligibility not met for {requested_type.get('name')}."

            if requested_type.get("tracking_unit") == "count":
                if balance_info["available"] < 1:
                    return None, (
                        f"Monthly limit for {requested_type.get('name')} reached. "
                        f"Allowed: {balance_info['monthly_allowed']}, Used: {balance_info['used']}."
                    )

                allowed_hrs = float(requested_type.get("allowed_hours") or 0.0)
                if allowed_hrs > 0 and leave_request.start_time and leave_request.end_time:
                    try:
                        # Support formats like "HH:MM", "HH:MM:SS", "hh:mm AM/PM"
                        time_fmt = "%I:%M %p" if ("AM" in leave_request.start_time.upper() or "PM" in leave_request.start_time.upper()) else "%H:%M"
                        t1 = datetime.strptime(leave_request.start_time.strip(), time_fmt)
                        end_time_fmt = "%I:%M %p" if ("AM" in leave_request.end_time.upper() or "PM" in leave_request.end_time.upper()) else "%H:%M"
                        t2 = datetime.strptime(leave_request.end_time.strip(), end_time_fmt)
                        diff_seconds = (t2 - t1).total_seconds()
                        if diff_seconds <= 0:
                            diff_seconds += 24 * 3600  # Crossed midnight
                        diff_hours = diff_seconds / 3600.0

                        if diff_hours > allowed_hrs:
                            return None, f"Permission cannot exceed {allowed_hrs} hours. Requested duration: {diff_hours:.1f} hours."
                    except Exception as te:
                        traceback.print_exc()
            else:
                if balance_info["available"] < requested_days:
                    return None, (
                        f"Insufficient leave balance. Available: {balance_info['available']} days, "
                        f"Requested: {requested_days} days. Please select Loss of Pay (LOP) if you wish to proceed."
                    )

            if attachment_path:
                leave_request_data["attachment"] = attachment_path

            leave_request_data["is_deleted"] = False
            leave_request_data["deleted_at"] = None
            leave_request_data["created_at"] = datetime.utcnow()

            result = await leave_requests_collection.insert_one(leave_request_data)
            leave_request_id = str(result.inserted_id)

            return await LeaveRequestService.get(leave_request_id)
        except Exception as e:
            traceback.print_exc()
            return None, str(e)

    @staticmethod
    async def list(
        employee_id: Optional[str] = None,
        status: Optional[str] = None,
        date: Optional[str] = None,
        page: Optional[int] = None,
        limit: Optional[int] = None
    ) -> Tuple[Optional[List[dict]], int, Optional[str]]:
        try:
            query = {"is_deleted": {"$ne": True}}
            if employee_id:
                query["employee_id"] = employee_id
            if status and status != "All":
                query["status"] = status

            if date:
                query["$and"] = [
                    {"start_date": {"$lte": date}},
                    {"end_date": {"$gte": date}}
                ]

            total_items = await leave_requests_collection.count_documents(query)

            cursor = leave_requests_collection.find(query).sort("created_at", -1)
            if page and limit and page > 0 and limit > 0:
                skip = (page - 1) * limit
                cursor = cursor.skip(skip).limit(limit)

            requests = await cursor.to_list(length=limit if (limit and limit > 0) else None)

            employees = await employees_collection.find({"is_deleted": {"$ne": True}}).to_list(length=None)
            leave_types = await leave_types_collection.find({"is_deleted": {"$ne": True}}).to_list(length=None)

            emp_map = {str(e["_id"]): normalize(e) for e in employees}
            lt_map = {str(lt["_id"]): normalize(lt) for lt in leave_types}

            result = []
            for r in requests:
                r_norm = normalize(r)
                emp_norm = emp_map.get(str(r_norm.get("employee_id")))
                r_norm["employee_details"] = get_employee_basic_details(emp_norm) if emp_norm else None
                r_norm["leave_type_details"] = lt_map.get(str(r_norm.get("leave_type_id")))
                result.append(r_norm)

            return result, total_items, None
        except Exception as e:
            traceback.print_exc()
            return None, 0, str(e)

    @staticmethod
    async def get(leave_request_id: str) -> Tuple[Optional[dict], Optional[str]]:
        try:
            if not ObjectId.is_valid(leave_request_id):
                return None, "Invalid leave request ID"

            request = await leave_requests_collection.find_one({
                "_id": ObjectId(leave_request_id),
                "is_deleted": {"$ne": True}
            })
            if not request:
                return None, "Leave request not found"

            r_norm = normalize(request)

            emp_id = r_norm.get("employee_id")
            if emp_id and ObjectId.is_valid(emp_id):
                employee = await employees_collection.find_one({"_id": ObjectId(emp_id)})
                r_norm["employee_details"] = get_employee_basic_details(normalize(employee)) if employee else None
            else:
                r_norm["employee_details"] = None

            lt_id = r_norm.get("leave_type_id")
            if lt_id and ObjectId.is_valid(lt_id):
                leave_type = await leave_types_collection.find_one({"_id": ObjectId(lt_id)})
                r_norm["leave_type_details"] = normalize(leave_type) if leave_type else None
            else:
                r_norm["leave_type_details"] = None

            return r_norm, None
        except Exception as e:
            traceback.print_exc()
            return None, str(e)

    @staticmethod
    async def update(
        leave_request_id: str,
        leave_request: LeaveRequestUpdate,
        attachment_path: Optional[str] = None
    ) -> Tuple[Optional[dict], Optional[str]]:
        try:
            if not ObjectId.is_valid(leave_request_id):
                return None, "Invalid leave request ID"

            old_req, _ = await LeaveRequestService.get(leave_request_id)
            if not old_req:
                return None, "Leave request not found"

            if old_req.get("status") != "Pending":
                return None, f"Cannot update a leave request that is already {old_req.get('status')}."

            update_data = {k: v for k, v in leave_request.dict().items() if v is not None}
            if attachment_path:
                update_data["attachment"] = attachment_path

            if "start_date" in update_data or "end_date" in update_data:
                new_start = update_data.get("start_date") or old_req.get("start_date")
                new_end = update_data.get("end_date") or old_req.get("end_date")
                emp_id = update_data.get("employee_id") or old_req.get("employee_id")

                existing_leave = await leave_requests_collection.find_one(
                    {
                        "_id": {"$ne": ObjectId(leave_request_id)},
                        "employee_id": emp_id,
                        "status": {"$in": ["Approved", "Pending"]},
                        "is_deleted": {"$ne": True},
                        "$or": [
                            {
                                "start_date": {"$lte": new_end},
                                "end_date": {"$gte": new_start},
                            }
                        ],
                    }
                )
                if existing_leave:
                    return None, f"A leave request already exists for the selected dates (Status: {existing_leave.get('status')})"

            # Check Permission duration in update
            lt_id = update_data.get("leave_type_id") or old_req.get("leave_type_id")
            dur_type = update_data.get("leave_duration_type") or old_req.get("leave_duration_type")
            s_time = update_data.get("start_time") or old_req.get("start_time")
            e_time = update_data.get("end_time") or old_req.get("end_time")

            if dur_type == "Permission" and lt_id and s_time and e_time:
                req_type = await leave_types_collection.find_one({"_id": ObjectId(lt_id)})
                if req_type:
                    allowed_hrs = float(req_type.get("allowed_hours") or 0.0)
                    if allowed_hrs > 0:
                        try:
                            time_fmt = "%I:%M %p" if ("AM" in s_time.upper() or "PM" in s_time.upper()) else "%H:%M"
                            t1 = datetime.strptime(s_time.strip(), time_fmt)
                            end_time_fmt = "%I:%M %p" if ("AM" in e_time.upper() or "PM" in e_time.upper()) else "%H:%M"
                            t2 = datetime.strptime(e_time.strip(), end_time_fmt)
                            diff_seconds = (t2 - t1).total_seconds()
                            if diff_seconds <= 0:
                                diff_seconds += 24 * 3600
                            diff_hours = diff_seconds / 3600.0

                            if diff_hours > allowed_hrs:
                                return None, f"Permission cannot exceed {allowed_hrs} hours. Requested duration: {diff_hours:.1f} hours."
                        except Exception as te:
                            traceback.print_exc()

            # Recalculate total_days if dates changed
            if "start_date" in update_data and "end_date" in update_data and "leave_duration_type" in update_data:
                dur_type = update_data["leave_duration_type"]
                calculated_days = 0.0

                if dur_type == "Single":
                    calculated_days = 1.0
                elif dur_type == "Half Day":
                    calculated_days = 0.5
                elif dur_type == "Permission":
                    calculated_days = 0.0
                elif dur_type == "Multiple":
                    start_dt = datetime.strptime(update_data["start_date"], "%Y-%m-%d")
                    end_dt = datetime.strptime(update_data["end_date"], "%Y-%m-%d")

                    emp_id = update_data.get("employee_id") or old_req.get("employee_id")
                    employee = await employees_collection.find_one({"_id": ObjectId(emp_id)})
                    weekly_off = employee.get("weekly_off", [6]) if employee else [6]

                    holidays_cursor = await holidays_collection.find({"status": "Active", "is_deleted": {"$ne": True}}).to_list(length=None)
                    holiday_dates = [h.get("date") for h in holidays_cursor if h.get("date")]

                    current_dt = start_dt
                    total = 0.0
                    while current_dt <= end_dt:
                        is_holiday = current_dt.strftime("%Y-%m-%d") in holiday_dates
                        is_weekly_off = current_dt.weekday() in weekly_off

                        if not is_holiday and not is_weekly_off:
                            total += 1.0

                        current_dt += timedelta(days=1)

                    start_sess = update_data.get("start_session") or old_req.get("start_session")
                    end_sess = update_data.get("end_session") or old_req.get("end_session")

                    if start_sess == "Second Half":
                        total -= 0.5
                    if end_sess == "First Half":
                        total -= 0.5

                    calculated_days = max(0.0, total)

                update_data["total_days"] = calculated_days

            if update_data:
                update_data["updated_at"] = datetime.utcnow()
                await leave_requests_collection.update_one(
                    {"_id": ObjectId(leave_request_id)},
                    {"$set": update_data}
                )

            updated_req, _ = await LeaveRequestService.get(leave_request_id)
            if not updated_req:
                return None, "Failed to retrieve updated leave request"

            old_status = old_req.get("status")
            new_status = updated_req.get("status")

            if new_status == "Approved" and old_status != "Approved":
                await LeaveRequestService.handle_approved_leave_impact(updated_req)
            elif old_status == "Approved" and new_status != "Approved":
                await LeaveRequestService.cleanup_leave_attendance_records(old_req)

            return updated_req, None
        except Exception as e:
            traceback.print_exc()
            return None, str(e)

    @staticmethod
    async def delete(leave_request_id: str) -> Tuple[bool, Optional[str]]:
        try:
            if not ObjectId.is_valid(leave_request_id):
                return False, "Invalid leave request ID"

            leave_req, _ = await LeaveRequestService.get(leave_request_id)
            if not leave_req:
                return False, "Leave request not found"

            result = await leave_requests_collection.update_one(
                {"_id": ObjectId(leave_request_id), "is_deleted": {"$ne": True}},
                {"$set": {"is_deleted": True, "deleted_at": datetime.utcnow()}}
            )
            if result.matched_count == 0:
                return False, "Leave request not found"

            if leave_req.get("status") == "Approved":
                await LeaveRequestService.cleanup_leave_attendance_records(leave_req)

            return True, None
        except Exception as e:
            traceback.print_exc()
            return False, str(e)

    @staticmethod
    async def get_comments(leave_request_id: str) -> Tuple[Optional[List[dict]], Optional[str]]:
        try:
            if not ObjectId.is_valid(leave_request_id):
                return None, "Invalid leave request ID"

            leave_req = await leave_requests_collection.find_one({
                "_id": ObjectId(leave_request_id),
                "is_deleted": {"$ne": True}
            })
            if not leave_req:
                return None, "Leave request not found"

            cursor = leave_comments_collection.find({
                "leave_request_id": leave_request_id,
                "is_deleted": {"$ne": True}
            }).sort("created_at", 1)
            messages = normalize(await cursor.to_list(length=None))

            sender_ids = [
                ObjectId(m["sender_id"])
                for m in messages
                if m.get("sender_id") and ObjectId.is_valid(m["sender_id"])
            ]
            users_map = {}
            if sender_ids:
                u_cursor = users_collection.find({"_id": {"$in": sender_ids}, "is_deleted": {"$ne": True}})
                for u in await u_cursor.to_list(length=None):
                    users_map[str(u["_id"])] = {
                        "id": str(u["_id"]),
                        "name": u.get("name") or u.get("username") or "",
                        "email": u.get("email"),
                        "role": u.get("role"),
                        "profile_picture": u.get("profile_picture")
                    }

            for m in messages:
                m["sender"] = users_map.get(m.get("sender_id"))

            return messages, None
        except Exception as e:
            traceback.print_exc()
            return None, str(e)

    @staticmethod
    async def add_comment(
        leave_request_id: str,
        sender_id: str,
        message: str,
        attachments: Optional[List[dict]] = None
    ) -> Tuple[Optional[dict], Optional[str]]:
        try:
            if not ObjectId.is_valid(leave_request_id):
                return None, "Invalid leave request ID"

            leave_req = await leave_requests_collection.find_one({
                "_id": ObjectId(leave_request_id),
                "is_deleted": {"$ne": True}
            })
            if not leave_req:
                return None, "Leave request not found"

            msg_data = {
                "leave_request_id": leave_request_id,
                "sender_id": sender_id,
                "message": message,
                "attachments": attachments or [],
                "is_deleted": False,
                "created_at": datetime.utcnow()
            }

            result = await leave_comments_collection.insert_one(msg_data)
            msg_id = str(result.inserted_id)

            await leave_requests_collection.update_one(
                {"_id": ObjectId(leave_request_id)},
                {"$set": {"updated_at": datetime.utcnow()}}
            )

            created_msg = normalize(await leave_comments_collection.find_one({"_id": ObjectId(msg_id)}))
            if sender_id and ObjectId.is_valid(sender_id):
                u = await users_collection.find_one({"_id": ObjectId(sender_id), "is_deleted": {"$ne": True}})
                if u:
                    created_msg["sender"] = {
                        "id": str(u["_id"]),
                        "name": u.get("name") or u.get("username") or "",
                        "email": u.get("email"),
                        "role": u.get("role"),
                        "profile_picture": u.get("profile_picture")
                    }

            return created_msg, None
        except Exception as e:
            traceback.print_exc()
            return None, str(e)

    @staticmethod
    async def submit_compensation(
        leave_request_id: str,
        employee_id: str,
        compensation_date: str,
        compensation_notes: Optional[str] = None,
    ) -> Tuple[Optional[dict], Optional[str]]:
        try:
            existing_leave, fetch_err = await LeaveRequestService.get(leave_request_id)
            if fetch_err or not existing_leave:
                return None, fetch_err or "Leave request not found"

            if str(existing_leave.get("employee_id", "")) != str(employee_id):
                return None, "You can only submit compensation for your own leave requests."

            lt_details = existing_leave.get("leave_type_details") or {}
            if not lt_details.get("requires_compensation"):
                return None, "This leave type does not require compensation."

            if existing_leave.get("status") != "Approved":
                return None, "Compensation can only be submitted for approved leave requests."

            if existing_leave.get("is_compensated"):
                return None, "This leave request is already compensated."

            if existing_leave.get("compensation_status") == "Submitted":
                return None, "Compensation has already been submitted and is pending verification."

            await leave_requests_collection.update_one(
                {"_id": ObjectId(leave_request_id)},
                {
                    "$set": {
                        "compensation_status": "Submitted",
                        "compensation_date": compensation_date,
                        "compensation_notes": compensation_notes,
                        "compensation_rejection_reason": None,
                        "updated_at": datetime.utcnow(),
                    }
                },
            )
            return await LeaveRequestService.get(leave_request_id)
        except Exception as e:
            traceback.print_exc()
            return None, str(e)

    @staticmethod
    async def update_compensation_status(
        leave_request_id: str,
        status: str,
        rejection_reason: Optional[str] = None,
    ) -> Tuple[Optional[dict], Optional[str]]:
        try:
            if status not in ("Approved", "Rejected"):
                return None, "Invalid status. Allowed values: Approved, Rejected."

            is_approved = status == "Approved"
            await leave_requests_collection.update_one(
                {"_id": ObjectId(leave_request_id)},
                {
                    "$set": {
                        "compensation_status": status,
                        "is_compensated": is_approved,
                        "compensation_rejection_reason": rejection_reason if not is_approved else None,
                        "updated_at": datetime.utcnow(),
                    }
                },
            )
            return await LeaveRequestService.get(leave_request_id)
        except Exception as e:
            traceback.print_exc()
            return None, str(e)

    @staticmethod
    async def get_team_metrics(
        employee_id: Optional[str] = None,
        allowed_employee_ids: Optional[List[str]] = None,
        exclude_employee_id: Optional[str] = None,
        today: Optional[str] = None,
    ) -> Tuple[Optional[dict], Optional[str]]:
        try:
            base_query: Dict[str, Any] = {"is_deleted": {"$ne": True}}

            if allowed_employee_ids is not None:
                scoped_ids = [
                    eid for eid in allowed_employee_ids
                    if not exclude_employee_id or eid != exclude_employee_id
                ]
                if employee_id:
                    if employee_id not in scoped_ids:
                        return {
                            "total": 0,
                            "pending": 0,
                            "approved": 0,
                            "rejected": 0,
                            "cancelled": 0,
                            "on_leave_today": 0,
                            "compensation_pending": 0,
                            "by_leave_type": [],
                        }, None
                    base_query["employee_id"] = employee_id
                else:
                    if not scoped_ids:
                        return {
                            "total": 0,
                            "pending": 0,
                            "approved": 0,
                            "rejected": 0,
                            "cancelled": 0,
                            "on_leave_today": 0,
                            "compensation_pending": 0,
                            "by_leave_type": [],
                        }, None
                    base_query["employee_id"] = {"$in": scoped_ids}
            elif employee_id:
                base_query["employee_id"] = employee_id
            elif exclude_employee_id:
                base_query["employee_id"] = {"$ne": exclude_employee_id}

            if not today:
                today = (await get_company_now()).strftime("%Y-%m-%d")

            pipeline = [
                {"$match": base_query},
                {
                    "$facet": {
                        "total": [{"$count": "count"}],
                        "pending": [{"$match": {"status": "Pending"}}, {"$count": "count"}],
                        "approved": [{"$match": {"status": "Approved"}}, {"$count": "count"}],
                        "rejected": [{"$match": {"status": "Rejected"}}, {"$count": "count"}],
                        "cancelled": [{"$match": {"status": "Cancelled"}}, {"$count": "count"}],
                        "on_leave_today": [
                            {
                                "$match": {
                                    "status": "Approved",
                                    "leave_duration_type": {"$ne": "Permission"},
                                    "start_date": {"$lte": today},
                                    "end_date": {"$gte": today},
                                }
                            },
                            {"$count": "count"},
                        ],
                        "compensation_pending": [
                            {
                                "$match": {
                                    "status": "Approved",
                                    "leave_duration_type": "Permission",
                                    "is_compensated": {"$ne": True},
                                }
                            },
                            {"$count": "count"},
                        ],
                        "by_leave_type": [
                            {
                                "$group": {
                                    "_id": "$leave_type_id",
                                    "total": {"$sum": 1},
                                    "pending": {"$sum": {"$cond": [{"$eq": ["$status", "Pending"]}, 1, 0]}},
                                    "approved": {"$sum": {"$cond": [{"$eq": ["$status", "Approved"]}, 1, 0]}},
                                    "rejected": {"$sum": {"$cond": [{"$eq": ["$status", "Rejected"]}, 1, 0]}},
                                    "total_days": {"$sum": {"$ifNull": ["$total_days", 0]}},
                                }
                            }
                        ],
                    }
                },
            ]

            facet_cursor = await leave_requests_collection.aggregate(pipeline)
            facet_result = await facet_cursor.to_list(length=1)
            buckets = facet_result[0] if facet_result else {}

            def _count(key: str) -> int:
                items = buckets.get(key) or []
                return int(items[0]["count"]) if items else 0

            wfh_pipeline = [
                {"$match": base_query},
                {
                    "$facet": {
                        "total": [{"$count": "count"}],
                        "pending": [{"$match": {"status": "Pending"}}, {"$count": "count"}],
                        "approved": [{"$match": {"status": "Approved"}}, {"$count": "count"}],
                        "rejected": [{"$match": {"status": "Rejected"}}, {"$count": "count"}],
                        "permanent": [{"$match": {"request_type": "Permanent"}}, {"$count": "count"}],
                        "temporary": [{"$match": {"request_type": "Temporary"}}, {"$count": "count"}],
                        "active_today": [
                            {
                                "$match": {
                                    "status": "Approved",
                                    "$or": [
                                        {"request_type": "Permanent", "start_date": {"$lte": today}},
                                        {
                                            "request_type": "Temporary",
                                            "start_date": {"$lte": today},
                                            "end_date": {"$gte": today},
                                        },
                                    ],
                                }
                            },
                            {"$count": "count"},
                        ],
                    }
                },
            ]
            wfh_facet_cursor = await wfh_requests_collection.aggregate(wfh_pipeline)
            wfh_facet_result = await wfh_facet_cursor.to_list(length=1)
            wfh_buckets = wfh_facet_result[0] if wfh_facet_result else {}

            def _wfh_count(key: str) -> int:
                items = wfh_buckets.get(key) or []
                return int(items[0]["count"]) if items else 0

            wfh_metrics = {
                "total": _wfh_count("total"),
                "pending": _wfh_count("pending"),
                "approved": _wfh_count("approved"),
                "rejected": _wfh_count("rejected"),
                "permanent": _wfh_count("permanent"),
                "temporary": _wfh_count("temporary"),
                "active_today": _wfh_count("active_today"),
            }

            leave_types = await leave_types_collection.find(
                {"is_deleted": {"$ne": True}}
            ).to_list(length=None)
            grouped_by_lt = {
                str(item["_id"]): item
                for item in (buckets.get("by_leave_type") or [])
                if item.get("_id")
            }

            by_leave_type: List[dict] = []
            seen_lt_ids = set()
            for lt in leave_types:
                lt_id = str(lt["_id"])
                stats = grouped_by_lt.get(lt_id)
                if not stats:
                    continue
                seen_lt_ids.add(lt_id)
                by_leave_type.append({
                    "leave_type_id": lt_id,
                    "name": lt.get("name", ""),
                    "code": lt.get("code", ""),
                    "tracking_unit": lt.get("tracking_unit", "days"),
                    "total": int(stats.get("total", 0)),
                    "pending": int(stats.get("pending", 0)),
                    "approved": int(stats.get("approved", 0)),
                    "rejected": int(stats.get("rejected", 0)),
                    "total_days": round(float(stats.get("total_days", 0.0)), 2),
                })

            for lt_id, stats in grouped_by_lt.items():
                if lt_id not in seen_lt_ids:
                    by_leave_type.append({
                        "leave_type_id": lt_id,
                        "name": "Other / Deleted",
                        "code": "",
                        "tracking_unit": "days",
                        "total": int(stats.get("total", 0)),
                        "pending": int(stats.get("pending", 0)),
                        "approved": int(stats.get("approved", 0)),
                        "rejected": int(stats.get("rejected", 0)),
                        "total_days": round(float(stats.get("total_days", 0.0)), 2),
                    })

            by_leave_type.sort(key=lambda x: (-x["total"], x["name"].lower()))

            return {
                "total": _count("total"),
                "pending": _count("pending"),
                "approved": _count("approved"),
                "rejected": _count("rejected"),
                "cancelled": _count("cancelled"),
                "on_leave_today": _count("on_leave_today"),
                "compensation_pending": _count("compensation_pending"),
                "by_leave_type": by_leave_type,
                "wfh": wfh_metrics,
            }, None
        except Exception as e:
            traceback.print_exc()
            return None, str(e)
