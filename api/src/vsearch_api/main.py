"""FastAPI app. Run: uv run uvicorn vsearch_api.main:app --reload --port 8000"""

import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .registry import RegistryHolder
from .routes import search, tags, uploads, videos
from .settings import get_api_settings

logging.basicConfig(level=logging.INFO)


def create_app() -> FastAPI:
    app = FastAPI(title="Video Search API", version="0.1.0")
    app.state.registry = RegistryHolder()
    app.add_middleware(
        CORSMiddleware,
        allow_origins=get_api_settings().cors_origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/health")
    async def health() -> dict:
        return {"ok": True}

    for r in (uploads.router, videos.router, tags.router, search.router):
        app.include_router(r)
    return app


app = create_app()
