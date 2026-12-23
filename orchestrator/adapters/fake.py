"""Scripted adapters for tests and the offline demo. They never start a process."""
from __future__ import annotations

from typing import Callable

from .base import AgentRequest, AgentResult, checked

Step = Callable[[AgentRequest], "AgentResult | dict"]


class FakeAdapter:
    """Calls handler(request); a dict is schema-checked exactly like real output."""

    def __init__(self, name: str, handler: Step):
        self.name = name
        self.handler = handler
        self.requests: list[AgentRequest] = []

    def run(self, request: AgentRequest, should_stop: Callable[[], bool]) -> AgentResult:
        self.requests.append(request)
        # Like the real CLIs: resuming keeps the id, and the id is announced before any work happens.
        session = request.resume_session if request.resume_session and not request.fork \
            else f"fake-{len(self.requests)}"
        if request.on_session:
            request.on_session(session, str(request.cwd))
        out = self.handler(request)
        if isinstance(out, AgentResult):
            return out
        data, error = checked(out, request.schema)
        return AgentResult(data=data, error=error, session_id=session)
