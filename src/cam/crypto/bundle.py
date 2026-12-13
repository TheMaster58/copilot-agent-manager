"""In-memory holder for decrypted secrets. Its repr never shows values."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Any


class SecretBundle(Mapping[str, str]):
    __slots__ = ("_values", "credential_name", "kind", "public")

    def __init__(
        self, credential_name: str, kind: str, values: dict[str, Any], public: dict[str, Any]
    ) -> None:
        self.credential_name = credential_name
        self.kind = kind
        self._values = {k: str(v) for k, v in values.items() if v is not None}
        self.public = dict(public)

    def __getitem__(self, key: str) -> str:
        return self._values[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __repr__(self) -> str:
        return f"SecretBundle({self.credential_name!r}, kind={self.kind!r}, fields={sorted(self._values)})"

    __str__ = __repr__

    def secret_values(self) -> list[str]:
        """Values to scrub from tool output and logs (only those long enough to be meaningful)."""
        return [v for v in self._values.values() if len(v) >= 6]


# Which secret and public fields each credential kind uses.
KIND_FIELDS: Mapping[str, tuple[frozenset[str], frozenset[str]]] = {
    "bearer": (frozenset({"token"}), frozenset()),
    "api_key": (frozenset({"key"}), frozenset({"header_name"})),
    "basic": (frozenset({"password"}), frozenset({"username"})),
    "env": (frozenset(), frozenset({"variables"})),  # any names; 'variables' lists them (set automatically)
    "oauth2_client_credentials": (
        frozenset({"client_secret", "access_token"}),
        frozenset({"client_id", "token_url", "scopes", "audience"}),
    ),
    "oauth2_refresh_token": (
        frozenset({"client_secret", "refresh_token", "access_token"}),
        frozenset({"client_id", "token_url", "scopes"}),
    ),
}

REQUIRED_SECRET: Mapping[str, frozenset[str]] = {
    "bearer": frozenset({"token"}),
    "api_key": frozenset({"key"}),
    "basic": frozenset({"password"}),
    "env": frozenset(),
    "oauth2_client_credentials": frozenset({"client_secret"}),
    "oauth2_refresh_token": frozenset({"refresh_token"}),
}

REQUIRED_PUBLIC: Mapping[str, frozenset[str]] = {
    "bearer": frozenset(),
    "api_key": frozenset(),
    "basic": frozenset({"username"}),
    "env": frozenset(),
    "oauth2_client_credentials": frozenset({"client_id", "token_url"}),
    "oauth2_refresh_token": frozenset({"client_id", "token_url"}),
}


def kind_problems(kind: str, secret: Mapping[str, Any], public: Mapping[str, Any]) -> list[str]:
    if kind not in KIND_FIELDS:
        return [f"unknown credential kind {kind!r}"]
    problems = []
    allowed_secret, allowed_public = KIND_FIELDS[kind]
    if kind == "env":
        if not secret:
            problems.append("an 'env' credential needs at least one variable")
        problems += [
            f"env variable name {k!r} is not valid" for k in secret if not k.replace("_", "a").isalnum()
        ]
    else:
        problems += [
            f"secret field {k!r} is not used by kind {kind!r}" for k in secret if k not in allowed_secret
        ]
    problems += [f"missing secret field {k!r}" for k in sorted(REQUIRED_SECRET[kind]) if not secret.get(k)]
    problems += [
        f"public field {k!r} is not used by kind {kind!r}" for k in public if k not in allowed_public
    ]
    problems += [f"missing public field {k!r}" for k in sorted(REQUIRED_PUBLIC[kind]) if not public.get(k)]
    return problems
