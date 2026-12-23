class OrchestratorError(Exception):
    """Base class; the message is safe to show to the operator. action = how to resolve it."""

    def __init__(self, message: str = "", action: str = ""):
        super().__init__(message)
        self.action = action


class ConfigError(OrchestratorError):
    pass


class PolicyError(OrchestratorError):
    """An action or command violates the execution policy."""


class StateError(OrchestratorError):
    """Persisted state is missing, corrupt or inconsistent with Git."""


class ApprovalError(OrchestratorError):
    pass


class GitError(OrchestratorError):
    pass


class LockError(OrchestratorError):
    pass


class Interrupted(OrchestratorError):
    """Stop was requested (Ctrl+C, SIGTERM or the stop command)."""


class NeedsHuman(OrchestratorError):
    """The run cannot safely continue without the operator."""
