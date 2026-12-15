from datetime import datetime
from typing import List, Optional, Literal
from pydantic import BaseModel, EmailStr, Field


EmploymentType = Literal["full_time", "part_time", "contract", "internship"]
JobStatus = Literal["draft", "open", "closed"]
ApplicationStatus = Literal["applied", "screening", "interview", "offered", "hired", "rejected"]
AttachmentType = Literal["resume", "cover_letter", "portfolio", "other"]


class JobPostingBase(BaseModel):
    title: str = Field(..., min_length=2, max_length=200)
    department_id: Optional[str] = None
    designation_id: Optional[str] = None
    shift_id: Optional[str] = None
    work_mode: Optional[str] = None
    location: Optional[str] = None
    employment_type: EmploymentType = "full_time"
    experience_level: Optional[str] = None
    salary_range: Optional[str] = None
    description: str = Field(..., min_length=10)
    qualification: Optional[str] = None
    requirements: List[str] = Field(default_factory=list)
    closing_date: Optional[datetime] = None


class JobPostingCreate(JobPostingBase):
    status: JobStatus = "draft"


class JobPostingUpdate(BaseModel):
    title: Optional[str] = Field(None, min_length=2, max_length=200)
    department_id: Optional[str] = None
    designation_id: Optional[str] = None
    shift_id: Optional[str] = None
    work_mode: Optional[str] = None
    location: Optional[str] = None
    employment_type: Optional[EmploymentType] = None
    experience_level: Optional[str] = None
    salary_range: Optional[str] = None
    description: Optional[str] = Field(None, min_length=10)
    qualification: Optional[str] = None
    requirements: Optional[List[str]] = None
    closing_date: Optional[datetime] = None


class JobPostingStatusUpdate(BaseModel):
    status: JobStatus


class JobPostingResponse(JobPostingBase):
    id: str
    status: JobStatus
    created_by: str
    created_at: datetime
    updated_at: datetime
    application_count: Optional[int] = None


class CareerAttachmentBase(BaseModel):
    attachment_type: AttachmentType = "resume"
    file_name: str
    file_url: str
    mime_type: str
    file_size: int = Field(..., ge=0)


class CareerAttachmentResponse(CareerAttachmentBase):
    id: str
    application_id: str
    job_id: str
    created_at: datetime


class JobApplicationBase(BaseModel):
    applicant_name: str = Field(..., min_length=2, max_length=150)
    email: EmailStr
    phone: str = Field(..., min_length=5, max_length=30)
    cover_letter: Optional[str] = None
    portfolio_url: Optional[str] = None
    linkedin_url: Optional[str] = None


class JobApplicationCreate(JobApplicationBase):
    attachments: List[CareerAttachmentBase] = Field(default_factory=list)


class JobApplicationStatusUpdate(BaseModel):
    status: ApplicationStatus
    internal_notes: Optional[str] = None


class JobApplicationResponse(JobApplicationBase):
    id: str
    job_id: str
    attachment_ids: List[str] = Field(default_factory=list)
    attachments: List[CareerAttachmentResponse] = Field(default_factory=list)
    status: ApplicationStatus
    internal_notes: Optional[str] = None
    reviewed_by: Optional[str] = None
    created_at: datetime
    updated_at: datetime
