from passlib.context import CryptContext

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

def verify_password(plain_password, hashed_password):
    return pwd_context.verify(plain_password, hashed_password)


def get_password_hash(password):
    return pwd_context.hash(password)

from bson import ObjectId
from datetime import datetime, timezone
from typing import Optional, Union
from zoneinfo import ZoneInfo


def utc_now() -> datetime:
    """Return current UTC time as a naive datetime for MongoDB storage."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def utc_now_iso() -> str:
    """Return current UTC time as an ISO-8601 string with 'Z' suffix."""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def resolve_timezone(tz_name: Optional[str]) -> ZoneInfo:
    """Resolve an IANA timezone name, falling back to UTC on invalid input."""
    try:
        return ZoneInfo(tz_name or "UTC")
    except Exception:
        return ZoneInfo("UTC")


async def get_company_timezone_name() -> str:
    """Fetch the configured company timezone name from system_configurations."""
    from app.database import system_configurations_collection

    try:
        config = await system_configurations_collection.find_one({"key": "company_timezone"})
        if config and config.get("value"):
            return str(config["value"])
    except Exception:
        pass
    return "UTC"


async def get_company_timezone() -> ZoneInfo:
    """Return the configured company ZoneInfo, falling back to UTC."""
    return resolve_timezone(await get_company_timezone_name())


async def get_company_now() -> datetime:
    """Return the current datetime in the configured company timezone."""
    tz = await get_company_timezone()
    return datetime.now(tz)


def parse_to_utc_datetime(
    value: Union[str, datetime], default_tz_name: Optional[str] = None
) -> datetime:
    """Parse a datetime or ISO/timestamp string and convert it to aware UTC."""
    if isinstance(value, datetime):
        dt = value
    else:
        raw = str(value).strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = None
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
                try:
                    dt = datetime.strptime(raw, fmt)
                    break
                except ValueError:
                    continue
        if dt is None:
            raise ValueError(f"Unsupported datetime format: {value}")

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=resolve_timezone(default_tz_name))
    return dt.astimezone(timezone.utc)


def to_utc_iso(
    value: Optional[Union[str, datetime]], default_tz_name: Optional[str] = None
) -> Optional[str]:
    """Normalize a datetime or timestamp string to a UTC ISO-8601 'Z' string."""
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return value
    return parse_to_utc_datetime(value, default_tz_name).isoformat().replace("+00:00", "Z")

def normalize(data):
    """
    Recursively converts _id to id, ObjectId to str, and datetime to isoformat 
    so that the data can be JSON serialized.
    """
    if isinstance(data, list):
        return [normalize(item) for item in data]
    
    if isinstance(data, dict):
        new_dict = {}
        # Special handling for _id -> id at the top level of the dict
        # but also handles nested _id if they exist
        for k, v in data.items():
            key = "id" if k == "_id" else k
            new_dict[key] = normalize(v)
        return new_dict
    
    if isinstance(data, ObjectId):
        return str(data)
    
    if isinstance(data, datetime):
        if data.tzinfo is None:
            return data.isoformat() + "Z"
        return data.isoformat()
    
    return data

def get_employee_basic_details(employee_data: dict) -> dict:
    """
    Extracts only the basic details required for listing/attendance views.
    Filters out sensitive and unnecessary heavy fields.
    """
    if not employee_data:
        return None
        
    return {
        "id": str(employee_data.get("id")) if employee_data.get("id") else str(employee_data.get("_id", "")),
        "first_name": employee_data.get("first_name", ""),
        "last_name": employee_data.get("last_name", ""),
        "name": employee_data.get("name", ""),
        "email": employee_data.get("email", ""),
        "designation": employee_data.get("designation"),
        "department": employee_data.get("department"),
        "profile_picture": employee_data.get("profile_picture"),
        "status": employee_data.get("status"),
        "employee_no_id": employee_data.get("employee_no_id", ""), 
    }
