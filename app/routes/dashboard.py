from fastapi import APIRouter, Depends
from app.auth import get_current_user, verify_token
from app.services.api.dashboard import DashboardService
from app.helper.response_helper import success_response, error_response

router = APIRouter(prefix="/dashboard", tags=["dashboard"], dependencies=[Depends(verify_token)])


def _dashboard_error_status(error: str) -> int:
    err_lower = error.lower()
    if "not found" in err_lower:
        return 404
    if "no employee" in err_lower:
        return 400
    return 500


@router.get("")
async def get_dashboard_data(current_user: dict = Depends(get_current_user)):
    data, error = await DashboardService.get_dashboard_data(current_user)
    if error:
        return error_response(message=error, status_code=_dashboard_error_status(error))
    return success_response(message="Dashboard data fetched successfully", data=data)


@router.get("/admin")
async def get_admin_dashboard_data(current_user: dict = Depends(get_current_user)):
    user_role = DashboardService._extract_role(current_user)
    if user_role not in ["admin", "super_admin"]:
        return error_response(message="Admin access required", status_code=403)
    data, error = await DashboardService.get_admin_dashboard_data(current_user)
    if error:
        return error_response(message=error, status_code=_dashboard_error_status(error))
    return success_response(message="Admin dashboard data fetched successfully", data=data)


@router.get("/employee")
async def get_employee_dashboard_data(current_user: dict = Depends(get_current_user)):
    data, error = await DashboardService.get_employee_dashboard_data(current_user)
    if error:
        return error_response(message=error, status_code=_dashboard_error_status(error))
    return success_response(message="Employee dashboard data fetched successfully", data=data)
