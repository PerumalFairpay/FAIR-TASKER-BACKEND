import os
from bson import ObjectId
from dotenv import load_dotenv
from pymongo import MongoClient

load_dotenv()

MONGO_URI = os.getenv("DATABASE_URL") or os.getenv("MONGO_URI") or os.getenv("MONGODB_URI")
DB_NAME = os.getenv("DATABASE_NAME") or os.getenv("DB_NAME")

USER_ID = "6b1183a42e5d50023292d0ac"
EMPLOYEE_ROLE_ID = "6a0c84a14fc822fd4f8f451e"


def main():
    if not MONGO_URI:
        raise ValueError("DATABASE_URL / MONGO_URI / MONGODB_URI is not set in environment")

    client = MongoClient(MONGO_URI)
    db = client[DB_NAME] if DB_NAME else client.get_default_database()

    result = db.users.update_one(
        {"_id": ObjectId(USER_ID)},
        {"$set": {"role_id": ObjectId(EMPLOYEE_ROLE_ID)}},
    )

    print(f"Matched: {result.matched_count}, Modified: {result.modified_count}")


if __name__ == "__main__":
    main()
