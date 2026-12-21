"""Test helpers: a scripted stand-in for the Copilot SDK, so agents and pipelines run without a model.

Pass ``copilot_client_factory=lambda: FakeCopilotClient(script)`` to ``AgentManager``, where
``script(session, prompt)`` is an async function that returns the model's reply. Each fake session
records the configuration it was created with in ``session.kwargs``.
"""

from cam.testing.fakes import FakeCopilotClient, FakeEvent, FakeSession, ToolCallRecord

__all__ = ["FakeCopilotClient", "FakeEvent", "FakeSession", "ToolCallRecord"]
