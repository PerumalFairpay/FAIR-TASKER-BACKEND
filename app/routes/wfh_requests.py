from fastapi import APIRouter, BackgroundTasks, Depends, Query, Path
from fastapi.responses import JSONResponse
from typing import Optional
from app.models import WFHRequestCreate, WFHRequestStatusUpdate
from app.services.api.wfh_request import WFHRequestService
from app.services.wfh_email_service import send_wfh_application_email, send_wfh_status_email
from app.services.notification_helper import NotificationHelper
from app.helper.response_helper import success_response, error_response
from app.auth import verify_token, get_current_user
from app.helper.department_scope import filter_records_by_managed_departments, get_accessible_department_ids, can_access_department
from app.utils import normalize

router = APIRouter(
    prefix="/wfh-requests",
    tags=["wfh-requests"],
    dependencies=[Depends(verify_token)]
)


@router.post(
    "/create",
    summary="Submit Work From Home Request",
    description="Allows an authenticated employee to apply for Work From Home (WFH). The employee ID is automatically extracted from their active login token. Prevents past dates and overlapping requests.",
    status_code=201
)
async def create_wfh_request(
    request: WFHRequestCreate,
    background_tasks: BackgroundTasks,
    current_user: dict = Depends(get_current_user)
):
    employee_id = current_user.get("employee_id") or current_user.get("id")
    request.employee_id = employee_id

    data, error = await WFHRequestService.create(request)
    if error:
        status_code = 400 if ("already exists" in error.lower() or "cannot" in error.lower() or "invalid" in error.lower()) else 500
        return error_response(message=error, status_code=status_code)

    employee_email = (data or {}).get("employee_email") or current_user.get("email")
    if employee_email:
        background_tasks.add_task(
            send_wfh_application_email,
            employee_name=(data or {}).get("employee_name") or current_user.get("name") or "Employee",
            employee_email=employee_email,
            request_type=(data or {}).get("request_type") or request.request_type,
            start_date=str((data or {}).get("start_date") or request.start_date),
            end_date=str((data or {}).get("end_date") or request.end_date),
            total_days=(data or {}).get("total_days", 0),
            reason=(data or {}).get("reason") or request.reason,
        )

    emp_name = (data or {}).get("employee_name") or current_user.get("name") or "Employee"
    req_type = (data or {}).get("request_type") or request.request_type
    s_date = str((data or {}).get("start_date") or request.start_date)
    e_date = str((data or {}).get("end_date") or request.end_date)
    total_days = (data or {}).get("total_days", 0)
    NotificationHelper.trigger_role_notification(
        roles=["admin"],
        title="New WFH Request",
        body=f"{emp_name} requested {req_type} ({s_date} to {e_date}, {total_days} day(s)).",
        notification_type="wfh_request",
        data={
            "wfh_request_id": str((data or {}).get("id") or (data or {}).get("_id", "")),
            "status": "Pending",
        },
        url="/wfh-requests",
    )

    return success_response(message="Work From Home request submitted successfully", data=data, status_code=201)


@router.get(
    "/my",
    summary="List My WFH Requests",
    description="Retrieves the logged-in user's own WFH requests.",
)
async def get_my_wfh_requests(
    status: Optional[str] = Query(None, description="Filter by status: 'All', 'Pending', 'Approved', 'Rejected'"),
    page: int = Query(1, ge=1, description="Page number"),
    limit: int = Query(10, ge=1, le=100, description="Items per page"),
    current_user: dict = Depends(get_current_user)
):
    target_emp_id = current_user.get("employee_id") or current_user.get("id")
    result, error = await WFHRequestService.get_all(
        employee_id=str(target_emp_id) if target_emp_id else None,
        status=status,
        page=page,
        limit=limit
    )
    if error:
        return error_response(message=error, status_code=500)

    items = result.get("data", [])
    for item in items:
        if not item.get("is_show"):
            item.pop("approved_reason", None)

    return JSONResponse(
        status_code=200,
        content={
            "success": True,
            "message": "WFH requests retrieved successfully",
            "data": normalize(items),
            "meta": normalize(result.get("meta", {})),
            "metrics": normalize(result.get("metrics", {}))
        }
    )


