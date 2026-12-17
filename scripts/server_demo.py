"""End-to-end demo of the web backend: starts a real `cam-server api` process. Writes Markdown.

    python scripts/server_demo.py [--dsn postgresql://...] [--report demo.md]

``--dsn`` (default ``$CAM_DSN``) must be able to create databases: the demo makes an empty one,
shows the server is "not ready" until migrations run, migrates it, and then calls the API.
In GitHub Actions the report goes to the run summary ($GITHUB_STEP_SUMMARY). Exits non-zero
if any check fails.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import socket
import subprocess
import sys
import time
import uuid
from typing import Any

import httpx
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from cam.db import migrate
from cam.settings import normalise_dsn


class Report:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self.checks: list[tuple[str, bool]] = []
        self.calls: list[list[str]] = []

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        self.checks.append((name, ok))
        self.lines.append(f"- {'✅' if ok else '❌'} {name}{f' — {detail}' if detail else ''}")

    def call(self, r: httpx.Response) -> None:
        body = r.text if len(r.text) < 160 else r.text[:157] + "..."
        self.calls.append(
            [
                r.request.method,
                f"`{r.request.url.path}`",
                str(r.status_code),
                r.headers.get("content-type", ""),
                f"`{body}`".replace("|", "\\|"),
            ]
        )

    def render(self, title: str) -> str:
        passed = sum(ok for _, ok in self.checks)
        out = [f"## {title}", "", f"**{passed}/{len(self.checks)} checks passed**", "", *self.lines, ""]
        out += [
            "### Requests",
            "",
            "| Method | Path | Status | Content type | Body |",
            "|---|---|---|---|---|",
        ]
        out += ["| " + " | ".join(c) + " |" for c in self.calls]
        return "\n".join(out) + "\n"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


async def create_database(admin: str, name: str) -> str:
    engine = create_async_engine(normalise_dsn(admin), isolation_level="AUTOCOMMIT")
    async with engine.connect() as conn:
        await conn.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))
        await conn.execute(text(f'CREATE DATABASE "{name}"'))
    await engine.dispose()
    return make_url(normalise_dsn(admin)).set(database=name).render_as_string(hide_password=False)


async def drop_database(admin: str, name: str) -> None:
    engine = create_async_engine(normalise_dsn(admin), isolation_level="AUTOCOMMIT")
    async with engine.connect() as conn:
        await conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    await engine.dispose()


async def wait_until_up(
    client: httpx.AsyncClient, proc: subprocess.Popen[bytes], within_s: float = 30
) -> None:
    deadline = time.monotonic() + within_s
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"cam-server exited with code {proc.returncode}")
        try:
            if (await client.get("/healthz")).status_code == 200:
                return
        except httpx.TransportError:
            pass
        await asyncio.sleep(0.25)
    raise TimeoutError("cam-server did not answer /healthz")


async def demo(admin_dsn: str, r: Report) -> None:
    name = f"cam_server_demo_{uuid.uuid4().hex[:8]}"
    url = await create_database(admin_dsn, name)
    port = free_port()
    env = {**os.environ, "CAM_DSN": url, "CAM_SERVER_CORS_ORIGINS": '["http://localhost:5173"]'}
    proc = subprocess.Popen(  # noqa: ASYNC220 - a long-lived child we only poll and stop
        [sys.executable, "-m", "cam_server", "api", "--port", str(port), "--log-level", "warning"], env=env
    )
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=10) as c:
            await wait_until_up(c, proc)
            r.check("server process started and answers /healthz", True, f"port {port}")

            resp = await c.get("/readyz")
            r.call(resp)
            body = resp.json()
            r.check(
                "not ready on an empty database (503, schema not at head)",
                resp.status_code == 503 and body["migrations"]["current"] is None,
            )

            await migrate.upgrade(url)
            resp = await c.get("/readyz")
            r.call(resp)
            body = resp.json()
            r.check(
                "ready after `cam db upgrade`, without restarting the server",
                resp.status_code == 200 and body["migrations"]["up_to_date"] is True,
                f"schema {body['migrations']['current']}",
            )

            resp = await c.get("/api/v1/meta")
            r.call(resp)
            r.check(
                "GET /api/v1/meta reports versions",
                resp.status_code == 200 and resp.json()["api_version"] == "v1",
            )

            resp = await c.get("/api/v1/does-not-exist", headers={"X-Request-ID": "demo-trace-1"})
            r.call(resp)
            body = resp.json()
            r.check(
                "unknown path is a problem+json 404 that carries the request id",
                resp.status_code == 404
                and resp.headers["content-type"] == "application/problem+json"
                and body["request_id"] == "demo-trace-1"
                and resp.headers["x-request-id"] == "demo-trace-1",
            )

            resp = await c.options(
                "/api/v1/meta",
                headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "GET"},
            )
            r.check(
                "CORS allows the configured frontend origin",
                resp.headers.get("access-control-allow-origin") == "http://localhost:5173",
            )
            resp = await c.options(
                "/api/v1/meta",
                headers={"Origin": "https://elsewhere.example", "Access-Control-Request-Method": "GET"},
            )
            r.check("CORS refuses other origins", "access-control-allow-origin" not in resp.headers)

            resp = await c.get("/api/openapi.json")
            schema: dict[str, Any] = resp.json()
            ops = sorted(op["operationId"] for item in schema["paths"].values() for op in item.values())
            r.check(
                "OpenAPI document served with stable operation ids", resp.status_code == 200, ", ".join(ops)
            )
            resp = await c.get("/api/docs")
            r.check("interactive docs served at /api/docs", resp.status_code == 200)
            r.lines += ["", "<details><summary>OpenAPI paths</summary>", "", "```json"]
            r.lines += [json.dumps(sorted(schema["paths"]), indent=2), "```", "</details>"]
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover
            proc.kill()
        await drop_database(admin_dsn, name)


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dsn", default=os.environ.get("CAM_DSN"))
    ap.add_argument("--report", default=os.environ.get("GITHUB_STEP_SUMMARY"))
    args = ap.parse_args()
    if not args.dsn:
        print("set CAM_DSN or pass --dsn", file=sys.stderr)
        return 2
    r = Report()
    try:
        await demo(args.dsn, r)
    except Exception as exc:
        r.check("demo ran to the end", False, repr(exc))
    md = r.render("WB-1 demo: cam-server skeleton")
    print(md)
    if args.report:
        with open(args.report, "a", encoding="utf-8") as fh:  # noqa: ASYNC230 - one small write at exit
            fh.write(md)
    return 0 if r.checks and all(ok for _, ok in r.checks) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
