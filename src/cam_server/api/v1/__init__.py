"""Version 1 of the REST API, mounted at ``/api/v1``.

Every router added here inherits the problem+json error responses below.
"""

from __future__ import annotations

from fastapi import APIRouter

from cam_server.api.v1 import meta
from cam_server.openapi import problem_responses

router = APIRouter(prefix="/api/v1", responses=problem_responses(500))
router.include_router(meta.router)

__all__ = ["router"]
