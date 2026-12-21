from datetime import datetime, timezone
from typing import Optional
from bson import ObjectId
from fastapi import APIRouter, Depends, Query, BackgroundTasks
from app.auth import get_current_user
from app.database import (
    job_postings_collection,
    job_applications_collection,
    career_attachments_collection,
    departments_collection,
)
from app.helper.response_helper import success_response, error_response
from app.services.career_email_service import (
    send_job_application_confirmation_email,
    send_application_status_update_email,
)
from app.models.career import (
    JobPostingCreate,
    JobPostingUpdate,
    JobPostingStatusUpdate,
    JobApplicationCreate,
    JobApplicationStatusUpdate,
)

router = APIRouter(prefix="/careers", tags=["careers"])


def _serialize_doc(doc: dict) -> dict:
    """Convert MongoDB _id to string id."""
    if not doc:
        return doc
    result = dict(doc)
    result["id"] = str(result.pop("_id"))
    return result


def _parse_object_id(id_str: str) -> Optional[ObjectId]:
    try:
        return ObjectId(id_str)
    except Exception:
        return None


async def _enrich_job_posting(doc: dict) -> dict:
    """Attach department_details and designation_details to a job posting."""
    item = _serialize_doc(doc)
    dept_id = item.get("department_id")
    desig_id = item.get("designation_id")

    item["department_details"] = None
    item["designation_details"] = None

    if dept_id:
        dept_oid = _parse_object_id(dept_id)
        if dept_oid:
            dept = await departments_collection.find_one({"_id": dept_oid})
            if dept:
                item["department_details"] = _serialize_doc(dept)

    if desig_id:
        desig_oid = _parse_object_id(desig_id)
        if desig_oid:
            desig = await departments_collection.find_one({"_id": desig_oid})
            if desig:
                item["designation_details"] = _serialize_doc(desig)

    return item


# ---------------------------------------------------------------------------
# Public / Candidate Endpoints
# ---------------------------------------------------------------------------

@router.get("/jobs", summary="List Open Job Postings")
async def list_open_jobs(
    department_id: Optional[str] = Query(None),
    location: Optional[str] = Query(None),
    employment_type: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
):
    query: dict = {"status": "open"}
    if department_id:
        query["department_id"] = department_id
    if location:
        query["location"] = {"$regex": location, "$options": "i"}
    if employment_type:
        query["employment_type"] = employment_type
    if search:
        query["$or"] = [
            {"title": {"$regex": search, "$options": "i"}},
            {"description": {"$regex": search, "$options": "i"}},
        ]

    cursor = job_postings_collection.find(query).sort("created_at", -1).skip(skip).limit(limit)
    jobs = [await _enrich_job_posting(doc) async for doc in cursor]
    total = await job_postings_collection.count_documents(query)
    return success_response(data={"items": jobs, "total": total}, message="Open jobs fetched successfully")


@router.get("/jobs/{job_id}", summary="Get Open Job Posting Details")
async def get_open_job(job_id: str):
    oid = _parse_object_id(job_id)
    if not oid:
        return error_response(message="Invalid job ID", status_code=400)

    job = await job_postings_collection.find_one({"_id": oid, "status": "open"})
    if not job:
        return error_response(message="Job posting not found", status_code=404)

    return success_response(data=await _enrich_job_posting(job), message="Job posting fetched successfully")


