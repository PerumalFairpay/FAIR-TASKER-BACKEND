from typing import Dict, Any, List, Optional, Tuple
from datetime import datetime, timedelta
import random
from bson import ObjectId
from app.database import (
    employees_collection,
    attendance_collection,
    leave_requests_collection,
    leave_types_collection,
    wfh_requests_collection,
    tickets_collection,
    users_collection,
    projects_collection,
    tasks_collection,
    holidays_collection,
    blogs_collection
)
from app.services.api.attendance import AttendanceService
from app.utils import normalize, get_company_now
import traceback


class DashboardService:

    @staticmethod
    def _extract_role(current_user: dict) -> str:
        role_val = current_user.get("role", "employee")
        return role_val.get("name", "").lower() if isinstance(role_val, dict) else str(role_val or "employee").lower()

    @staticmethod
    async def _get_holidays(today_str: str) -> Tuple[List[dict], List[dict]]:
        all_holidays_raw = await holidays_collection.find({"is_deleted": {"$ne": True}}).to_list(length=None)
        all_holidays = [normalize(h) for h in all_holidays_raw]
        upcoming_holidays = [
            h for h in all_holidays
            if h.get("date") >= today_str and h.get("status") == "Active"
        ]
        upcoming_holidays.sort(key=lambda x: x.get("date"))
        return all_holidays, upcoming_holidays[:3]

    @staticmethod
    async def _get_latest_blogs(limit: int = 1) -> List[dict]:
        blogs_raw = (
            await blogs_collection.find({"is_deleted": {"$ne": True}})
            .sort("created_at", -1)
            .limit(limit)
            .to_list(length=limit)
        )
        return [normalize(b) for b in blogs_raw]

    @staticmethod
    async def get_admin_dashboard_data(current_user: dict) -> Tuple[Optional[dict], Optional[str]]:
        try:
            company_now = await get_company_now()
            today_str = company_now.strftime("%Y-%m-%d")
            now_utc = company_now.replace(tzinfo=None)
            today_start_dt = datetime.strptime(today_str, "%Y-%m-%d")

            _, upcoming_holidays = await DashboardService._get_holidays(today_str)

            user_role = DashboardService._extract_role(current_user)
            is_manager = user_role == "manager"
            managed_depts_set: Optional[set] = None
            if is_manager:
                managed_depts = current_user.get("managed_departments")
                if managed_depts is None:
                    u_id = current_user.get("id") or current_user.get("_id")
                    u_doc = None
                    if u_id and ObjectId.is_valid(str(u_id)):
                        u_doc = await users_collection.find_one({"_id": ObjectId(str(u_id))})
                    elif current_user.get("email"):
                        u_doc = await users_collection.find_one({"email": current_user.get("email")})
                    managed_depts = (u_doc or {}).get("managed_departments") or []
                managed_depts_set = {str(d).strip().lower() for d in managed_depts if d}

            # 1. Attendance Metrics (Today, This Month, This Year)
            _, _, att_emp_map, active_headcount = await AttendanceService._resolve_scope_employees()
            if managed_depts_set is not None:
                att_emp_map = {
                    k: v for k, v in att_emp_map.items()
                    if str(v.get("department") or "").strip().lower() in managed_depts_set
                }
                active_headcount = len({str(v.get("id") or v.get("_id") or "") for v in att_emp_map.values() if v.get("id") or v.get("_id")})
            month_start_str = company_now.replace(day=1).strftime("%Y-%m-%d")
            year_start_str = company_now.replace(month=1, day=1).strftime("%Y-%m-%d")

            raw_year_attendance = await attendance_collection.find(
                {"date": {"$gte": year_start_str, "$lte": today_str}, "is_deleted": {"$ne": True}}
            ).to_list(length=None)
            scoped_year_attendance = [
                r for r in raw_year_attendance if str(r.get("employee_id") or "") in att_emp_map
            ]
            scoped_month_attendance = [
                r for r in scoped_year_attendance if (r.get("date") or "") >= month_start_str
            ]
            scoped_today_attendance = [
                r for r in scoped_month_attendance if r.get("date") == today_str
            ]

            today_metrics = AttendanceService._summarize_attendance_records(
                scoped_today_attendance, active_headcount, is_today=True
            )
            today_metrics["date"] = today_str

            month_metrics = AttendanceService._summarize_attendance_records(
                scoped_month_attendance, active_headcount, is_today=False
            )
            month_metrics["date"] = company_now.strftime("%Y-%m")

            year_metrics = AttendanceService._summarize_attendance_records(
                scoped_year_attendance, active_headcount, is_today=False
            )
            year_metrics["date"] = company_now.strftime("%Y")

            # Load employees for request details and birthdays
            employees_raw = await employees_collection.find({"is_deleted": {"$ne": True}}).limit(1000).to_list(length=1000)
            employees = [normalize(e) for e in employees_raw]
            if managed_depts_set is not None:
                employees = [
                    e for e in employees
                    if str(e.get("department") or "").strip().lower() in managed_depts_set
                ]
            emp_lookup: Dict[str, dict] = {}
            for e in employees:
                for key in (e.get("id"), e.get("_id"), e.get("employee_no_id")):
                    if key:
                        emp_lookup[str(key)] = e

            # 2. Leave Requests
            leave_requests_raw = await leave_requests_collection.find({"is_deleted": {"$ne": True}}).to_list(length=None)
            leave_requests = [normalize(l) for l in leave_requests_raw]
            if managed_depts_set is not None:
                leave_requests = [l for l in leave_requests if str(l.get("employee_id") or "") in emp_lookup]
            leave_types_raw = await leave_types_collection.find({"is_deleted": {"$ne": True}}).to_list(length=None)
            lt_map = {str(lt.get("_id", lt.get("id"))): normalize(lt) for lt in leave_types_raw}

            pending_leaves = sorted(
                [l for l in leave_requests if l.get("status") == "Pending"],
                key=lambda x: str(x.get("created_at") or ""),
                reverse=True,
            )
            approved_leaves_today = len([
                l for l in leave_requests
                if l.get("status") == "Approved"
                and str(l.get("start_date") or "") <= today_str <= str(l.get("end_date") or "")
            ])
            leave_type_counts: Dict[str, int] = {}
            for l in pending_leaves:
                lt_name = (lt_map.get(str(l.get("leave_type_id") or "")) or {}).get("name") or "Other"
                leave_type_counts[lt_name] = leave_type_counts.get(lt_name, 0) + 1

            leave_requests_summary = {
                "pending_count": len(pending_leaves),
                "approved_today": approved_leaves_today,
                "leave_type_counts": leave_type_counts,
                "requests": [
                    {
                        "id": str(l.get("id") or ""),
                        "employee_id": str(l.get("employee_id") or ""),
                        "employee_name": (emp_lookup.get(str(l.get("employee_id") or "")) or {}).get("name", "Unknown"),
                        "profile_picture": (emp_lookup.get(str(l.get("employee_id") or "")) or {}).get("profile_picture"),
                        "leave_type": (lt_map.get(str(l.get("leave_type_id") or "")) or {}).get("name", ""),
                        "start_date": l.get("start_date"),
                        "end_date": l.get("end_date"),
                        "days": l.get("total_days"),
                        "reason": l.get("reason"),
                        "status": l.get("status"),
                    }
                    for l in pending_leaves[:5]
                ],
            }

            # 3. WFH Requests
            wfh_raw = await wfh_requests_collection.find({"is_deleted": {"$ne": True}}).to_list(length=None)
            wfh_requests = [normalize(w) for w in wfh_raw]
            if managed_depts_set is not None:
                wfh_requests = [w for w in wfh_requests if str(w.get("employee_id") or "") in emp_lookup]
            pending_wfh = sorted(
                [w for w in wfh_requests if w.get("status") == "Pending"],
                key=lambda x: str(x.get("created_at") or ""),
                reverse=True,
            )
            approved_wfh_today = len([
                w for w in wfh_requests
                if w.get("status") == "Approved"
                and (
                    (str(w.get("start_date") or "") <= today_str <= str(w.get("end_date") or ""))
                    or (w.get("request_type") == "Permanent" and not w.get("end_date") and str(w.get("start_date") or "") <= today_str)
                )
            ])
            wfh_requests_summary = {
                "pending_count": len(pending_wfh),
                "approved_today": approved_wfh_today,
                "requests": [
                    {
                        "id": str(w.get("id") or ""),
                        "employee_id": str(w.get("employee_id") or ""),
                        "employee_name": (emp_lookup.get(str(w.get("employee_id") or "")) or {}).get("name", "Unknown"),
                        "profile_picture": (emp_lookup.get(str(w.get("employee_id") or "")) or {}).get("profile_picture"),
                        "start_date": w.get("start_date"),
                        "end_date": w.get("end_date"),
                        "days": w.get("total_days"),
                        "reason": w.get("reason"),
                        "status": w.get("status"),
                    }
                    for w in pending_wfh[:5]
                ],
            }

            # 4. Tickets
            ticket_filter: Dict[str, Any] = {"is_deleted": {"$ne": True}}
            if managed_depts_set is not None:
                scoped_ids = list(emp_lookup.keys())
                ticket_filter["$or"] = [
                    {"employee_id": {"$in": scoped_ids}},
                    {"requester_id": {"$in": scoped_ids}},
                    {"created_by": {"$in": scoped_ids}},
                ]
            open_tickets_count = await tickets_collection.count_documents(
                {**ticket_filter, "status": "Open"}
            )
            in_progress_tickets_count = await tickets_collection.count_documents(
                {**ticket_filter, "status": "In Progress"}
            )
            resolved_tickets_today = await tickets_collection.count_documents(
                {
                    **ticket_filter,
                    "status": {"$in": ["Resolved", "Closed"]},
                    "resolved_at": {"$gte": today_start_dt},
                }
            )
            recent_tickets_raw = (
                await tickets_collection.find(
                    {**ticket_filter, "status": {"$in": ["Open", "In Progress"]}}
                )
                .sort("created_at", -1)
                .limit(5)
                .to_list(length=5)
            )
            recent_tickets = []
            for t in recent_tickets_raw:
                created_at = t.get("created_at")
                requester_id = str(t.get("requester_id") or t.get("created_by") or t.get("employee_id") or "")
                requester_name = t.get("created_by_name") or ""
                profile_picture = None

                if requester_id and requester_id in att_emp_map:
                    emp = att_emp_map[requester_id]
                    requester_name = requester_name or emp.get("name") or f"{emp.get('first_name', '')} {emp.get('last_name', '')}".strip()
                    profile_picture = emp.get("profile_picture")
                elif requester_id and ObjectId.is_valid(requester_id):
                    u = await users_collection.find_one({"_id": ObjectId(requester_id)})
                    if u:
                        requester_name = requester_name or u.get("name") or u.get("username") or u.get("email") or ""
                        profile_picture = u.get("profile_picture")

                recent_tickets.append(
                    {
                        "id": str(t["_id"]),
                        "ticket_number": t.get("ticket_number", ""),
                        "title": t.get("title") or t.get("subject") or "Untitled Ticket",
                        "status": t.get("status", "Open"),
                        "priority": t.get("priority", "Medium"),
                        "category": t.get("category", ""),
                        "requester_name": requester_name or "Unknown",
                        "profile_picture": profile_picture,
                        "created_at": created_at.isoformat() if isinstance(created_at, datetime) else str(created_at or ""),
                    }
                )

            tickets_summary = {
                "open_count": open_tickets_count,
                "in_progress_count": in_progress_tickets_count,
                "resolved_today": resolved_tickets_today,
                "recent_tickets": recent_tickets,
            }

            # 5. Birthdays (Today)
            birthdays = []
            for e in employees:
                dob_str = e.get("date_of_birth")
                if dob_str:
                    try:
                        dob = datetime.strptime(dob_str, "%Y-%m-%d")
                        this_year_bday = dob.replace(year=now_utc.year)
                        if this_year_bday < today_start_dt:
                            this_year_bday = dob.replace(year=now_utc.year + 1)
                        days_diff = (this_year_bday - today_start_dt).days
                        if days_diff == 0:
                            birthdays.append({
                                "name": e.get("name"),
                                "date": this_year_bday.strftime("%b %d"),
                                "days_until": days_diff,
                                "profile_picture": e.get("profile_picture"),
                            })
                    except Exception:
                        pass

            # 6. HR Alerts (Probation Ending, Upcoming Exits, Work Anniversaries)
            probation_ending = []
            upcoming_exits = []
            work_anniversaries = []
            for e in employees:
                conf_date = e.get("confirmation_date")
                if conf_date and e.get("status") == "Active":
                    try:
                        conf_dt = datetime.strptime(str(conf_date)[:10], "%Y-%m-%d")
                        days_remaining = (conf_dt - today_start_dt).days
                        if 0 <= days_remaining <= 30:
                            probation_ending.append({
                                "id": str(e.get("id") or ""),
                                "name": e.get("name"),
                                "department": e.get("department"),
                                "designation": e.get("designation"),
                                "confirmation_date": str(conf_date)[:10],
                                "days_remaining": days_remaining,
                                "profile_picture": e.get("profile_picture"),
                            })
                    except Exception:
                        pass

                last_day = e.get("last_working_day")
                if last_day or e.get("status") == "Notice Period":
                    try:
                        days_remaining = (
                            (datetime.strptime(str(last_day)[:10], "%Y-%m-%d") - today_start_dt).days
                            if last_day
                            else None
                        )
                        if days_remaining is None or 0 <= days_remaining <= 30:
                            upcoming_exits.append({
                                "id": str(e.get("id") or ""),
                                "name": e.get("name"),
                                "department": e.get("department"),
                                "designation": e.get("designation"),
                                "resignation_date": e.get("resignation_date"),
                                "last_working_day": str(last_day)[:10] if last_day else None,
                                "days_remaining": days_remaining,
                                "profile_picture": e.get("profile_picture"),
                            })
                    except Exception:
                        pass

                doj_str = e.get("date_of_joining")
                if doj_str:
                    try:
                        doj = datetime.strptime(str(doj_str)[:10], "%Y-%m-%d")
                        this_year_anniv = doj.replace(year=now_utc.year)
                        if this_year_anniv < today_start_dt:
                            this_year_anniv = doj.replace(year=now_utc.year + 1)
                        days_until = (this_year_anniv - today_start_dt).days
                        years_completed = this_year_anniv.year - doj.year
                        if 0 <= days_until <= 30 and years_completed >= 1:
                            work_anniversaries.append({
                                "name": e.get("name"),
                                "date": this_year_anniv.strftime("%Y-%m-%d"),
                                "days_until": days_until,
                                "years_completed": years_completed,
                                "profile_picture": e.get("profile_picture"),
                            })
                    except Exception:
                        pass

            alerts_summary = {
                "probation_ending": sorted(probation_ending, key=lambda x: x["days_remaining"]),
                "upcoming_exits": sorted(
                    upcoming_exits,
                    key=lambda x: x["days_remaining"] if x["days_remaining"] is not None else 999,
                ),
                "work_anniversaries": sorted(work_anniversaries, key=lambda x: x["days_until"]),
            }

            # 7. Upcoming Holidays
            upcoming_holidays_list = [
                {
                    "name": h.get("name"),
                    "date": h.get("date"),
                    "days_until": (datetime.strptime(h.get("date"), "%Y-%m-%d") - today_start_dt).days,
                    "type": h.get("holiday_type"),
                }
                for h in upcoming_holidays
            ]

            data = {
                "type": "admin",
                "today": today_metrics,
                "month": month_metrics,
                "year": year_metrics,
                "leave_requests": leave_requests_summary,
                "wfh_requests": wfh_requests_summary,
                "tickets": tickets_summary,
                "alerts": alerts_summary,
                "birthdays": sorted(birthdays, key=lambda x: x["days_until"]),
                "upcoming_holidays": upcoming_holidays_list,
            }
            return data, None
        except Exception as e:
            traceback.print_exc()
            return None, str(e)

    @staticmethod
    async def get_employee_dashboard_data(current_user: dict) -> Tuple[Optional[dict], Optional[str]]:
        try:
            company_now = await get_company_now()
            today_str = company_now.strftime("%Y-%m-%d")
            all_holidays, upcoming_holidays = await DashboardService._get_holidays(today_str)

            if True:
                # --- EMPLOYEE DASHBOARD ---
                employee_id = current_user.get("employee_no_id")
                if not employee_id:
                    return None, "No employee profile linked"

                emp_doc = await employees_collection.find_one({"employee_no_id": employee_id, "is_deleted": {"$ne": True}})
                if not emp_doc:
                    return None, "Employee profile not found"

                emp_profile = normalize(emp_doc)
                for k in ["hashed_password", "password"]:
                    emp_profile.pop(k, None)

                # Greeting Logic
                hour = company_now.hour
                greeting_text = "Good Morning"
                period = "Morning"
                if 12 <= hour < 17:
                    greeting_text = "Good Afternoon"
                    period = "Afternoon"
                elif hour >= 17:
                    greeting_text = "Good Evening"
                    period = "Evening"

                first_name = emp_profile.get("first_name", emp_profile.get("name", "there"))
                greeting_text = f"{greeting_text}, {first_name}"

                motivational_quotes = {
                    "Morning": [
                        "Let's make today count!",
                        "Ready to achieve great things?",
                        "Rise and shine!",
                        "Today is a fresh start."
                    ],
                    "Afternoon": [
                        "Hope your day is going well.",
                        "Keep up the great momentum!",
                        "You're doing great.",
                        "Halfway through the day!"
                    ],
                    "Evening": [
                        "Time to unwind soon.",
                        "Great work today!",
                        "Rest and recharge.",
                        "Have a wonderful evening."
                    ]
                }
                message = random.choice(motivational_quotes.get(period, ["Have a great day!"]))
                greeting_obj = {"greeting_text": greeting_text, "message": message}

                # Work Hours & Attendance Metrics
                today_dt = company_now.replace(tzinfo=None)
                start_of_month = today_dt.replace(day=1).strftime("%Y-%m-%d")
                today_str = today_dt.strftime("%Y-%m-%d")
                start_of_week = (today_dt - timedelta(days=today_dt.weekday())).strftime("%Y-%m-%d")

                emp_ids_to_query = [str(emp_doc["_id"])]
                if emp_doc.get("employee_no_id"):
                    emp_ids_to_query.append(emp_doc.get("employee_no_id"))

                month_attendance = await attendance_collection.find({
                    "employee_id": {"$in": emp_ids_to_query},
                    "date": {"$gte": start_of_month},
                    "is_deleted": {"$ne": True}
                }).to_list(length=None)
                att_map = {a.get("date"): a for a in month_attendance}

                def daterange(start_date, end_date):
                    for n in range(int((end_date - start_date).days) + 1):
                        yield start_date + timedelta(n)

                start_date_obj = datetime.strptime(start_of_month, "%Y-%m-%d")
                current_date_obj = datetime.strptime(today_str, "%Y-%m-%d")

                present_days = 0
                absent_days = 0
                late_days = 0
                half_day_days = 0
                permission_days = 0
                hours_today = 0.0
                hours_week = 0.0
                hours_month = 0.0

                leave_types_raw = await leave_types_collection.find({"is_deleted": {"$ne": True}}).to_list(length=None)
                leave_types = [normalize(lt) for lt in leave_types_raw]

                my_leaves_raw = await leave_requests_collection.find({"employee_id": str(emp_doc.get("_id")), "is_deleted": {"$ne": True}}).to_list(length=None)
                my_leaves = [normalize(l) for l in my_leaves_raw]

                leaves_this_month = 0.0
                leave_date_map = {}
                for l in my_leaves:
                    if l.get("status") == "Approved":
                        if l.get("start_date") >= start_of_month:
                            leaves_this_month += float(l.get("total_days", 0))

                        l_start = datetime.strptime(l.get("start_date"), "%Y-%m-%d")
                        l_end = datetime.strptime(l.get("end_date"), "%Y-%m-%d")
                        for d in daterange(l_start, l_end):
                            leave_date_map[d.strftime("%Y-%m-%d")] = "Leave"

                month_holidays = set()
                for h in all_holidays:
                    h_date = h.get("date")
                    if h_date >= start_of_month and h_date <= today_str and h.get("status") == "Active":
                        month_holidays.add(h_date)

                total_working_days_elapsed = 0
                emp_weekly_off = emp_doc.get("weekly_off", [6])

                for single_date in daterange(start_date_obj, current_date_obj):
                    d_str = single_date.strftime("%Y-%m-%d")
                    is_weekly_off = single_date.weekday() in emp_weekly_off
                    is_holiday = d_str in month_holidays

                    if not is_weekly_off and not is_holiday:
                        att_record = att_map.get(d_str)
                        is_leave = leave_date_map.get(d_str) == "Leave"

                        increment_total = True
                        if d_str == today_str and not att_record and not is_leave:
                            increment_total = False

                        if increment_total:
                            total_working_days_elapsed += 1

                        if att_record:
                            status = att_record.get("status", "Present")
                            att_status = (att_record.get("attendance_status") or "").lower()
                            if status in ["Present", "Late", "Half Day"] or att_record.get("is_late"):
                                present_days += 1
                            elif status == "Absent":
                                absent_days += 1

                            if att_record.get("is_late") or status == "Late" or att_status == "late":
                                late_days += 1

                            if att_record.get("is_half_day") or status == "Half Day" or att_status == "half day":
                                half_day_days += 1

                            if att_record.get("is_permission") or att_status == "permission":
                                permission_days += 1

                            wh = float(att_record.get("total_work_hours", 0))
                            hours_month += wh
                            if d_str == today_str:
                                hours_today += wh
                            if d_str >= start_of_week:
                                hours_week += wh
                        elif is_leave:
                            pass
                        else:
                            if d_str != today_str:
                                absent_days += 1

                work_hours = {
                    "today": round(hours_today, 1),
                    "this_week": round(hours_week, 1),
                    "this_month": round(hours_month, 1)
                }

                attendance_metrics = {
                    "present_days": present_days,
                    "on_time_days": present_days - late_days,
                    "absent_days": absent_days,
                    "late_days": late_days,
                    "half_day_days": half_day_days,
                    "permission_days": permission_days,
                    "holiday_days": len(month_holidays),
                    "leave_days": leaves_this_month,
                    "total_working_days": total_working_days_elapsed
                }

                # Task Metrics
                my_tasks_raw = await tasks_collection.find({"assigned_to": str(emp_doc["_id"]), "is_deleted": {"$ne": True}}).to_list(length=None)
                my_tasks = [normalize(t) for t in my_tasks_raw]

                task_metric_counts = {
                    "total_assigned": len(my_tasks),
                    "pending": 0,
                    "in_progress": 0,
                    "completed": 0,
                    "overdue": 0
                }

                for t in my_tasks:
                    status = t.get("status")
                    if status in ["Completed", "Done"]:
                        task_metric_counts["completed"] += 1
                    elif status == "In Progress":
                        task_metric_counts["in_progress"] += 1
                    else:
                        task_metric_counts["pending"] += 1

                    if t.get("end_date") and t.get("end_date") < today_str and status not in ["Completed", "Done"]:
                        task_metric_counts["overdue"] += 1

                # Projects
                all_projects_raw = await projects_collection.find({"is_deleted": {"$ne": True}}).to_list(length=None)
                all_projects = [normalize(p) for p in all_projects_raw]
                emp_oid = str(emp_doc["_id"])
                my_projects = []
                for p in all_projects:
                    members = p.get("team_member_ids", [])
                    leaders = p.get("team_leader_ids", [])
                    managers = p.get("project_manager_ids", [])

                    role = None
                    if emp_oid in managers:
                        role = "Project Manager"
                    elif emp_oid in leaders:
                        role = "Team Leader"
                    elif emp_oid in members:
                        role = "Team Member"

                    if role:
                        my_projects.append({
                            "name": p.get("name"),
                            "role": role,
                            "status": p.get("status"),
                            "deadline": p.get("end_date"),
                            "logo": p.get("logo")
                        })

                # Birthdays
                all_employees_raw = await employees_collection.find({"is_deleted": {"$ne": True}}).limit(1000).to_list(length=1000)
                all_employees = [normalize(e) for e in all_employees_raw]
                birthdays = []
                today_date = company_now.replace(tzinfo=None)
                for e in all_employees:
                    dob_str = e.get("date_of_birth")
                    if dob_str:
                        try:
                            dob = datetime.strptime(dob_str, "%Y-%m-%d")
                            this_year_bday = dob.replace(year=today_date.year)
                            today_midnight = today_date.replace(hour=0, minute=0, second=0, microsecond=0)
                            if this_year_bday < today_midnight:
                                this_year_bday = dob.replace(year=today_date.year + 1)

                            days_diff = (this_year_bday - today_midnight).days
                            if days_diff == 0:
                                birthdays.append({
                                    "name": e.get("name"),
                                    "date": this_year_bday.strftime("%b %d"),
                                    "profile_picture": e.get("profile_picture")
                                })
                        except Exception:
                            pass

                birthdays.sort(key=lambda x: x.get("date"))

                # Leave Insights
                leave_insights = {
                    "total_allotted": 0,
                    "total_used": 0,
                    "total_pending": 0,
                    "total_available": 0,
                    "details": []
                }

                leave_used_map = {}
                leave_pending_map = {}
                for l in my_leaves:
                    lt_id = str(l.get("leave_type_id"))
                    status = l.get("status")
                    days = float(l.get("total_days", 0))
                    if status == "Approved":
                        leave_used_map[lt_id] = leave_used_map.get(lt_id, 0) + days
                        leave_insights["total_used"] += days
                    elif status == "Pending":
                        leave_pending_map[lt_id] = leave_pending_map.get(lt_id, 0) + days
                        leave_insights["total_pending"] += days

                for lt in leave_types:
                    lt_id = str(lt.get("id"))
                    allowance = float(lt.get("number_of_days", 0))
                    used = leave_used_map.get(lt_id, 0)
                    available = allowance - used

                    leave_insights["total_allotted"] += allowance
                    leave_insights["total_available"] += available

                    leave_insights["details"].append({
                        "id": lt_id,
                        "type": lt.get("name"),
                        "code": lt.get("code"),
                        "total": allowance,
                        "used": used,
                        "available": max(0, available),
                        "pending": leave_pending_map.get(lt_id, 0)
                    })

                data = {
                    "type": "employee",
                    "greeting": greeting_obj,
                    "profile": emp_profile,
                    "work_hours": work_hours,
                    "attendance_metrics": attendance_metrics,
                    "projects": my_projects,
                    "task_metrics": task_metric_counts,
                    "upcoming_holidays": upcoming_holidays,
                    "birthdays": birthdays,
                    "leave_insights": leave_insights,
                    "blogs": await DashboardService._get_latest_blogs(1)
                }
                return data, None

        except Exception as e:
            traceback.print_exc()
            return None, str(e)
