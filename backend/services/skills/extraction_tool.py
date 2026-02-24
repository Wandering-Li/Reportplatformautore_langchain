from __future__ import annotations

import json
from time import perf_counter
from typing import Any, Dict, List, Optional
from uuid import uuid4

from langchain.tools import tool

from config import settings
from services.llm_gateway.gateway import LLMGateway
from services.skills.tool_contracts import error_result, ok_result


@tool("extract_structured_data")
async def extract_structured_data_tool(
    images: List[str],
    prompt: Optional[str] = None,
) -> Dict[str, object]:
    """Extract structured data from images using the configured LLM."""
    start = perf_counter()
    trace_id = uuid4().hex
    try:
        llm_gateway = LLMGateway()
        llm_prompt = prompt or "Extract structured data from the document."
        llm_response = await llm_gateway.vision_completion(
            provider=settings.llm_provider,
            model=settings.llm_model,
            images=images,
            prompt=llm_prompt,
            response_format={"type": "json_object"},
        )
        raw_content = llm_response.get("content", {})
        structured_data: Dict[str, object] = {}
        parse_error = None
        structured_data_raw = None
        warnings: List[str] = []
        if isinstance(raw_content, str):
            try:
                structured_data = json.loads(raw_content)
            except json.JSONDecodeError:
                structured_data = {}
                parse_error = "structured_data is not valid JSON"
                structured_data_raw = raw_content
                warnings.append(parse_error)
        else:
            structured_data = raw_content

        data: Dict[str, Any] = {
            "structured_data": structured_data,
            "llm_usage": llm_response.get("usage", {}),
        }
        if parse_error:
            data["parse_error"] = parse_error
            data["structured_data_raw"] = structured_data_raw

        latency_ms = int((perf_counter() - start) * 1000)
        return ok_result(
            trace_id=trace_id,
            latency_ms=latency_ms,
            data=data,
            warnings=warnings,
        )
    except Exception as exc:
        latency_ms = int((perf_counter() - start) * 1000)
        return error_result(
            trace_id=trace_id,
            latency_ms=latency_ms,
            code="extraction_failed",
            message=str(exc),
        )


class ExtractionSkill:
    """LangChain-style wrapper that mirrors extraction behavior."""

    async def execute(self, images: List[str], prompt: Optional[str] = None) -> Dict[str, object]:
        result = await extract_structured_data_tool.ainvoke({"images": images, "prompt": prompt})
        if result.get("status") == "ok":
            return result.get("data", {})
        errors = result.get("errors", [])
        message = errors[0].get("message") if errors else "Extraction failed"
        raise RuntimeError(message)
