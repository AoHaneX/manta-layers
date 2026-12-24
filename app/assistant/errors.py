"""One error type for everything an assistant can be told about a failed call."""
from __future__ import annotations


class ToolError(Exception):
    """A failure with a stable machine-readable ``code`` and a message in French that is safe to show."""

    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict:
        data = {"code": self.code, "message": self.message}
        if self.details:
            data["details"] = self.details
        return data


def invalid(message: str, **details) -> ToolError:
    return ToolError("invalid_input", message, details or None)
