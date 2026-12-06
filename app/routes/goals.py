from typing import List, Optional
from fastapi import APIRouter, Depends, File, Form, Query, UploadFile
from fastapi.responses import JSONResponse

from app.auth import get_current_user, require_permission, verify_token
from app.helper.file_handler import file_handler
from app.helper.response_helper import error_response, success_response
from app.utils import normalize
from app.models.goal import (
    GoalAttachment,
    GoalCreate,
    GoalProgressUpdate,
    GoalReviewUpdate,
    GoalUpdate,
)
from app.services.api.goal import GoalService
from app.services.notification_helper import NotificationHelper

router = APIRouter(
    prefix="/goals",
    tags=["goals"],
    dependencies=[Depends(verify_token)],
)


@router.post("/", status_code=201)
async def create_goal(
    payload: GoalCreate,
    current_user: dict = Depends(require_permission("goal:access")),
):
    assigner_id = str(current_user.get("id") or "")
    assigner_name = (
        current_user.get("name")
        or current_user.get("username")
        or current_user.get("email")
        or "Admin"
    )

    goal, error = await GoalService.create(payload, assigner_id=assigner_id)
    if error:
        is_validation = any(
            k in error.lower()
            for k in ("invalid date", "end date", "employee must be selected")
        )
        return error_response(
            message=error,
            status_code=400 if is_validation else 500,
        )

    NotificationHelper.trigger_assignee_notification(
        assignee_ids=[payload.employee_id],
        title="New Performance Goal Assigned",
        body=f"{assigner_name} assigned you the goal \"{payload.title}\" ({payload.start_date} to {payload.end_date}).",
        notification_type="goal_assigned",
        data={
            "goal_id": (goal or {}).get("id"),
            "assigned_by": assigner_id,
        },
        url="/goals",
        exclude_user_id=assigner_id,
    )

    return success_response(
        message="Goal assigned successfully",
        data=goal,
        status_code=201,
    )


@router.get("/")
async def list_goals(
    scope: Optional[str] = Query(None, description="Optional 'mine' to fetch only current user's goals"),
    employee_id: Optional[str] = Query(None, description="Filter by employee_id (Admin/Manager only)"),
    status: Optional[str] = Query(None, description="Filter by status: not_started, in_progress, completed, overdue"),
    category: Optional[str] = Query(None, description="Filter by category"),
    search: Optional[str] = Query(None, description="Search title, description, or milestones"),
    page: int = Query(1, ge=1, description="Page number"),
    limit: int = Query(12, ge=1, le=100, description="Items per page"),
    current_user: dict = Depends(get_current_user),
):
    goals, meta, metrics, error = await GoalService.list(
        current_user=current_user,
        scope=scope,
        employee_id=employee_id,
        status=status,
        category=category,
        search=search,
        page=page,
        limit=limit,
    )
    if error:
        return error_response(message=f"Failed to fetch goals: {error}", status_code=500)

    return JSONResponse(
        status_code=200,
        content={
            "success": True,
            "message": "Goals fetched successfully",
            "data": normalize(goals),
            "meta": meta,
            "metrics": metrics,
        },
    )


@router.get("/{goal_id}")
async def get_goal_detail(
    goal_id: str,
    current_user: dict = Depends(get_current_user),
):
    goal, error, status_code = await GoalService.get_by_id(goal_id, current_user)
    if error:
        return error_response(message=error, status_code=status_code)

    return success_response(
        message="Goal details fetched successfully",
        data=goal,
    )


@router.put("/{goal_id}")
async def update_goal(
    goal_id: str,
    payload: GoalUpdate,
    current_user: dict = Depends(require_permission("goal:access")),
):
    goal, error, status_code = await GoalService.update(goal_id, payload)
    if error:
        return error_response(message=error, status_code=status_code)

    return success_response(
        message="Goal updated successfully",
        data=goal,
    )


@router.patch("/{goal_id}/progress")
async def update_goal_progress(
    goal_id: str,
    progress: float = Form(...),
    note: str = Form(...),
    milestone_id: Optional[str] = Form(None),
    status: Optional[str] = Form(None),
    resource_url: Optional[str] = Form(None),
    attachments: List[UploadFile] = File([]),
    current_user: dict = Depends(get_current_user),
):
    uploaded_attachments: List[GoalAttachment] = []
    if attachments:
        for file in attachments:
            if hasattr(file, "filename") and file.filename:
                uploaded = await file_handler.upload_file(file, subfolder="goals")
                uploaded_attachments.append(
                    GoalAttachment(
                        file_name=file.filename,
                        file_url=uploaded["url"],
                        file_type=getattr(file, "content_type", None),
                    )
                )

    payload = GoalProgressUpdate(
        milestone_id=milestone_id or None,
        progress=progress,
        status=status or None,
        note=note,
        resource_url=resource_url or None,
        attachments=uploaded_attachments,
    )

    goal, checkin, error, status_code = await GoalService.update_progress(
        goal_id=goal_id,
        progress_in=payload,
        current_user=current_user,
    )
    if error:
        return error_response(message=error, status_code=status_code)

    assigner_id = str((goal or {}).get("assigned_by") or "")
    updater_id = str(current_user.get("id") or "")
    updater_name = (
        current_user.get("name")
        or current_user.get("username")
        or current_user.get("email")
        or "Employee"
    )
    if assigner_id and assigner_id != updater_id:
        milestone_part = (
            f" ({checkin.get('milestone_title')}: {checkin.get('new_milestone_progress')}%)"
            if checkin and checkin.get("milestone_title")
            else ""
        )
        NotificationHelper.trigger_user_notification(
            user_ids=[assigner_id],
            title="Goal Progress Updated",
            body=f"{updater_name} updated \"{goal.get('title', 'Goal')}\" to {goal.get('progress', 0)}%{milestone_part}.",
            notification_type="goal_progress_updated",
            data={"goal_id": goal_id, "progress": goal.get("progress", 0)},
            url="/goals",
        )

    return success_response(
        message="Progress updated successfully",
        data=goal,
    )


@router.patch("/{goal_id}/review")
async def review_goal(
    goal_id: str,
    payload: GoalReviewUpdate,
    current_user: dict = Depends(require_permission("goal:access")),
):
    reviewer_id = str(current_user.get("id") or "")
    goal, error, status_code = await GoalService.add_review(
        goal_id=goal_id,
        review_in=payload,
        reviewer_id=reviewer_id,
    )
    if error:
        return error_response(message=error, status_code=status_code)

    emp_id = (goal or {}).get("employee_id")
    if emp_id:
        NotificationHelper.trigger_employee_notification(
            employee_id=str(emp_id),
            title="Goal Review Submitted",
            body=f"Your goal \"{(goal or {}).get('title', 'Goal')}\" was reviewed ({payload.review_status.replace('_', ' ').title()}).",
            notification_type="goal_reviewed",
            data={"goal_id": goal_id, "review_status": payload.review_status},
            url="/goals",
        )

    return success_response(
        message="Goal review saved successfully",
        data=goal,
    )


@router.delete("/{goal_id}")
async def delete_goal(
    goal_id: str,
    current_user: dict = Depends(require_permission("goal:access")),
):
    ok, error, status_code = await GoalService.delete(goal_id)
    if not ok:
        return error_response(message=error or "Failed to delete goal", status_code=status_code)

    return success_response(message="Goal deleted successfully")
