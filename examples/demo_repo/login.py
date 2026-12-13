"""Tiny login module the Phase 3 demo's code-reader sub-agent reads."""

MIN_PASSWORD_LENGTH = 8


def login(username: str, password: str) -> str:
    if not username:
        raise ValueError("username is required")
    if not password:
        raise ValueError("password is required")  # PROJ-1: this used to crash with an empty password
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError("password too short")
    return f"session-for-{username}"
