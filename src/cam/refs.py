"""Parsing of entity references.

A reference names a version of a prompt, skill or agent:

* ``name``         -> the version the ``prod`` label points at
* ``name@staging`` -> the version the ``staging`` label points at
* ``name:7``       -> version 7, pinned
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from cam.errors import InvalidRefError

DEFAULT_LABEL = "prod"

NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,63}$")
LABEL_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_REF_RE = re.compile(
    r"^(?P<name>[a-z][a-z0-9-]{0,63})(?:@(?P<label>[a-z][a-z0-9_-]{0,31})|:(?P<version>[1-9][0-9]*))?$"
)


@dataclass(frozen=True, slots=True)
class Ref:
    name: str
    label: str | None = None
    version: int | None = None

    @property
    def pinned(self) -> bool:
        return self.version is not None

    def __str__(self) -> str:
        if self.version is not None:
            return f"{self.name}:{self.version}"
        return f"{self.name}@{self.label or DEFAULT_LABEL}"


def parse_ref(text: str) -> Ref:
    m = _REF_RE.match(text.strip())
    if not m:
        raise InvalidRefError(
            f"invalid reference {text!r}; expected 'name', 'name@label' or 'name:<version>'"
        )
    version = m.group("version")
    if version is not None:
        return Ref(m.group("name"), version=int(version))
    return Ref(m.group("name"), label=m.group("label") or DEFAULT_LABEL)


def check_name(kind: str, name: str) -> None:
    if not NAME_RE.match(name):
        raise InvalidRefError(
            f"invalid {kind} name {name!r}: use lowercase letters, digits and '-', starting with a letter"
        )


def check_label(label: str) -> None:
    if not LABEL_RE.match(label):
        raise InvalidRefError(
            f"invalid label {label!r}: use lowercase letters, digits, '_' and '-', starting with a letter"
        )
