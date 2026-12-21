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
from cam.pipeline import (
    LeaseLostError,
    PipelineResult,
    PipelineRunError,
    RunBusyError,
    StepResult,
    TransformsMissingError,
    Worker,
)
from cam.registry.tools import RegisteredTool, ToolContext, ToolRegistry, default_registry, tool
from cam.registry.transforms import TransformContext, TransformRegistry, default_transforms, transform
from cam.settings import CamSettings
from cam.specs import PipelineSpec, RetrySpec, StepSpec

__version__ = "0.6.1"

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
    "LeaseLostError",
    "LocalKeyring",
    "NotAuthorizedError",
    "NotFoundError",
    "PipelineResult",
    "PipelineRunError",
    "PipelineSpec",
    "RegisteredTool",
    "RetrySpec",
    "RunBusyError",
    "SchemaOutOfDateError",
    "StepResult",
    "StepSpec",
    "ToolContext",
    "ToolRegistry",
    "TransformContext",
    "TransformRegistry",
    "TransformsMissingError",
    "ValidationFailedError",
    "Worker",
    "__version__",
    "default_registry",
    "default_transforms",
    "generate_key",
    "tool",
    "transform",
]
