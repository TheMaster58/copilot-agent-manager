"""copilot-agent-manager: agents, tools, skills and prompts for the Copilot SDK, stored in Postgres."""

from cam.crypto.keys import KeyProvider, LocalKeyring, generate_key
from cam.errors import (
    AlreadyExistsError,
    CamError,
    CredentialError,
    DiscoveryError,
    ImmutableVersionError,
    InvalidRefError,
    NotAuthorizedError,
    NotFoundError,
    SchemaOutOfDateError,
    ValidationFailedError,
)
from cam.manager import AgentManager
from cam.registry.tools import RegisteredTool, ToolRegistry, default_registry, tool
from cam.settings import CamSettings

__version__ = "0.2.0"

__all__ = [
    "AgentManager",
    "AlreadyExistsError",
    "CamError",
    "CamSettings",
    "CredentialError",
    "DiscoveryError",
    "ImmutableVersionError",
    "InvalidRefError",
    "KeyProvider",
    "LocalKeyring",
    "NotAuthorizedError",
    "NotFoundError",
    "RegisteredTool",
    "SchemaOutOfDateError",
    "ToolRegistry",
    "ValidationFailedError",
    "__version__",
    "default_registry",
    "generate_key",
    "tool",
]
