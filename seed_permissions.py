import asyncio
import os
import sys
from datetime import datetime

# Add the parent directory to sys.path
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

from dotenv import load_dotenv

load_dotenv()

from app.database import (
    permissions_collection,
    roles_collection,
    role_permissions_collection,
)
from bson import ObjectId


PERMISSIONS_DATA = [
    {"code": "dashboard:view", "name": "View Dashboard", "module": "Dashboard", "description": "Can access dashboard and analytics summary"},
    {"code": "employee:view", "name": "View Employees", "module": "Employee", "description": "Can view employee directories and profiles"},
    {"code": "nda:view", "name": "View NDA", "module": "Employee", "description": "Can view employee NDA records and status"},
    {"code": "onboarding:view", "name": "View Onboarding", "module": "Employee", "description": "Can view employee onboarding checklists and progress"},
    {"code": "offboarding:view", "name": "View Offboarding", "module": "Employee", "description": "Can view employee offboarding checklists and progress"},
    {"code": "attendance:view", "name": "View Attendance", "module": "Attendance", "description": "Can view all employees' attendance logs and history"},
    {"code": "my_attendance:view", "name": "View My Attendance", "module": "Attendance", "description": "Can view own attendance logs and history"},
    {"code": "attendance:access", "name": "Attendance Access (Manage)", "module": "Attendance", "description": "Can manage and review attendance and overtime requests"},
    {"code": "own_leave:view", "name": "View Own Leaves", "module": "Leave", "description": "Can view own leave requests and balances"},
    {"code": "all_leave:view", "name": "View All Leaves", "module": "Leave", "description": "Can view all team leave requests"},
    {"code": "all_leave:access", "name": "All Leave Access (Manage)", "module": "Leave", "description": "Can approve, reject, and manage all team leave requests"},
    {"code": "leave_type:view", "name": "View Leave Types", "module": "Leave", "description": "Can view and configure leave types, entitlements, and rules"},
    {"code": "expense:view", "name": "View Expenses", "module": "Expense", "description": "Can view expense claims and reports"},
    {"code": "asset:view", "name": "View Assets", "module": "Asset", "description": "Can view company assets and inventory"},
    {"code": "project:view", "name": "View Projects", "module": "Project", "description": "Can view projects"},
    {"code": "client:view", "name": "View Clients", "module": "Client", "description": "Can view clients and vendors"},
    {"code": "task:view", "name": "View Tasks", "module": "Task", "description": "Can view project tasks"},
    {"code": "document:view", "name": "View Documents", "module": "Document", "description": "Can view company documents and policies"},
    {"code": "document:access", "name": "Document Access (Manage)", "module": "Document", "description": "Can upload, edit, and delete company documents"},
    {"code": "feedback:view", "name": "View Feedback", "module": "Feedback", "description": "Can view feedback entries"},
    {"code": "shift:view", "name": "View Shifts", "module": "Shift", "description": "Can view shifts"},
    {"code": "settings:view", "name": "View Settings", "module": "Settings", "description": "Can view general organization settings"},
    {"code": "role:view", "name": "View Roles", "module": "Role", "description": "Can view roles and permissions configuration"},
    {"code": "user:view", "name": "View Users", "module": "User", "description": "Can view and manage user accounts"},
    {"code": "own_wfh:view", "name": "View Own WFH", "module": "WFH", "description": "Can view own Work From Home requests"},
    {"code": "all_wfh:view", "name": "View All WFH", "module": "WFH", "description": "Can view all team Work From Home requests"},
    {"code": "all_wfh:access", "name": "All WFH Access (Manage)", "module": "WFH", "description": "Can approve, reject, and manage all team Work From Home requests"},
    {"code": "goal:view", "name": "View Goals", "module": "Goal", "description": "Can view own assigned goals and log progress updates"},
    {"code": "goal:access", "name": "Goal Access (Manage)", "module": "Goal", "description": "Can create, assign, edit, delete, and review employee goals"},
    {"code": "fyro:view", "name": "View Fyro", "module": "Fyro", "description": "Can access and use Fyro AI assistant"},
    {"code": "blog:view", "name": "View Blog", "module": "Blog", "description": "Can view blog posts"},
    {"code": "blog:access", "name": "Manage Blog", "module": "Blog", "description": "Can create, edit, and delete blog posts"},
    {"code": "career:view", "name": "View Careers", "module": "Career", "description": "Can view career job postings"},
    {"code": "career:access", "name": "Manage Careers", "module": "Career", "description": "Can create, edit, and delete career job postings"},
    {"code": "ticket:view", "name": "View Tickets", "module": "Ticket", "description": "Can view support tickets"},
    {"code": "ticket:access", "name": "Manage Tickets", "module": "Ticket", "description": "Can manage and resolve support tickets"},
]


