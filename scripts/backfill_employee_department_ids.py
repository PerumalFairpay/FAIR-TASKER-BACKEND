"""One-time migration script to backfill department_id and designation_id on employees."""
import asyncio
from app.database import employees_collection, departments_collection, nda_requests_collection


async def backfill():
    departments = await departments_collection.find({"is_deleted": {"$ne": True}}).to_list(length=None)
    parent_by_name = {
        d["name"]: str(d["_id"])
        for d in departments
        if not d.get("parent_id")
    }
    child_by_parent_and_name = {
        (str(d["parent_id"]), d["name"]): str(d["_id"])
        for d in departments
        if d.get("parent_id")
    }

    employees = await employees_collection.find({"is_deleted": {"$ne": True}}).to_list(length=None)
    updated_count = 0

    for emp in employees:
        updates = {}
        dept_name = emp.get("department")
        desig_name = emp.get("designation")

        dept_id = emp.get("department_id") or (parent_by_name.get(dept_name) if dept_name else None)
        if dept_id and not emp.get("department_id"):
            updates["department_id"] = dept_id

        if not emp.get("designation_id") and dept_id and desig_name:
            desig_id = child_by_parent_and_name.get((dept_id, desig_name))
            if desig_id:
                updates["designation_id"] = desig_id

        if updates:
            await employees_collection.update_one({"_id": emp["_id"]}, {"$set": updates})
            updated_count += 1

    print(f"Backfill complete. Updated {updated_count} employee(s).")

    nda_requests = await nda_requests_collection.find({"is_deleted": {"$ne": True}}).to_list(length=None)
    nda_updated = 0
    for nda in nda_requests:
        updates = {}
        dept_name = nda.get("department")
        desig_name = nda.get("designation")

        dept_id = nda.get("department_id") or (parent_by_name.get(dept_name) if dept_name else None)
        if dept_id and not nda.get("department_id"):
            updates["department_id"] = dept_id

        if not nda.get("designation_id") and dept_id and desig_name:
            desig_id = child_by_parent_and_name.get((dept_id, desig_name))
            if desig_id:
                updates["designation_id"] = desig_id

        if updates:
            await nda_requests_collection.update_one({"_id": nda["_id"]}, {"$set": updates})
            nda_updated += 1

    print(f"NDA backfill complete. Updated {nda_updated} NDA request(s).")


if __name__ == "__main__":
    asyncio.run(backfill())
