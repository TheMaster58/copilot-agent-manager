"""The documented examples run exactly as written, on a fresh database.

Code blocks are read from README.md and docs/guide.md at test time, so changing an example without
keeping it working fails the build.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import asyncpg
import pytest
from sqlalchemy.engine import make_url

from cam import generate_key

ROOT = Path(__file__).resolve().parent.parent


def blocks(text: str, lang: str) -> list[str]:
    return re.findall(rf"```{lang}\n(.*?)```", text, flags=re.S)


def section(path: Path, heading: str) -> str:
    """The text of one ``## heading`` section of ``path``."""
    text = path.read_text("utf-8")
    start = text.index(f"## {heading}\n")
    end = text.find("\n## ", start + 3)
    return text[start : end if end > 0 else None]


@pytest.fixture
async def fresh_dsn(dsn: str) -> AsyncIterator[str]:
    url = make_url(dsn)
    name = f"cam_docs_{uuid.uuid4().hex[:8]}"
    admin = url.set(drivername="postgresql").render_as_string(hide_password=False)
    conn = await asyncpg.connect(admin)
    try:
        await conn.execute(f'CREATE DATABASE "{name}"')
    finally:
        await conn.close()
    yield url.set(drivername="postgresql", database=name).render_as_string(hide_password=False)
    conn = await asyncpg.connect(admin)
    try:
        await conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    finally:
        await conn.close()


def sh(script: str, cwd: Path, env: dict[str, str], stdin: str = "") -> str:
    proc = subprocess.run(["bash", "-euo", "pipefail", "-c", script], cwd=cwd, env=env, input=stdin,
                          capture_output=True, text=True, timeout=300)  # fmt: skip
    assert proc.returncode == 0, (
        f"{script}\n--- stdout\n{proc.stdout[-3000:]}\n--- stderr\n{proc.stderr[-3000:]}"
    )
    return proc.stdout


def test_cam_cli_is_on_path() -> None:
    assert shutil.which("cam"), "the cam CLI must be installed in the test environment"


async def test_documented_examples_run_as_written(fresh_dsn: str, tmp_path: Path) -> None:
    env = {**os.environ, "CAM_DSN": fresh_dsn, "COLUMNS": "200", "PYTHONWARNINGS": "ignore"}
    env.pop("CAM_ACTOR", None)
    env["PATH"] = f"{Path(sys.executable).parent}{os.pathsep}{env['PATH']}"  # `python` is this interpreter
    readme = ROOT / "README.md"

    # README "Install": the shell lines after pip (the package is already installed here).
    install = blocks(section(readme, "Install"), "bash")[0]
    sh("\n".join(ln for ln in install.splitlines() if ln.startswith("cam ")), tmp_path, env)

    # README "Quick start (YAML)".
    quick = section(readme, "Quick start (YAML)")
    (tmp_path / "cam.yaml").write_text(blocks(quick, "yaml")[0], "utf-8")
    out = sh(blocks(quick, "bash")[0], tmp_path, env)
    assert "code-reader" in out and "prod -> code-reader v1" in out

    # README "Quick start (Python)".
    (tmp_path / "quick.py").write_text(blocks(section(readme, "Quick start (Python)"), "python")[0], "utf-8")
    out = sh(f"{sys.executable} quick.py", tmp_path, env)
    assert out.strip().endswith("planner 1 published")

    # Guide "MCP servers, tool limits and credentials": the whole shell block, top to bottom.
    shutil.copy(ROOT / "examples" / "mcp" / "issues_server.py", tmp_path / "server.py")
    mcp = blocks(section(ROOT / "docs" / "guide.md", "MCP servers, tool limits and credentials"), "bash")[0]
    env["CAM_MASTER_KEYS"] = f"v1:{generate_key()}"  # "put the output in CAM_MASTER_KEYS"
    out = sh(mcp, tmp_path, env, stdin="demo-docs-secret-123\n")  # the hidden prompt of `cam secrets put`
    rows = {ln.split("│")[2].strip(): ln for ln in out.splitlines() if ln.count("│") > 4 and "issues" in ln}
    assert "allowed (admin override)" in rows["add_comment"]
    assert "not_allowed" in rows["delete_issue"]
    assert "allowed" in rows["get_issue"]


def test_names_used_in_the_guide_exist() -> None:
    import cam
    from cam.testing import FakeCopilotClient

    assert FakeCopilotClient
    for name in (
        "AgentManager",
        "PipelineSpec",
        "StepSpec",
        "RetrySpec",
        "TransformContext",
        "transform",
        "tool",
    ):
        assert hasattr(cam, name), name
    am_methods = ("run_agent", "stream_agent")
    pipeline_methods = ("apply", "run", "start", "approve", "cancel", "result", "worker", "execute")
    assert all(hasattr(cam.AgentManager, n) for n in am_methods)
    from cam.manager import PipelineFacade

    assert all(hasattr(PipelineFacade, n) for n in pipeline_methods)
