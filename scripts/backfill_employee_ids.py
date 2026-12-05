"""
Idempotent backfill script to:
1. Populate `users.employee_id` with canonical `str(employees._id)` where missing.
2. Normalize `attendance.employee_id` from `users._id` or `employee_no_id` to `str(employees._id)`
   (skipping if a record for the canonical employee_id + date already exists).

Usage (inside backend container / environment):
    python -m scripts.backfill_employee_ids
"""

import asyncio
from app.database import users_collection, employees_collection, attendance_collection


async def backfill():
    employees = await employees_collection.find({"is_deleted": {"$ne": True}}).to_list(length=None)

    by_no_id = {}
    by_email = {}
    for emp in employees:
        emp_id = str(emp["_id"])
        if emp.get("employee_no_id"):
            by_no_id[str(emp["employee_no_id"])] = emp_id
        if emp.get("email"):
            by_email[str(emp["email"]).strip().lower()] = emp_id

    users = await users_collection.find({"is_deleted": {"$ne": True}}).to_list(length=None)
    users_updated = 0
    user_to_emp = {}

    for u in users:
        emp_id = u.get("employee_id")
        if not emp_id:
            if u.get("employee_no_id") and str(u["employee_no_id"]) in by_no_id:
                emp_id = by_no_id[str(u["employee_no_id"])]
            elif u.get("email") and str(u["email"]).strip().lower() in by_email:
                emp_id = by_email[str(u["email"]).strip().lower()]

            if emp_id:
                await users_collection.update_one(
                    {"_id": u["_id"]},
                    {"$set": {"employee_id": emp_id}},
                )
                users_updated += 1

        if emp_id:
            user_to_emp[str(u["_id"])] = str(emp_id)

    # Normalize attendance.employee_id -> canonical employees._id
    alias_to_emp = {**by_no_id, **user_to_emp}
    att_updated = 0
    att_skipped_duplicates = 0

    if alias_to_emp:
        records = await attendance_collection.find(
            {"employee_id": {"$in": list(alias_to_emp.keys())}, "is_deleted": {"$ne": True}}
        ).to_list(length=None)

        for rec in records:
            old_id = str(rec.get("employee_id") or "")
            canonical_id = alias_to_emp.get(old_id)
            if not canonical_id or canonical_id == old_id:
                continue

            dup = await attendance_collection.find_one({
                "employee_id": canonical_id,
                "date": rec.get("date"),
                "is_deleted": {"$ne": True},
            })
            if dup:
                att_skipped_duplicates += 1
                continue

            await attendance_collection.update_one(
                {"_id": rec["_id"]},
                {"$set": {"employee_id": canonical_id}},
            )
            att_updated += 1

    print(
        f"Backfill complete: users_updated={users_updated}, "
        f"attendance_updated={att_updated}, attendance_duplicates_skipped={att_skipped_duplicates}"
    )


if __name__ == "__main__":
    asyncio.run(backfill())
