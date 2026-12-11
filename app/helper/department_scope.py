from typing import List, Optional


def get_role_name(current_user: dict) -> str:
    """Safely extract lowercase role name from current_user."""
    role_val = current_user.get("role")
    if isinstance(role_val, dict):
        return str(role_val.get("name", "")).strip().lower()
    return str(role_val or "").strip().lower()


def get_accessible_department_ids(current_user: dict) -> Optional[List[str]]:
    """
    Return department IDs the user is allowed to manage/view at department scope.
    - Returns None for admins (unrestricted access to all departments).
    - Returns list of managed_department_ids for managers.
    - Returns [] for regular employees (no department-wide access).
    """
    if get_role_name(current_user) == "admin":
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
