"""copilot-agent-manager: agents, tools, skills and prompts for the Copilot SDK, stored in Postgres."""

from cam.errors import (
    AlreadyExistsError,
    CamError,
    ImmutableVersionError,
    InvalidRefError,
    NotFoundError,
    SchemaOutOfDateError,
    ValidationFailedError,
)
from cam.manager import AgentManager
from cam.registry.tools import RegisteredTool, ToolRegistry, default_registry, tool
from cam.settings import CamSettings

__version__ = "0.1.0"

__all__ = [
    "AgentManager",
    "AlreadyExistsError",
    "CamError",
    "CamSettings",
    "ImmutableVersionError",
    "InvalidRefError",
    "NotFoundError",
    "RegisteredTool",
    "SchemaOutOfDateError",
    "ToolRegistry",
    "ValidationFailedError",
    "__version__",
    "default_registry",
    "tool",
]