@router.get(
    "/all",
    summary="List WFH Requests with Metrics",
    description="Retrieves a list of WFH requests along with summary metrics (total, pending, approved, rejected). If called by an Employee, it automatically restricts results to their own requests. Admins and HR can see all or filter by employee.",
)
async def get_wfh_requests(
    id: Optional[str] = Query(None, description="Optional employee MongoDB ObjectId to filter requests (Admin/HR only)"),
    status: Optional[str] = Query(None, description="Filter by status: 'All', 'Pending', 'Approved', 'Rejected'"),
    page: int = Query(1, ge=1, description="Page number"),
    limit: int = Query(10, ge=1, le=100, description="Items per page"),
    current_user: dict = Depends(get_current_user)
):
    role_val = current_user.get("role")
    user_role = (role_val.get("name", "") if isinstance(role_val, dict) else str(role_val or "")).lower()

    if user_role == "employee":
        id = current_user.get("employee_id") or current_user.get("id")

    result, error = await WFHRequestService.get_all(
        employee_id=id,
        status=status,
        page=page,
        limit=limit
    )
    if error:
        return error_response(message=error, status_code=500)

    items = result.get("data", [])

    if user_role == "employee":
        for item in items:
            if not item.get("is_show"):
                item.pop("approved_reason", None)

    records = normalize(items)
    if user_role != "employee":
        records = await filter_records_by_managed_departments(current_user, records)
        if user_role != "admin":
            own_emp_id = str(current_user.get("employee_id") or "")
            if own_emp_id:
                records = [r for r in records if str(r.get("employee_id", "")) != own_emp_id]

    return JSONResponse(
        status_code=200,
        content={
            "success": True,
            "message": "WFH requests retrieved successfully",
            "data": records,
            "meta": normalize(result.get("meta", {})),
            "metrics": normalize(result.get("metrics", {}))
        }
    )


@router.get(
    "/{wfh_id}",
    summary="Get WFH Request Details",
    description="Fetches full details of a single Work From Home request by its ID, including employee details and review history."
)
async def get_wfh_request_by_id(
    wfh_id: str = Path(..., description="The MongoDB ObjectId of the WFH request", example="6741b61c8a149b25d0123456"),
    current_user: dict = Depends(get_current_user)
):
    data, error = await WFHRequestService.get_by_id(wfh_id)
    if error:
        status_code = 404 if "not found" in error.lower() or "invalid" in error.lower() else 500
        return error_response(message=error, status_code=status_code)

    role_val = current_user.get("role")
    user_role = (role_val.get("name", "") if isinstance(role_val, dict) else str(role_val or "")).lower()
    if user_role == "employee" and data and not data.get("is_show"):
        data.pop("approved_reason", None)

    return success_response(message="WFH request details retrieved successfully", data=data)


