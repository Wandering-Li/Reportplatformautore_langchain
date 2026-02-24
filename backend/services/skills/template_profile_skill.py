from __future__ import annotations

import hashlib
import re
from time import perf_counter
from typing import Dict, List
from uuid import uuid4

from langchain.tools import tool

from config import settings
from services.llm_gateway.gateway import LLMGateway
from services.skills.tool_contracts import error_result, ok_result


@tool("profile_template")
async def profile_template_tool(images: List[str]) -> Dict[str, object]:
    """Extract table headers and compute fingerprint."""
    start = perf_counter()
    trace_id = uuid4().hex
    try:
        prompt = (
            "You are a table profiling assistant and must return JSON only.\n"
            "Task: detect table title and headers from images. Do not extract business values.\n"
            "Output fields:\n"
            "- title: table title or null\n"
            "- headers: array of header strings in reading order\n"
            "- header_row_text: raw header row text or null\n"
            "- record_code: record number if visible or null\n"
        )
        llm_gateway = LLMGateway()
        response = await llm_gateway.vision_completion(
            provider=settings.llm_provider,
            model=settings.llm_model,
            images=images,
            prompt=prompt,
            response_format={"type": "json_object"},
        )
        content = response.get("content", {}) if isinstance(response, dict) else {}
        title = content.get("title") if isinstance(content, dict) else None
        headers = content.get("headers") if isinstance(content, dict) else None
        header_row_text = content.get("header_row_text") if isinstance(content, dict) else None
        record_code = content.get("record_code") if isinstance(content, dict) else None
        headers = headers if isinstance(headers, list) else []

        normalized = [TemplateProfileSkill._normalize_header(h) for h in headers if isinstance(h, str)]
        fingerprint = TemplateProfileSkill._fingerprint(normalized)
        latency_ms = int((perf_counter() - start) * 1000)
        return ok_result(
            trace_id=trace_id,
            latency_ms=latency_ms,
            data={
                "title": title,
                "headers": headers,
                "headers_normalized": normalized,
                "header_row_text": header_row_text,
                "record_code": record_code,
                "fingerprint": fingerprint,
            },
        )
    except Exception as exc:
        latency_ms = int((perf_counter() - start) * 1000)
        return error_result(
            trace_id=trace_id,
            latency_ms=latency_ms,
            code="template_profile_failed",
            message=str(exc),
        )


class TemplateProfileSkill:
    """LangChain-style wrapper that mirrors TemplateProfileSkill behavior."""

    async def execute(self, images: List[str]) -> Dict[str, object]:
        result = await profile_template_tool.ainvoke({"images": images})
        if result.get("status") == "ok":
            return result.get("data", {})
        errors = result.get("errors", [])
        message = errors[0].get("message") if errors else "Template profiling failed"
        raise RuntimeError(message)

    @staticmethod
    def _normalize_header(value: str) -> str:
        text = value.strip().lower()
        text = re.sub(r"\\s+", "", text)
        text = re.sub(r"[^0-9a-z\\u4e00-\\u9fff]+", "", text)
        return text

    @staticmethod
    def _fingerprint(headers: List[str]) -> str:
        joined = "|".join(headers)
        return hashlib.sha256(joined.encode("utf-8")).hexdigest()