async def seed():
    print("=" * 60)
    print("Seeding View-Only Permissions (FLEETGLIDE Architecture)")
    print("=" * 60)

    now = datetime.utcnow()
    valid_codes = [p["code"] for p in PERMISSIONS_DATA]

    # 1. Soft-delete any permission that is not in the view-only list
    deactivated = await permissions_collection.update_many(
        {"code": {"$nin": valid_codes}, "is_deleted": {"$ne": True}},
        {"$set": {"is_deleted": True, "deleted_at": now}}
    )
    print(f"Deactivated {deactivated.modified_count} non-view permissions.")

    all_perm_ids = []
    inserted_count = 0
    updated_count = 0

    # 2. Upsert view permissions
    for item in PERMISSIONS_DATA:
        existing = await permissions_collection.find_one({"code": item["code"]})
        if existing:
            await permissions_collection.update_one(
                {"_id": existing["_id"]},
                {"$set": {
                    "name": item["name"],
                    "module": item["module"],
                    "description": item["description"],
                    "is_deleted": False,
                    "deleted_at": None,
                    "updated_at": now
                }}
            )
            all_perm_ids.append(str(existing["_id"]))
            updated_count += 1
        else:
            doc = {
                "code": item["code"],
                "name": item["name"],
                "module": item["module"],
                "description": item["description"],
                "is_deleted": False,
                "deleted_at": None,
                "created_at": now,
                "updated_at": now
            }
            res = await permissions_collection.insert_one(doc)
            all_perm_ids.append(str(res.inserted_id))
            inserted_count += 1

    print(f"View Permissions: {inserted_count} created, {updated_count} active/updated.")

    # 3. Clean up role_permissions linking to deactivated permissions
    await role_permissions_collection.update_many(
        {"permission_id": {"$nin": all_perm_ids}, "is_deleted": {"$ne": True}},
        {"$set": {"is_deleted": True, "deleted_at": now}}
    )

    # 4. Ensure 'admin' and 'super_admin' roles exist and link the same permissions to both
    excluded_admin_docs = await permissions_collection.find(
        {"code": {"$in": ["own_leave:view", "own_wfh:view"]}, "is_deleted": {"$ne": True}}
    ).to_list(length=10)
    excluded_admin_ids = {str(d["_id"]) for d in excluded_admin_docs}
    admin_perm_ids = [pid for pid in all_perm_ids if pid not in excluded_admin_ids]

    for role_name, role_desc in [
        ("admin", "Administrator with full access"),
        ("super_admin", "Super Administrator with full access"),
    ]:
        role_doc = await roles_collection.find_one({
            "name": {"$regex": f"^{role_name}$", "$options": "i"},
            "is_deleted": {"$ne": True}
        })

        if not role_doc:
            new_role = {
                "name": role_name,
                "description": role_desc,
                "is_deleted": False,
                "deleted_at": None,
                "created_at": now,
                "updated_at": now
            }
            res = await roles_collection.insert_one(new_role)
            role_doc = {"_id": res.inserted_id}
            print(f"\nCreated {role_name} role ({res.inserted_id}).")

        role_id = str(role_doc["_id"])
        print(f"\nLinking {len(admin_perm_ids)} permissions to {role_name} role ({role_id})...")

        await role_permissions_collection.update_many(
            {"role_id": role_id, "is_deleted": {"$ne": True}},
            {"$set": {"is_deleted": True, "deleted_at": now}}
        )

        role_links = [{
            "role_id": role_id,
            "permission_id": pid,
            "is_deleted": False,
            "deleted_at": None,
            "created_at": now,
            "updated_at": now
        } for pid in admin_perm_ids]

        if role_links:
            await role_permissions_collection.insert_many(role_links)
        print(f"{role_name} role permissions successfully linked!")

    # 5. Link baseline permissions for employee role (Additive only - does NOT overwrite custom assigned permissions)
    employee_role = await roles_collection.find_one({
        "name": {"$regex": "^employee$", "$options": "i"},
        "is_deleted": {"$ne": True}
    })

    if employee_role:
        emp_role_id = str(employee_role["_id"])
        employee_codes = {
            "dashboard:view",
            "my_attendance:view",
            "own_leave:view",
            "task:view",
            "own_wfh:view",
            "goal:view",
            "fyro:view",
            "blog:view",
            "ticket:view",
        }

        emp_perm_docs = await permissions_collection.find({
            "code": {"$in": list(employee_codes)},
            "is_deleted": {"$ne": True}
        }).to_list(length=None)

        # Find existing active permissions for employee role so we never overwrite/delete
        existing_emp_links = await role_permissions_collection.find({
            "role_id": emp_role_id,
            "is_deleted": {"$ne": True}
        }).to_list(length=None)
        existing_pid_set = {str(link.get("permission_id")) for link in existing_emp_links}

        # Only insert permissions that the employee role doesn't already have
        new_emp_links = []
        for p in emp_perm_docs:
            pid = str(p["_id"])
            if pid not in existing_pid_set:
                new_emp_links.append({
                    "role_id": emp_role_id,
                    "permission_id": pid,
                    "is_deleted": False,
                    "deleted_at": None,
                    "created_at": now,
                    "updated_at": now
                })

        if new_emp_links:
            await role_permissions_collection.insert_many(new_emp_links)
            print(f"Employee role: Added {len(new_emp_links)} new permissions without resetting existing assignments.")
        else:
            print("Employee role: All baseline permissions already present; existing assignments kept intact.")


    print("\n" + "=" * 60)
    print("Seed process completed successfully!")
    print("=" * 60)


if __name__ == "__main__":
    asyncio.run(seed())
