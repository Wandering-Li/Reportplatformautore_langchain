from __future__ import annotations

import base64
import json
import uuid
from io import BytesIO
from pathlib import Path
from time import perf_counter
from typing import Dict, List, Optional
from uuid import uuid4

from PIL import Image
from pdf2image import convert_from_path
from langchain.tools import tool

from config import settings
from services.llm_gateway.gateway import LLMGateway
from services.skills.tool_contracts import error_result, ok_result


def _to_base64_data_url(image: Image.Image) -> str:
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    encoded = base64.b64encode(buffer.getvalue()).decode("utf-8")
    return f"data:image/png;base64,{encoded}"


def _convert_file_to_images(file_path: Path, parsed_dir: Path) -> tuple[str, List[str], List[str]]:
    page_images: List[str] = []
    page_paths: List[str] = []
    suffix = file_path.suffix.lower()

    if suffix == ".pdf":
        poppler_path = None
        if settings.poppler_bin_path:
            poppler_bin = Path(settings.poppler_bin_path)
            if not poppler_bin.exists():
                raise ValueError(f"Poppler bin not found: {poppler_bin}")
            poppler_path = str(poppler_bin)
        images = convert_from_path(str(file_path), poppler_path=poppler_path)
        for idx, img in enumerate(images, start=1):
            page_path = parsed_dir / f"page-{idx}.png"
            img.save(page_path, "PNG")
            page_paths.append(str(page_path))
            page_images.append(_to_base64_data_url(img))
        file_type = "pdf"
    else:
        img = Image.open(file_path)
        page_path = parsed_dir / "page-1.png"
        img.save(page_path, "PNG")
        page_paths.append(str(page_path))
        page_images.append(_to_base64_data_url(img))
        file_type = "image"

    return file_type, page_paths, page_images


def _build_evidence_refs(
    object_key: str,
    source_hash: str,
    file_type: str,
    page_paths: List[str],
) -> List[Dict[str, object]]:
    evidence_refs: List[Dict[str, object]] = []
    for page_number in range(1, len(page_paths) + 1):
        evidence_refs.append(
            {
                "object_key": object_key,
                "type": file_type,
                "page": page_number,
                "snippet": "",
                "source_hash": source_hash,
            }
        )
    return evidence_refs


@tool("parse_document")
async def parse_document_tool(
    object_key: str,
    source_hash: str,
    use_llm: bool = False,
    prompt: Optional[str] = None,
) -> Dict[str, object]:
    """Parse a local file into page images and optional LLM structured data."""
    start = perf_counter()
    trace_id = uuid4().hex
    try:
        file_path = Path(object_key)
        parse_id = uuid.uuid4().hex
        parsed_dir = Path(settings.parsed_path) / parse_id
        parsed_dir.mkdir(parents=True, exist_ok=True)

        file_type, page_paths, page_images = _convert_file_to_images(file_path, parsed_dir)
        evidence_refs = _build_evidence_refs(object_key, source_hash, file_type, page_paths)

        result: Dict[str, object] = {
            "parse_id": parse_id,
            "object_key": object_key,
            "source_hash": source_hash,
            "file_type": file_type,
            "page_images": page_images,
            "page_paths": page_paths,
            "evidence_refs": evidence_refs,
            "structured_data": {},
        }

        warnings: List[str] = []
        if use_llm:
            llm_gateway = LLMGateway()
            llm_prompt = prompt or "Extract structured data from the document."
            llm_response = await llm_gateway.vision_completion(
                provider=settings.llm_provider,
                model=settings.llm_model,
                images=page_images,
                prompt=llm_prompt,
                response_format={"type": "json_object"},
            )
            raw_content = llm_response.get("content", {})
            if isinstance(raw_content, str):
                try:
                    result["structured_data"] = json.loads(raw_content)
                except json.JSONDecodeError:
                    result["structured_data"] = {}
                    result["parse_error"] = "structured_data is not valid JSON"
                    result["structured_data_raw"] = raw_content
                    warnings.append(result["parse_error"])
            else:
                result["structured_data"] = raw_content
            result["llm_usage"] = llm_response.get("usage", {})

        latency_ms = int((perf_counter() - start) * 1000)
        return ok_result(
            trace_id=trace_id,
            latency_ms=latency_ms,
            data=result,
            warnings=warnings,
        )
    except Exception as exc:
        latency_ms = int((perf_counter() - start) * 1000)
        return error_result(
            trace_id=trace_id,
            latency_ms=latency_ms,
            code="parse_failed",
            message=str(exc),
        )


class ParseSkill:
    """LangChain-style wrapper that mirrors ParseSkill behavior."""

    async def execute(
        self,
        ingest_result: Dict[str, str],
        use_llm: bool = False,
        prompt: Optional[str] = None,
    ) -> Dict[str, object]:
        result = await parse_document_tool.ainvoke(
            {
                "object_key": ingest_result["object_key"],
                "source_hash": ingest_result["source_hash"],
                "use_llm": use_llm,
                "prompt": prompt,
            }
        )
        if result.get("status") == "ok":
            return result.get("data", {})
        errors = result.get("errors", [])
        message = errors[0].get("message") if errors else "Parse failed"
        raise RuntimeError(message)
