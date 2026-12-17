"""``cam-server`` command line.

cam-server api [--host 0.0.0.0] [--port 8000] [--reload] [--workers N]
cam-server openapi [--output openapi.json]
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence


def _api(args: argparse.Namespace) -> int:
    try:
        import uvicorn
    except ImportError:  # pragma: no cover
        print(
            "cam-server needs the server extra: pip install 'copilot-agent-manager[server]'", file=sys.stderr
        )
        return 2
    from cam_server.settings import ServerSettings

    settings = ServerSettings()
    uvicorn.run(
        "cam_server.app:create_app",
        factory=True,
        host=args.host or settings.host,
        port=args.port or settings.port,
        reload=args.reload,
        workers=args.workers,
        proxy_headers=True,
        log_level=args.log_level,
    )
    return 0


def _openapi(args: argparse.Namespace) -> int:
    from cam_server.app import create_app
    from cam_server.settings import ServerSettings

    schema = create_app(ServerSettings()).openapi()
    text = json.dumps(schema, indent=2, sort_keys=True) + "\n"
    if args.output:
        with open(args.output, "w", encoding="utf-8") as fh:
            fh.write(text)
    else:
        sys.stdout.write(text)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="cam-server", description="Web backend for copilot-agent-manager.")
    sub = ap.add_subparsers(dest="command", required=True)

    api = sub.add_parser("api", help="Serve the HTTP API (reads CAM_* and CAM_SERVER_* variables)")
    api.add_argument("--host", help="Interface to bind (default: $CAM_SERVER_HOST or 127.0.0.1)")
    api.add_argument("--port", type=int, help="Port (default: $CAM_SERVER_PORT or 8000)")
    api.add_argument("--reload", action="store_true", help="Restart on code changes (development)")
    api.add_argument("--workers", type=int, default=None, help="Worker processes (not with --reload)")
    api.add_argument("--log-level", default="info", choices=["critical", "error", "warning", "info", "debug"])
    api.set_defaults(fn=_api)

    oa = sub.add_parser("openapi", help="Print the OpenAPI document (no database needed)")
    oa.add_argument("--output", "-o", help="Write to this file instead of stdout")
    oa.set_defaults(fn=_openapi)

    args = ap.parse_args(argv)
    result: int = args.fn(args)
    return result


if __name__ == "__main__":
    sys.exit(main())
