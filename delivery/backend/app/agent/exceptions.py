class AgentStateError(RuntimeError):
    """Raised when a conversation state transition is not allowed."""


class ReplyNotAuthorized(AgentStateError):
    """Raised when an automated reply is stale or forbidden."""
