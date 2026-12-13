"""Exception types raised by cam. All inherit from :class:`CamError`."""

from __future__ import annotations


class CamError(Exception):
    """Base class for every error cam raises on purpose."""


class SchemaOutOfDateError(CamError):
    """The database schema is behind the migrations shipped with this package."""


class NotFoundError(CamError):
    """A named entity (application, prompt, agent, ...) does not exist."""

    def __init__(self, kind: str, name: str, detail: str = "") -> None:
        self.kind = kind
        self.name = name
        msg = f"{kind} {name!r} not found"
        super().__init__(f"{msg}: {detail}" if detail else msg)


class AlreadyExistsError(CamError):
    """An entity with this name already exists in the application."""

    def __init__(self, kind: str, name: str) -> None:
        self.kind = kind
        self.name = name
        super().__init__(f"{kind} {name!r} already exists")


class InvalidRefError(CamError):
    """A reference string such as ``name@label`` or ``name:3`` could not be parsed."""


class ValidationFailedError(CamError):
    """Publishing or saving was refused. ``problems`` lists every reason found."""

    def __init__(self, subject: str, problems: list[str]) -> None:
        self.subject = subject
        self.problems = problems
        lines = "\n".join(f"  - {p}" for p in problems)
        super().__init__(f"{subject} failed validation:\n{lines}")


class ImmutableVersionError(CamError):
    """Attempt to change a version that is no longer a draft."""


class NotAuthorizedError(CamError):
    """The acting principal lacks the role this action needs."""


class CredentialError(CamError):
    """A credential could not be stored, opened or refreshed."""


class DiscoveryError(CamError):
    """An MCP server could not be reached or listed."""
