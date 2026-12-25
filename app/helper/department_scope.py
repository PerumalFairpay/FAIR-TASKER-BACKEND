from typing import List, Optional

ADMIN_ROLES = {"admin", "super_admin"}


def get_role_name(current_user: dict) -> str:
    """Safely extract lowercase role name from current_user."""
    role_val = current_user.get("role")
    if isinstance(role_val, dict):
        return str(role_val.get("name", "")).strip().lower()
    return str(role_val or "").strip().lower()


def is_admin_role(current_user: dict) -> bool:
    """Return True if current_user has an admin or super_admin role."""
    return get_role_name(current_user) in ADMIN_ROLES


def get_accessible_department_ids(current_user: dict) -> Optional[List[str]]:
    """
    Return department IDs the user is allowed to manage/view at department scope.
    - Returns None for admins (unrestricted access to all departments).
    - Returns list of managed_department_ids for managers.
    - Returns [] for regular employees (no department-wide access).
    """
    if is_admin_role(current_user):
        return None

    managed = current_user.get("managed_department_ids") or []
    return [str(dept_id) for dept_id in managed if dept_id]


def can_access_department(current_user: dict, department_id: Optional[str]) -> bool:
    """Check whether current_user can access/manage a record in department_id."""
    accessible = get_accessible_department_ids(current_user)
    if accessible is None:
        return True
    if not department_id:
        return False
    return str(department_id) in accessible


async def filter_records_by_managed_departments(
    current_user: dict,
    records: list,
    employee_id_key: str = "employee_id",
) -> list:
    """Filter a list of records to only employees in current_user's managed departments."""
    accessible_dept_ids = get_accessible_department_ids(current_user)
    if accessible_dept_ids is None:
        return records

    from app.database import employees_collection
    dept_emps = await employees_collection.find(
        {
            "$or": [
                {"department_id": {"$in": accessible_dept_ids}},
                {"designation_id": {"$in": accessible_dept_ids}},
            ],
            "is_deleted": {"$ne": True},
        },
        {"_id": 1},
    ).to_list(length=None)
    allowed_emp_ids = {str(e["_id"]) for e in dept_emps}
    own_emp_id = current_user.get("employee_id")
    if own_emp_id:
        allowed_emp_ids.add(str(own_emp_id))

    return [
        r for r in records
        if str(r.get(employee_id_key, "")) in allowed_emp_ids
    ]
