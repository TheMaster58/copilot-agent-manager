"""cam-server: the FastAPI web backend for copilot-agent-manager.

Install with the ``server`` extra and run ``cam-server api``. The app factory is
:func:`cam_server.app.create_app`.
"""

from cam_server.app import create_app
from cam_server.settings import ServerSettings

__all__ = ["ServerSettings", "create_app"]