@router.patch(
    "/status/{wfh_id}",
    summary="Review & Approve/Reject WFH Request",
    description="Admin/HR action to Approve or Reject a WFH request. **CRITICAL SIDE-EFFECT**: When approved, the employee's `work_mode` in `employees_collection` is automatically changed to `'Remote'`."
)
async def update_wfh_status(
    wfh_id: str = Path(..., description="The MongoDB ObjectId of the WFH request", example="6741b61c8a149b25d0123456"),
    status_update: WFHRequestStatusUpdate = ...,
    background_tasks: BackgroundTasks = None,
    current_user: dict = Depends(get_current_user)
):
    role_val = current_user.get("role")
    user_role = (role_val.get("name", "") if isinstance(role_val, dict) else str(role_val or "")).lower()
    user_perms = current_user.get("permissions", [])

    is_admin_or_hr = user_role in ["admin", "super_admin", "hr"]
    has_approval_perm = (
        "all_wfh:access" in user_perms
        or "all_leave:access" in user_perms
        or "wfh:access" in user_perms
        or "leave:access" in user_perms
        or "attendance:access" in user_perms
    )

    if not is_admin_or_hr and not has_approval_perm:
        return error_response(message="Only administrators or authorized managers can approve or reject WFH requests.", status_code=403)

    if get_accessible_department_ids(current_user) is not None:
        from app.database import wfh_requests_collection, employees_collection
        from bson import ObjectId

        if not ObjectId.is_valid(wfh_id):
            return error_response(message="Invalid WFH request ID", status_code=400)
        wfh_doc = await wfh_requests_collection.find_one({"_id": ObjectId(wfh_id), "is_deleted": {"$ne": True}})
        if not wfh_doc:
            return error_response(message="WFH request not found", status_code=404)
        if str(wfh_doc.get("employee_id", "")) == str(current_user.get("employee_id", "")):
            return error_response(message="You cannot approve or reject your own WFH request.", status_code=403)
        emp_doc = await employees_collection.find_one({"_id": ObjectId(str(wfh_doc.get("employee_id", ""))), "is_deleted": {"$ne": True}})
        if not emp_doc or not (
            can_access_department(current_user, emp_doc.get("department_id"))
            or can_access_department(current_user, emp_doc.get("designation_id"))
        ):
            return error_response(message="You can only manage WFH requests for your assigned departments.", status_code=403)

    reviewer_name = current_user.get("name") or current_user.get("email") or str(current_user.get("_id"))
    data, error = await WFHRequestService.update_status(
        wfh_id=wfh_id,
        status_update=status_update,
        reviewed_by=reviewer_name
    )
    if error:
        status_code = 404 if "not found" in error.lower() or "invalid" in error.lower() else 400
        return error_response(message=error, status_code=status_code)

    emp_details = (data or {}).get("employee_details") or {}
    employee_email = (data or {}).get("employee_email") or emp_details.get("email")
    if background_tasks and employee_email:
        background_tasks.add_task(
            send_wfh_status_email,
            employee_name=(data or {}).get("employee_name") or emp_details.get("name") or "Employee",
            employee_email=employee_email,
            request_type=(data or {}).get("request_type") or "WFH",
            start_date=str((data or {}).get("start_date") or ""),
            end_date=str((data or {}).get("end_date") or ""),
            status=status_update.status,
            rejection_reason=status_update.rejection_reason,
        )

    normalized_status = status_update.status.lower()
    if normalized_status in ("approved", "rejected"):
        status_label = "Approved" if normalized_status == "approved" else "Rejected"
        req_type = (data or {}).get("request_type") or "WFH"
        notif_body = (
            f"Your {req_type} request ({(data or {}).get('start_date', '')} to {(data or {}).get('end_date', '')}) "
            f"has been {status_label.lower()}."
        )
        if normalized_status == "rejected" and status_update.rejection_reason:
            notif_body += f" Reason: {status_update.rejection_reason}"
        elif normalized_status == "approved" and status_update.approved_reason and status_update.is_show:
            notif_body += f" Notes: {status_update.approved_reason}"

        NotificationHelper.trigger_employee_notification(
            employee_id=str((data or {}).get("employee_id", "")) or None,
            email=employee_email,
            title=f"WFH Request {status_label}",
            body=notif_body,
            notification_type=f"wfh_request_{normalized_status}",
            data={
                "wfh_request_id": str((data or {}).get("id") or (data or {}).get("_id", wfh_id)),
                "status": status_label,
            },
            url="/wfh-requests",
        )

    msg = f"WFH request {status_update.status} successfully"
    if status_update.status == "Approved":
        msg += " and employee work mode updated to Remote."

    return success_response(message=msg, data=data)


@router.delete(
    "/delete/{wfh_id}",
    summary="Delete / Cancel WFH Request",
    description="Allows employees to cancel/withdraw their own pending WFH request, or enables Admins to remove any WFH request record."
)
async def delete_wfh_request(
    wfh_id: str = Path(..., description="The MongoDB ObjectId of the WFH request to delete", example="6741b61c8a149b25d0123456"),
    current_user: dict = Depends(get_current_user)
):
    role_val = current_user.get("role")
    user_role = (role_val.get("name", "") if isinstance(role_val, dict) else str(role_val or "")).lower()
    user_id = str(current_user.get("_id", ""))

    success, error = await WFHRequestService.delete(wfh_id=wfh_id, user_role=user_role, user_id=user_id)
    if error:
        status_code = 404 if "not found" in error.lower() or "invalid" in error.lower() else 400
        return error_response(message=error, status_code=status_code)

    return success_response(message="WFH request removed successfully", data=[])
