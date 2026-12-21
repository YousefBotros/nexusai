"""Tool errors. Messages carry the tool name at most: never argument values, outputs or model
text, because these exceptions end up in logs and in the agent's visible failure path."""


class ToolError(RuntimeError):
    """Base class. `recoverable` tells the executor whether a retry or replan could help."""

    recoverable: bool = False


class UnknownToolError(ToolError):
    recoverable = False


class ToolInputError(ToolError):
    recoverable = False


class ToolPermissionDenied(ToolError):
    recoverable = False


class ToolExecutionError(ToolError):
    def __init__(self, message: str, *, recoverable: bool = False) -> None:
        super().__init__(message)
        self.recoverable = recoverable


class ToolOutputError(ToolError):
    recoverable = False