@router.post("/jobs/{job_id}/apply", summary="Submit Job Application", status_code=201)
async def apply_for_job(job_id: str, payload: JobApplicationCreate, background_tasks: BackgroundTasks):
    oid = _parse_object_id(job_id)
    if not oid:
        return error_response(message="Invalid job ID", status_code=400)

    job = await job_postings_collection.find_one({"_id": oid, "status": "open"})
    if not job:
        return error_response(message="Job posting not found or not open", status_code=404)

    existing = await job_applications_collection.find_one({"job_id": job_id, "email": payload.email})
    if existing:
        return error_response(message="You have already applied for this job", status_code=400)

    now = datetime.now(timezone.utc)
    app_doc = {
        "job_id": job_id,
        "applicant_name": payload.applicant_name,
        "email": payload.email,
        "phone": payload.phone, 
        "cover_letter": payload.cover_letter,
        "portfolio_url": payload.portfolio_url,
        "linkedin_url": payload.linkedin_url,
        "attachment_ids": [],
        "status": "applied",
        "internal_notes": None,
        "reviewed_by": None,
        "created_at": now,
        "updated_at": now,
    }
    res = await job_applications_collection.insert_one(app_doc)
    application_id = str(res.inserted_id)

    attachment_ids = []
    saved_attachments = []
    for att in payload.attachments:
        att_doc = {
            "application_id": application_id,
            "job_id": job_id,
            "attachment_type": att.attachment_type,
            "file_name": att.file_name,
            "file_url": att.file_url,
            "mime_type": att.mime_type,
            "file_size": att.file_size,
            "created_at": now,
        }
        att_res = await career_attachments_collection.insert_one(att_doc)
        att_id = str(att_res.inserted_id)
        attachment_ids.append(att_id)
        att_doc["_id"] = att_res.inserted_id
        saved_attachments.append(_serialize_doc(att_doc))

    if attachment_ids:
        await job_applications_collection.update_one(
            {"_id": res.inserted_id},
            {"$set": {"attachment_ids": attachment_ids}},
        )

    app_doc["_id"] = res.inserted_id
    app_doc["attachment_ids"] = attachment_ids
    response_data = _serialize_doc(app_doc)
    response_data["attachments"] = saved_attachments

    background_tasks.add_task(
        send_job_application_confirmation_email,
        candidate_name=payload.applicant_name,
        candidate_email=payload.email,
        job_title=job.get("title", "Open Position"),
        location=job.get("location"),
        employment_type=job.get("employment_type"),
        application_id=application_id,
    )

    return success_response(data=response_data, message="Application submitted successfully", status_code=201)


# ---------------------------------------------------------------------------
# Admin / HR Endpoints
# ---------------------------------------------------------------------------

@router.get("/admin/jobs", summary="List All Job Postings (Admin)")
async def list_all_jobs(
    status: Optional[str] = Query(None),
    department_id: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    current_user: dict = Depends(get_current_user),
):
    query: dict = {}
    if status:
        query["status"] = status
    if department_id:
        query["department_id"] = department_id
    if search:
        query["$or"] = [
            {"title": {"$regex": search, "$options": "i"}},
            {"description": {"$regex": search, "$options": "i"}},
        ]

    cursor = job_postings_collection.find(query).sort("created_at", -1).skip(skip).limit(limit)
    jobs = []
    async for doc in cursor:
        item = await _enrich_job_posting(doc)
        item["application_count"] = await job_applications_collection.count_documents({"job_id": item["id"]})
        jobs.append(item)

    total = await job_postings_collection.count_documents(query)
    return success_response(data={"items": jobs, "total": total}, message="Jobs fetched successfully")


@router.post("/jobs", summary="Create Job Posting", status_code=201)
async def create_job_posting(
    payload: JobPostingCreate,
    current_user: dict = Depends(get_current_user),
):
    now = datetime.now(timezone.utc)
    doc = payload.model_dump()
    doc["created_by"] = current_user.get("id") or current_user.get("_id") or ""
    doc["created_at"] = now
    doc["updated_at"] = now

    res = await job_postings_collection.insert_one(doc)
    doc["_id"] = res.inserted_id
    return success_response(data=await _enrich_job_posting(doc), message="Job posting created successfully", status_code=201)


@router.put("/jobs/{job_id}", summary="Update Job Posting")
async def update_job_posting(
    job_id: str,
    payload: JobPostingUpdate,
    current_user: dict = Depends(get_current_user),
):
    oid = _parse_object_id(job_id)
    if not oid:
        return error_response(message="Invalid job ID", status_code=400)

    update_data = {k: v for k, v in payload.model_dump().items() if v is not None}
    if not update_data:
        return error_response(message="No fields provided to update", status_code=400)

    update_data["updated_at"] = datetime.now(timezone.utc)
    res = await job_postings_collection.find_one_and_update(
        {"_id": oid},
        {"$set": update_data},
        return_document=True,
    )
    if not res:
        return error_response(message="Job posting not found", status_code=404)

    return success_response(data=await _enrich_job_posting(res), message="Job posting updated successfully")


