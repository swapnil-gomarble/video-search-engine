from fastapi import APIRouter, Request
from pydantic import BaseModel, Field
from vsearch_common.db import get_async_db
from vsearch_common.models import Facet

from ..search import run_search
from ..storage import presign_get

router = APIRouter(tags=["search"])


class Filters(BaseModel):
    environment: list[str] = Field(default_factory=list, max_length=20)
    action: list[str] = Field(default_factory=list, max_length=20)
    object: list[str] = Field(default_factory=list, max_length=20)


class SearchRequest(BaseModel):
    filters: Filters = Field(default_factory=Filters)
    q: str | None = Field(default=None, max_length=500)
    page: int = Field(default=1, ge=1)
    pageSize: int = Field(default=10, ge=1, le=50)


@router.post("/search")
async def search(req: SearchRequest, request: Request) -> dict:
    registry = await request.app.state.registry.get()
    filters = {f: [n for n in getattr(req.filters, f.value) if n.strip()] for f in Facet}
    return await run_search(
        get_async_db(),
        registry,
        filters=filters,
        q=req.q,
        page=req.page,
        page_size=req.pageSize,
        presign=presign_get,
    )
