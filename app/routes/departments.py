from fastapi import APIRouter, Depends
from app.models import DepartmentCreate, DepartmentUpdate
from app.services.api.department import DepartmentService
from app.helper.response_helper import success_response, error_response
from app.auth import verify_token, get_current_user
from app.helper.department_scope import get_accessible_department_ids

router = APIRouter(prefix="/departments", tags=["departments"], dependencies=[Depends(verify_token)])


@router.post("/create")
async def create_department(department: DepartmentCreate):
    data, error = await DepartmentService.create(department)
    if error:
        return error_response(message=f"Failed to create department: {error}", status_code=500)
    return success_response(message="Department created successfully", data=data, status_code=201)


@router.get("/all")
async def get_departments():
    data, error = await DepartmentService.list()
    if error:
        return error_response(message=f"Failed to fetch departments: {error}", status_code=500)
    return success_response(message="Departments fetched successfully", data=data)


@router.get("/nested")
async def get_nested_departments(current_user: dict = Depends(get_current_user)):
    data, error = await DepartmentService.list_nested()
    if error:
        return error_response(message=f"Failed to fetch nested departments: {error}", status_code=500)

    accessible_dept_ids = get_accessible_department_ids(current_user)
    if accessible_dept_ids is not None:
        allowed = set(accessible_dept_ids)

        def filter_tree(nodes, parent_allowed=False):
            filtered = []
            for node in nodes:
                node_id = str(node.get("id") or node.get("_id") or "")
                is_allowed = parent_allowed or (node_id in allowed)
                children = filter_tree(node.get("children") or [], parent_allowed=is_allowed)
                if is_allowed or children:
                    filtered.append({**node, "children": children})
            return filtered

        data = filter_tree(data or [])

    return success_response(message="Nested departments fetched successfully", data=data)


@router.get("/{department_id}")
async def get_department(department_id: str):
    data, error = await DepartmentService.get(department_id)
    if error:
        status_code = 404 if "not found" in error.lower() or "invalid" in error.lower() else 500
        return error_response(message=error, status_code=status_code)
    return success_response(message="Department fetched successfully", data=data)


@router.put("/update/{department_id}")
async def update_department(department_id: str, department: DepartmentUpdate):
    data, error = await DepartmentService.update(department_id, department)
    if error:
        status_code = 404 if "not found" in error.lower() or "invalid" in error.lower() else 500
        return error_response(message=error, status_code=status_code)
    return success_response(message="Department updated successfully", data=data)


@router.delete("/delete/{department_id}")
async def delete_department(department_id: str):
    success, error = await DepartmentService.delete(department_id)
    if error:
        status_code = 404 if "not found" in error.lower() or "invalid" in error.lower() else 500
        return error_response(message=error, status_code=status_code)
    return success_response(message="Department deleted successfully", data=[])
