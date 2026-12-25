from typing import Dict, Any, List, Optional, Tuple
from app.database import (
    users_collection,
    employees_collection,
    password_resets_collection,
    attendance_collection,
    shifts_collection,
    departments_collection,
)
from bson import ObjectId
from app.models import UserLogin
from app.utils import verify_password, get_password_hash
from app.auth import create_access_token
from app.services.auth_email_service import send_password_reset_email
import secrets
from datetime import datetime, timedelta
import traceback


class AuthService:

    @staticmethod
    async def login(user_in: UserLogin) -> Tuple[Optional[dict], Optional[str], Optional[str]]:
        """Returns (user_data, token, error)"""
        try:
            user_record = await users_collection.find_one({"email": user_in.email, "is_deleted": {"$ne": True}})
            if not user_record or not verify_password(user_in.password, user_record.get("hashed_password", "")):
                return None, None, "We couldn't log you in. Please check your credentials or contact support if your account is inactive."

            if user_record.get("is_active") is False:
                return None, None, "Your account is inactive. Please contact support."

            business_id = user_record.get("employee_no_id")
            db_employee_id = None
            employee_no_id = business_id
            gender = None

            if business_id:
                employee = await employees_collection.find_one({"employee_no_id": business_id, "is_deleted": {"$ne": True}})
                if employee:
                    if str(employee.get("status", "")).strip().lower() == "inactive":
                        return None, None, "Your account is inactive. Please contact support."
                    db_employee_id = str(employee["_id"])
                    employee_no_id = employee.get("employee_no_id")
                    gender = employee.get("gender")

            token = create_access_token(user_record)

            user_data = {
                "id": str(user_record["_id"]),
                "employee_id": db_employee_id,
                "employee_no_id": employee_no_id,
                "name": user_record.get("name"),
                "email": user_record.get("email"),
                "mobile": user_record.get("mobile"),
                "address": user_record.get("address"),
                "gender": gender,
                "role": user_record.get("role", "employee"),
            }
            return user_data, token, None
        except Exception as e:
            traceback.print_exc()
            return None, None, str(e)

    @staticmethod
    async def get_me(current_user: dict) -> Tuple[Optional[dict], Optional[str]]:
        try:
            user_copy = dict(current_user)
            user_copy.pop("hashed_password", None)

            if "employee_no_id" in user_copy and user_copy["employee_no_id"]:
                business_id = user_copy["employee_no_id"]
                employee = await employees_collection.find_one({"employee_no_id": business_id, "is_deleted": {"$ne": True}})
                if employee:
                    user_copy["profile_picture"] = employee.get("profile_picture")
                    user_copy["work_mode"] = employee.get("work_mode")
                    user_copy["gender"] = employee.get("gender")
                    user_copy["weekly_off"] = employee.get("weekly_off")
                    user_copy["lop_rule_01"] = employee.get("lop_rule_01", False)
                    user_copy["employee_id"] = str(employee["_id"])
                    user_copy["employee_no_id"] = employee.get("employee_no_id")
                    user_copy.pop("biometric_id", None)

                    # Fetch employee shift details
                    shift_id = employee.get("shift_id")
                    user_copy["shift_id"] = str(shift_id) if shift_id else None
                    user_copy["shift"] = None

                    if shift_id and ObjectId.is_valid(str(shift_id)):
                        shift = await shifts_collection.find_one({
                            "_id": ObjectId(str(shift_id)),
                            "is_deleted": {"$ne": True}
                        })

                        if shift:
                            user_copy["shift"] = {
                                "id": str(shift["_id"]),
                                "name": shift.get("name"),
                                "start_time": shift.get("start_time"),
                                "end_time": shift.get("end_time"),
                                "late_threshold_minutes": shift.get("late_threshold_minutes"),
                                "is_night_shift": shift.get("is_night_shift", False),
                                "department_ids": [
                                    str(dept_id) for dept_id in shift.get("department_ids", [])
                                ],
                            }

            valid_ids = [
                str(v)
                for v in (
                    user_copy.get("id"),
                    user_copy.get("_id"),
                    user_copy.get("employee_id"),
                    user_copy.get("employee_no_id"),
                )
                if v
            ]
            today_attendance = None
            if valid_ids:
                from zoneinfo import ZoneInfo
                from app.utils import get_company_timezone_name
                tz_name = await get_company_timezone_name()
                today_str = datetime.now(ZoneInfo(tz_name)).strftime("%Y-%m-%d")
                att = await attendance_collection.find_one({
                    "employee_id": {"$in": valid_ids},
                    "date": today_str,
                    "is_deleted": {"$ne": True},
                })
                if att:
                    today_attendance = {
                        "id": str(att["_id"]),
                        "date": att.get("date"),
                        "clock_in": att.get("clock_in"),
                        "clock_out": att.get("clock_out"),
                        "ot_start_time": att.get("ot_start_time"),
                        "ot_end_time": att.get("ot_end_time"),
                        "ot_status": att.get("ot_status"),
                        "overtime_hours": att.get("overtime_hours", 0.0),
                    }
            user_copy["today_attendance"] = today_attendance

            managed_dept_ids = [
                ObjectId(str(dept_id))
                for dept_id in (user_copy.get("managed_department_ids") or [])
                if ObjectId.is_valid(str(dept_id))
            ]
            managed_departments = []
            if managed_dept_ids:
                cursor = departments_collection.find({
                    "_id": {"$in": managed_dept_ids},
                    "is_deleted": {"$ne": True},
                })
                async for dept in cursor:
                    managed_departments.append({
                        "id": str(dept["_id"]),
                        "name": dept.get("name"),
                        "description": dept.get("description"),
                    })
            user_copy["managed_departments"] = managed_departments

            return user_copy, None
        except Exception as e:
            traceback.print_exc()
            return None, str(e)

    @staticmethod
    async def forgot_password(email: str) -> Tuple[bool, Optional[str]]:
        try:
            email_clean = email.strip().lower()
            user = await users_collection.find_one({"email": email_clean, "is_deleted": {"$ne": True}})
            if not user:
                # To prevent user enumeration attacks or confusing messages, we return success but don't error out
                return True, None

            # Invalidate any existing active tokens for this email
            await password_resets_collection.delete_many({"email": email_clean})

            # Generate secure random token
            token = secrets.token_urlsafe(32)
            expire_at = datetime.utcnow() + timedelta(minutes=30)

            await password_resets_collection.insert_one({
                "email": email_clean,
                "token": token,
                "expire_at": expire_at,
                "created_at": datetime.utcnow()
            })

            # Send email via dedicated email service
            user_name = user.get("name", "User")
            send_password_reset_email(to_email=email_clean, user_name=user_name, token=token)

            return True, None
        except Exception as e:
            traceback.print_exc()
            return False, str(e)

    @staticmethod
    async def reset_password(token: str, new_password: str) -> Tuple[bool, Optional[str]]:
        try:
            if not token:
                return False, "Token is required"

            if not new_password or len(new_password) < 6:
                return False, "Password must be at least 6 characters long"

            reset_record = await password_resets_collection.find_one({"token": token})
            if not reset_record:
                return False, "Invalid or expired password reset link"

            if reset_record.get("expire_at") < datetime.utcnow():
                await password_resets_collection.delete_one({"_id": reset_record["_id"]})
                return False, "Password reset link has expired. Please request a new one"

            email = reset_record.get("email")
            user = await users_collection.find_one({"email": email, "is_deleted": {"$ne": True}})
            if not user:
                return False, "User not found"

            hashed_password = get_password_hash(new_password)
            await users_collection.update_one(
                {"_id": user["_id"]},
                {"$set": {"hashed_password": hashed_password, "updated_at": datetime.utcnow()}}
            )

            # Invalidate the token
            await password_resets_collection.delete_many({"email": email})

            return True, None
        except Exception as e:
            traceback.print_exc()
            return False, str(e)
