import asyncio
from pymongo import AsyncMongoClient
import os
from dotenv import load_dotenv
from app.utils import get_password_hash
from datetime import datetime

# Load environment variables
load_dotenv()

# Database Config
DATABASE_URL = os.getenv("DATABASE_URL", "mongodb://localhost:27017")

# Only replace 'db' with 'localhost' if we are NOT running inside a docker container
if not os.path.exists('/.dockerenv') and "mongodb://db:" in DATABASE_URL:
    DATABASE_URL = DATABASE_URL.replace("mongodb://db:", "mongodb://localhost:")
    
DATABASE_NAME = os.getenv("DATABASE_NAME", "fairpay_hrm_db")

admin_data = {
    "email": "admin@fairpay.com",
    "password": "admin123", # Will be hashed
    "name": "Super Admin",
    "first_name": "Super",
    "last_name": "Admin",
    "role": "admin",
    "employee_id": "ADMIN001", # Ensure this matches schema requirements if any
    "employee_no_id": "ADMIN001",
    "mobile": "0000000000",
    "status": "Active",
    "permissions": [], # Admin role usually implies all permissions, but explicitly empty here as role handles it
    "created_at": datetime.utcnow(),
    "is_verified": True
}

async def seed_admin():
    client = AsyncMongoClient(DATABASE_URL)
    db = client[DATABASE_NAME]
    users_collection = db["users"]
    roles_collection = db["roles"]
    
    print(f"Connecting to {DATABASE_URL}...")
    print(f"Target Database: {DATABASE_NAME}")

    admin_role = await roles_collection.find_one({
        "name": {"$regex": "^admin$", "$options": "i"},
        "is_deleted": {"$ne": True}
    })
    admin_role_id = str(admin_role["_id"]) if admin_role else ""

    # Check if admin already exists
    existing_admin = await users_collection.find_one({"email": admin_data["email"]})
    
    if existing_admin:
        if admin_role_id and existing_admin.get("role_id") != admin_role_id:
            await users_collection.update_one(
                {"_id": existing_admin["_id"]},
                {"$set": {"role_id": admin_role_id}}
            )
            print(f"Updated Admin user role_id to {admin_role_id}")
        else:
            print(f"Admin user already exists: {admin_data['email']}")
    else:
        # Pydantic model validation would happen in API, here we manually construct
        # We need to ensure we hash the password
        hashed_pwd = get_password_hash(admin_data["password"])
        
        new_admin = admin_data.copy()
        new_admin["hashed_password"] = hashed_pwd
        del new_admin["password"] # Remove plain text password
        
        # Add necessary default fields that might be expected
        new_admin["attendance_id"] = "ADMIN001"
        if admin_role_id:
            new_admin["role_id"] = admin_role_id
        
        result = await users_collection.insert_one(new_admin)
        print(f"Admin user created successfully with ID: {result.inserted_id}")
        print(f"Password: {admin_data['password']}")

    await client.close()

if __name__ == "__main__":
    asyncio.run(seed_admin())