@router.patch("/jobs/{job_id}/status", summary="Update Job Posting Status")
async def update_job_status(
    job_id: str,
    payload: JobPostingStatusUpdate,
    current_user: dict = Depends(get_current_user),
):
    oid = _parse_object_id(job_id)
    if not oid:
        return error_response(message="Invalid job ID", status_code=400)

    res = await job_postings_collection.find_one_and_update(
        {"_id": oid},
        {"$set": {"status": payload.status, "updated_at": datetime.now(timezone.utc)}},
        return_document=True,
    )
    if not res:
        return error_response(message="Job posting not found", status_code=404)

    return success_response(data=await _enrich_job_posting(res), message="Job status updated successfully")


@router.delete("/jobs/{job_id}", summary="Delete Job Posting")
async def delete_job_posting(
    job_id: str,
    current_user: dict = Depends(get_current_user),
):
    oid = _parse_object_id(job_id)
    if not oid:
        return error_response(message="Invalid job ID", status_code=400)

    res = await job_postings_collection.delete_one({"_id": oid})
    if res.deleted_count == 0:
        return error_response(message="Job posting not found", status_code=404)

    return success_response(data={"id": job_id}, message="Job posting deleted successfully")


@router.get("/applications", summary="List Job Applications (Admin)")
async def list_applications(
    job_id: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    current_user: dict = Depends(get_current_user),
):
    query: dict = {}
    if job_id:
        query["job_id"] = job_id
    if status:
        query["status"] = status
    if search:
        query["$or"] = [
            {"applicant_name": {"$regex": search, "$options": "i"}},
            {"email": {"$regex": search, "$options": "i"}},
        ]

    cursor = job_applications_collection.find(query).sort("created_at", -1).skip(skip).limit(limit)
    applications = [_serialize_doc(doc) async for doc in cursor]
    total = await job_applications_collection.count_documents(query)
    return success_response(data={"items": applications, "total": total}, message="Applications fetched successfully")


@router.get("/applications/{application_id}", summary="Get Application Details (Admin)")
async def get_application_details(
    application_id: str,
    current_user: dict = Depends(get_current_user),
):
    oid = _parse_object_id(application_id)
    if not oid:
        return error_response(message="Invalid application ID", status_code=400)

    app_doc = await job_applications_collection.find_one({"_id": oid})
    if not app_doc:
        return error_response(message="Application not found", status_code=404)

    att_cursor = career_attachments_collection.find({"application_id": application_id})
    attachments = [_serialize_doc(att) async for att in att_cursor]

    data = _serialize_doc(app_doc)
    data["attachments"] = attachments
    return success_response(data=data, message="Application details fetched successfully")


@router.patch("/applications/{application_id}/status", summary="Update Application Stage/Status (Admin)")
async def update_application_status(
    application_id: str,
    payload: JobApplicationStatusUpdate,
    background_tasks: BackgroundTasks,
    current_user: dict = Depends(get_current_user),
):
    oid = _parse_object_id(application_id)
    if not oid:
        return error_response(message="Invalid application ID", status_code=400)

    update_fields: dict = {
        "status": payload.status,
        "reviewed_by": current_user.get("id") or current_user.get("_id") or "",
        "updated_at": datetime.now(timezone.utc),
    }
    if payload.internal_notes is not None:
        update_fields["internal_notes"] = payload.internal_notes

    res = await job_applications_collection.find_one_and_update(
        {"_id": oid},
        {"$set": update_fields},
        return_document=True,
    )
    if not res:
        return error_response(message="Application not found", status_code=404)

    job_title = "Open Position"
    job_oid = _parse_object_id(str(res.get("job_id") or ""))
    if job_oid:
        job_doc = await job_postings_collection.find_one({"_id": job_oid}, {"title": 1})
        if job_doc and job_doc.get("title"):
            job_title = job_doc["title"]

    background_tasks.add_task(
        send_application_status_update_email,
        candidate_name=res.get("applicant_name", "Candidate"),
        candidate_email=res.get("email", ""),
        job_title=job_title,
        new_status=payload.status,
        application_id=application_id,
    )

    return success_response(data=_serialize_doc(res), message="Application status updated successfully")
