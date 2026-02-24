from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field


class ToolError(BaseModel):
    code: str
    message: str
    details: Dict[str, Any] = Field(default_factory=dict)


class ToolResult(BaseModel):
    status: Literal["ok", "error"]
    data: Dict[str, Any] = Field(default_factory=dict)
    errors: List[ToolError] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)
    trace_id: str
    cost: Optional[float] = None
    latency_ms: int


def ok_result(
    *,
    trace_id: str,
    latency_ms: int,
    data: Dict[str, Any],
    warnings: Optional[List[str]] = None,
    cost: Optional[float] = None,
) -> Dict[str, Any]:
    return ToolResult(
        status="ok",
        data=data,
        warnings=warnings or [],
        trace_id=trace_id,
        cost=cost,
        latency_ms=latency_ms,
    ).model_dump()


def error_result(
    *,
    trace_id: str,
    latency_ms: int,
    code: str,
    message: str,
    details: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    return ToolResult(
        status="error",
        data={},
        errors=[ToolError(code=code, message=message, details=details or {})],
        trace_id=trace_id,
        latency_ms=latency_ms,
    ).model_dump()

