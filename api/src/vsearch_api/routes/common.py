from bson import ObjectId
from bson.errors import InvalidId
from fastapi import HTTPException


def parse_oid(value: str) -> ObjectId:
    try:
        return ObjectId(value)
    except (InvalidId, TypeError):
        raise HTTPException(404, "video not found") from None
