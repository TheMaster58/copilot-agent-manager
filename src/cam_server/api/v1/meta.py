"""What this server is: lets a frontend check it talks to a compatible backend."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel, Field

import cam
from cam.db import migrate

router = APIRouter(tags=["meta"])


class ServerInfo(BaseModel):
    service: Literal["cam-server"] = "cam-server"
    version: str = Field(description="copilot-agent-manager package version")
    api_version: Literal["v1"] = "v1"
    schema_head: str = Field(description="Database migration this server needs")


@router.get("/meta", summary="Server version and API version")
async def server_info() -> ServerInfo:
    return ServerInfo(version=cam.__version__, schema_head=migrate.head_revision())
