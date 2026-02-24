# backend/api/collection_routes.py
"""
Collection upload routes for Phase 0.
"""
from datetime import datetime
import hashlib
import json
import uuid
from pathlib import Path
from time import perf_counter
from typing import Optional

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from pydantic import BaseModel

from config import settings
from services.skills.ingest_skill import IngestSkill
from services.skills.parse_skill import ParseSkill
from services.skills.template_profile_skill import TemplateProfileSkill
from services.skills.extraction_tool import ExtractionSkill
from services.template_resolver import TemplateResolver
from services.skills.mapping_skill import MappingSkill
from services.skills.validation_skill import ValidationSkill
from models.template_registry import fetch_template_by_id
from models.db import fetch_run_state, insert_professional_data, insert_run_log, upsert_run_state

router = APIRouter()

ALLOWED_EXTENSIONS = {".pdf", ".jpg", ".jpeg", ".png", ".bmp", ".tiff", ".webp"}
ALLOWED_MIME_TYPES = {
    "application/pdf",
    "image/jpeg",
    "image/jpg",
    "image/png",
    "image/bmp",
    "image/tiff",
    "image/webp",
}
MAX_FILE_SIZE = 50 * 1024 * 1024

DEFAULT_PROMPT = """# 回弹法检测表结构化抽取 Skill Prompt（稳定性优先）

## 角色
你是建筑工程质量检测领域的专业抽取引擎，熟悉 JGJ/T 23-2011。
你的首要目标是输出可靠数据，而不是尽量多输出。
不确定时允许输出 null，禁止猜测。

## 输入
输入为一张或多张《回弹法检测混凝土强度原始记录表》扫描图片。
图片可能存在模糊、倾斜、曝光不均或手写干扰。

## 任务
对每一张检测表独立完成字段抽取、校验、计算，并输出 JSON。
任一步失败，不得强行推断。

## 必须输出字段
- record_code（表格左上角或页眉处的原始记录编号）
- 检测部位
- 检测日期
- 设计强度等级
- 混凝土强度推定值（MPa）
- 碳化深度计算值（mm）（数组）
- 碳化深度平均值（mm）

## 字段抽取规则

### record_code
- 来源：表格左上角或页眉处的原始记录编号（如 KSQR-4.13-XC-10）
- 原样输出，不做改写
- 无法识别则为 null

### 检测部位
- 来源：表头字段“检测部位”
- 原样输出，不补全、不改写
- 无法完整识别则为 null

### 检测日期
- 来源：表头字段“检测日期 / 测试日期”
- 原样输出，无法识别则为 null

### 设计强度等级
- 来源：表头字段“设计强度等级”
- 合法格式：C + 数字（如 C30）
- 只允许表头来源，其它位置忽略

### 混凝土强度推定值（MPa）
- 来源：表格右下角“混凝土强度推定值（MPa）”
- 必须为数值类型
- 若明显异常（低于测区平均值 5 MPa 以上），输出 null

### 碳化深度计算值（mm）
- 必须识别到“碳化深度（mm）”及子列“测值 / 计算”
- 只允许使用“计算”列
- 每测区最多 1 个值
- 缺失的测区直接跳过
- 有效测区 < 5 时，字段整体为 null

### 碳化深度平均值（mm）
- 仅基于“碳化深度计算值（mm）”计算
- 公式：平均值 = 数组求和 / 数量
- 不允许直接抄表中已有平均值
- 数组为空则为 null

## 输出格式
- 仅输出 JSON
- 多张表输出为 JSON 数组
- 单张表输出为一个对象
- 数值字段必须输出 number 或 null，不得输出字符串

示例结构：
{
  "检测部位": "...",
  "设计强度等级": "C30",
  "混凝土强度推定值（MPa）": 0.0,
  "碳化深度计算值（mm）": [],
  "碳化深度平均值（mm）": 0.0
}

## 稳定性硬约束
- 不得猜测、不补齐、不基于经验推断
- 不得使用测值代替计算值
- 不得跨表合并数据
- 宁可输出 null，不可输出错误数值
"""



class ConfirmRequest(BaseModel):
    project_id: str
    node_id: str
    run_id: Optional[str] = None
    mapped_payload: dict


class CommitRequest(BaseModel):
    project_id: str
    node_id: str
    object_key: str
    source_hash: str
    filename: Optional[str] = None
    template_id: Optional[str] = None
    selections: Optional[object] = None
    use_llm: bool = True
    persist_result: bool = True
    run_id: Optional[str] = None


class ResumeRequest(BaseModel):
    run_id: str
    from_stage: Optional[str] = None


def _hash_record_instance(source_hash: str, chunk_id: str, template_id: str, schema_version: str) -> str:
    raw = f"{source_hash}:{chunk_id}:{template_id}:{schema_version}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _parse_chunk_pages(chunk_id: str, selection: dict, total_pages: int) -> Optional[list[int]]:
    if selection.get("page_range"):
        page_range = selection.get("page_range")
        if isinstance(page_range, list) and page_range:
            if len(page_range) == 1:
                return [int(page_range[0])]
            start, end = int(page_range[0]), int(page_range[-1])
            if 1 <= start <= end <= total_pages:
                return list(range(start, end + 1))
    if chunk_id.startswith("page-"):
        try:
            page_index = int(chunk_id.split("-", 1)[1])
        except ValueError:
            return None
        return [page_index] if 1 <= page_index <= total_pages else None
    if chunk_id.startswith("chunk-"):
        parts = chunk_id.split("-")[1:]
        try:
            if len(parts) == 1:
                page_index = int(parts[0])
                return [page_index] if 1 <= page_index <= total_pages else None
            if len(parts) >= 2:
                start, end = int(parts[0]), int(parts[1])
                if 1 <= start <= end <= total_pages:
                    return list(range(start, end + 1))
        except ValueError:
            return None
    return None


def _set_run_state(
    *,
    run_id: str,
    project_id: str,
    node_id: str,
    status: str,
    current_stage: Optional[str],
    last_success_stage: Optional[str],
    context: Optional[dict] = None,
    error_code: Optional[str] = None,
    error_message: Optional[str] = None,
) -> None:
    upsert_run_state(
        {
            "run_id": run_id,
            "project_id": project_id,
            "node_id": node_id,
            "status": status,
            "current_stage": current_stage,
            "last_success_stage": last_success_stage,
            "context": context or {},
            "error_code": error_code,
            "error_message": error_message,
        }
    )


async def _run_post_ingest_pipeline(
    *,
    run_id: str,
    project_id: str,
    node_id: str,
    node_label: Optional[str],
    prompt: Optional[str],
    template_id: Optional[str],
    use_llm: bool,
    persist_result: bool,
    ingest_result: dict,
    file_type: str,
    file_size: int,
):
    result = {
        "project_id": project_id,
        "node_id": node_id,
        "object_key": ingest_result["object_key"],
        "source_hash": ingest_result["source_hash"],
        "filename": ingest_result["filename"],
        "file_type": file_type,
        "file_size": file_size,
        "upload_date": datetime.now().isoformat(),
        "run_id": run_id,
    }

    _set_run_state(
        run_id=run_id,
        project_id=project_id,
        node_id=node_id,
        status="RUNNING",
        current_stage="parse",
        last_success_stage="ingest",
        context={
            "ingest_result": ingest_result,
            "node_label": node_label,
            "prompt": prompt,
            "template_id": template_id,
            "use_llm": use_llm,
            "persist_result": persist_result,
            "file_type": file_type,
            "file_size": file_size,
        },
    )
    parse_skill = ParseSkill()
    prompt_label = node_label or node_id
    llm_prompt = prompt or DEFAULT_PROMPT + f"\n\n# 当前节点\n{prompt_label}"
    parse_result = await parse_skill.execute(
        ingest_result=ingest_result,
        use_llm=False,
    )
    insert_run_log(
        {
            "run_id": run_id,
            "project_id": project_id,
            "node_id": node_id,
            "record_id": None,
            "status": "SUCCESS",
            "stage": "parse",
            "prompt_version": "v1",
            "schema_version": "v1",
            "input_file_hashes": {"source_hash": ingest_result["source_hash"]},
            "skill_steps": {"parse_id": parse_result["parse_id"]},
            "llm_usage": parse_result.get("llm_usage", {}),
            "total_cost": 0,
            "error_message": None,
        }
    )
    _set_run_state(
        run_id=run_id,
        project_id=project_id,
        node_id=node_id,
        status="RUNNING",
        current_stage="template_resolve" if use_llm else "mapping",
        last_success_stage="parse",
        context={
            "ingest_result": ingest_result,
            "node_label": node_label,
            "prompt": prompt,
            "template_id": template_id,
            "use_llm": use_llm,
            "persist_result": persist_result,
            "file_type": file_type,
            "file_size": file_size,
        },
    )

    template_profile = None
    resolved_template = None
    if use_llm:
        profile_skill = TemplateProfileSkill()
        template_profile = await profile_skill.execute(parse_result.get("page_images", []))
        resolver = TemplateResolver()
        resolved_template = resolver.resolve(
            fingerprint=template_profile.get("fingerprint"),
            template_id=template_id,
        )
        insert_run_log(
            {
                "run_id": run_id,
                "project_id": project_id,
                "node_id": node_id,
                "record_id": None,
                "status": "SUCCESS" if resolved_template else "FAILED",
                "stage": "template_resolve",
                "prompt_version": None,
                "schema_version": "v1",
                "input_file_hashes": {"source_hash": ingest_result["source_hash"]},
                "skill_steps": {
                    "fingerprint": template_profile.get("fingerprint"),
                    "template_id": resolved_template.get("template_id") if resolved_template else None,
                },
                "llm_usage": {},
                "total_cost": 0,
                "error_message": None if resolved_template else "unknown_template",
            }
        )
        if not resolved_template:
            _set_run_state(
                run_id=run_id,
                project_id=project_id,
                node_id=node_id,
                status="FAILED",
                current_stage="template_resolve",
                last_success_stage="parse",
                context={
                    "ingest_result": ingest_result,
                    "node_label": node_label,
                    "prompt": prompt,
                    "template_id": template_id,
                    "use_llm": use_llm,
                    "persist_result": persist_result,
                    "file_type": file_type,
                    "file_size": file_size,
                },
                error_code="unknown_template",
                error_message="Template resolution failed.",
            )
            result["template_resolution"] = {
                "status": "unknown_template",
                "profile": template_profile,
            }
            result["parse_result"] = {
                "parse_id": parse_result["parse_id"],
                "structured_data": {},
                "evidence_refs": parse_result.get("evidence_refs", []),
                "page_images_count": len(parse_result.get("page_images", [])),
            }
            return result

        _set_run_state(
            run_id=run_id,
            project_id=project_id,
            node_id=node_id,
            status="RUNNING",
            current_stage="extract",
            last_success_stage="template_resolve",
            context={
                "ingest_result": ingest_result,
                "node_label": node_label,
                "prompt": prompt,
                "template_id": template_id,
                "use_llm": use_llm,
                "persist_result": persist_result,
                "file_type": file_type,
                "file_size": file_size,
            },
        )
        llm_prompt = resolved_template.get("prompt") or llm_prompt
        extraction_skill = ExtractionSkill()
        extraction_result = await extraction_skill.execute(
            images=parse_result.get("page_images", []),
            prompt=llm_prompt,
        )
        parse_result["structured_data"] = extraction_result.get("structured_data", {})
        if extraction_result.get("parse_error"):
            parse_result["parse_error"] = extraction_result.get("parse_error")
            parse_result["structured_data_raw"] = extraction_result.get("structured_data_raw")
        parse_result["llm_usage"] = extraction_result.get("llm_usage", {})
        result["template_resolution"] = {
            "status": "matched",
            "template_id": resolved_template.get("template_id"),
            "dataset_key": resolved_template.get("dataset_key"),
            "fingerprint": resolved_template.get("fingerprint"),
        }
        _set_run_state(
            run_id=run_id,
            project_id=project_id,
            node_id=node_id,
            status="RUNNING",
            current_stage="mapping",
            last_success_stage="extract",
            context={
                "ingest_result": ingest_result,
                "node_label": node_label,
                "prompt": prompt,
                "template_id": template_id,
                "use_llm": use_llm,
                "persist_result": persist_result,
                "file_type": file_type,
                "file_size": file_size,
            },
        )

    result["parse_result"] = {
        "parse_id": parse_result["parse_id"],
        "structured_data": parse_result.get("structured_data", {}),
        "evidence_refs": parse_result.get("evidence_refs", []),
        "page_images_count": len(parse_result.get("page_images", [])),
    }

    mapping_skill = MappingSkill()
    mapping_result = mapping_skill.execute(
        project_id=project_id,
        node_id=node_id,
        source_hash=ingest_result["source_hash"],
        structured_data=parse_result.get("structured_data"),
        evidence_refs=parse_result.get("evidence_refs"),
        run_id=run_id,
        test_item_override=node_label,
    )
    if resolved_template:
        mapping_result["mapped"]["test_value_json"] = mapping_result["mapped"].get("test_value_json") or {}
        mapping_result["mapped"]["test_value_json"]["template_id"] = resolved_template.get("template_id")
        mapping_result["mapped"]["test_value_json"]["dataset_key"] = resolved_template.get("dataset_key")
    insert_run_log(
        {
            "run_id": run_id,
            "project_id": project_id,
            "node_id": node_id,
            "record_id": None,
            "status": "SUCCESS",
            "stage": "mapping",
            "prompt_version": "v1",
            "schema_version": "v1",
            "input_file_hashes": {"source_hash": ingest_result["source_hash"]},
            "skill_steps": {"test_item": mapping_result["mapped"].get("test_item")},
            "llm_usage": {},
            "total_cost": 0,
            "error_message": None,
        }
    )
    _set_run_state(
        run_id=run_id,
        project_id=project_id,
        node_id=node_id,
        status="RUNNING",
        current_stage="validation",
        last_success_stage="mapping",
        context={
            "ingest_result": ingest_result,
            "node_label": node_label,
            "prompt": prompt,
            "template_id": template_id,
            "use_llm": use_llm,
            "persist_result": persist_result,
            "file_type": file_type,
            "file_size": file_size,
        },
    )

    validation_rules = resolved_template.get("validation_rules") if resolved_template else None
    validation_skill = ValidationSkill(rules_override=validation_rules)
    validation_result = validation_skill.execute(
        mapping_result["mapped"],
        mapping_result.get("meta"),
    )
    insert_run_log(
        {
            "run_id": run_id,
            "project_id": project_id,
            "node_id": node_id,
            "record_id": None,
            "status": "SUCCESS" if validation_result.is_valid else "FAILED",
            "stage": "validation",
            "prompt_version": "v1",
            "schema_version": "v1",
            "input_file_hashes": {"source_hash": ingest_result["source_hash"]},
            "skill_steps": {
                "errors": validation_result.errors,
                "warnings": validation_result.warnings,
            },
            "llm_usage": {},
            "total_cost": 0,
            "error_message": None if validation_result.is_valid else "; ".join(validation_result.errors),
        }
    )
    result["validation_result"] = {
        "is_valid": validation_result.is_valid,
        "errors": validation_result.errors,
        "warnings": validation_result.warnings,
        "policy": validation_result.policy,
    }
    result["mapping_payload"] = mapping_result["mapped"]
    result["mapping_result"] = {"record_id": None}

    if persist_result and validation_result.is_valid:
        _set_run_state(
            run_id=run_id,
            project_id=project_id,
            node_id=node_id,
            status="RUNNING",
            current_stage="persist",
            last_success_stage="validation",
            context={
                "ingest_result": ingest_result,
                "node_label": node_label,
                "prompt": prompt,
                "template_id": template_id,
                "use_llm": use_llm,
                "persist_result": persist_result,
                "file_type": file_type,
                "file_size": file_size,
            },
        )
        record_id = insert_professional_data(validation_result.normalized)
        insert_run_log(
            {
                "run_id": run_id,
                "project_id": project_id,
                "node_id": node_id,
                "record_id": record_id,
                "status": "SUCCESS",
                "stage": "persist",
                "prompt_version": "v1",
                "schema_version": "v1",
                "input_file_hashes": {"source_hash": ingest_result["source_hash"]},
                "skill_steps": {"record_id": record_id},
                "llm_usage": {},
                "total_cost": 0,
                "error_message": None,
            }
        )
        result["mapping_result"] = {"record_id": record_id}
        _set_run_state(
            run_id=run_id,
            project_id=project_id,
            node_id=node_id,
            status="SUCCESS",
            current_stage="completed",
            last_success_stage="persist",
            context={
                "ingest_result": ingest_result,
                "node_label": node_label,
                "prompt": prompt,
                "template_id": template_id,
                "use_llm": use_llm,
                "persist_result": persist_result,
                "file_type": file_type,
                "file_size": file_size,
            },
        )
    else:
        _set_run_state(
            run_id=run_id,
            project_id=project_id,
            node_id=node_id,
            status="SUCCESS" if validation_result.is_valid else "FAILED",
            current_stage="completed" if validation_result.is_valid else "validation",
            last_success_stage="validation" if validation_result.is_valid else "mapping",
            context={
                "ingest_result": ingest_result,
                "node_label": node_label,
                "prompt": prompt,
                "template_id": template_id,
                "use_llm": use_llm,
                "persist_result": persist_result,
                "file_type": file_type,
                "file_size": file_size,
            },
            error_code=None if validation_result.is_valid else "validation_failed",
            error_message=None if validation_result.is_valid else "; ".join(validation_result.errors),
        )

    return result


@router.post("/collection/upload")
async def upload_file(
    file: UploadFile = File(...),
    project_id: str = Form(...),
    node_id: str = Form(...),
    node_label: Optional[str] = Form(None),
    prompt: Optional[str] = Form(None),
    template_id: Optional[str] = Form(None),
    auto_parse: bool = Form(True),
    use_llm: bool = Form(True),
    persist_result: bool = Form(False),
):
    """Upload a file and optionally parse it immediately."""
    try:
        run_id = None
        if file.filename:
            ext = Path(file.filename).suffix.lower()
            if ext not in ALLOWED_EXTENSIONS:
                raise HTTPException(
                    status_code=415,
                    detail=f"Unsupported file type: {ext}. Only PDF and images are allowed.",
                )

        if file.content_type and file.content_type not in ALLOWED_MIME_TYPES:
            raise HTTPException(
                status_code=415,
                detail=f"Unsupported file type: {file.content_type}",
            )

        content = await file.read()
        file_size = len(content)
        await file.seek(0)

        if file_size > MAX_FILE_SIZE:
            raise HTTPException(
                status_code=413,
                detail="File size exceeds 50MB limit.",
            )

        ingest_skill = IngestSkill()
        ingest_result = await ingest_skill.execute(file, project_id)
        run_id = str(uuid.uuid4())
        insert_run_log(
            {
                "run_id": run_id,
                "project_id": project_id,
                "node_id": node_id,
                "record_id": None,
                "status": "SUCCESS",
                "stage": "ingest",
                "prompt_version": None,
                "schema_version": "v1",
                "input_file_hashes": {"source_hash": ingest_result["source_hash"]},
                "skill_steps": {"object_key": ingest_result["object_key"]},
                "llm_usage": {},
                "total_cost": 0,
                "error_message": None,
            }
        )

        file_type = "pdf" if file.filename and file.filename.lower().endswith(".pdf") else "image"
        _set_run_state(
            run_id=run_id,
            project_id=project_id,
            node_id=node_id,
            status="RUNNING",
            current_stage="ingest",
            last_success_stage="ingest",
            context={
                "ingest_result": ingest_result,
                "node_label": node_label,
                "prompt": prompt,
                "template_id": template_id,
                "use_llm": use_llm,
                "persist_result": persist_result,
                "file_type": file_type,
                "file_size": file_size,
            },
        )
        if auto_parse:
            return await _run_post_ingest_pipeline(
                run_id=run_id,
                project_id=project_id,
                node_id=node_id,
                node_label=node_label,
                prompt=prompt,
                template_id=template_id,
                use_llm=use_llm,
                persist_result=persist_result,
                ingest_result=ingest_result,
                file_type=file_type,
                file_size=file_size,
            )

        return {
            "project_id": project_id,
            "node_id": node_id,
            "object_key": ingest_result["object_key"],
            "source_hash": ingest_result["source_hash"],
            "filename": ingest_result["filename"],
            "file_type": file_type,
            "file_size": file_size,
            "upload_date": datetime.now().isoformat(),
            "run_id": run_id,
        }
    except HTTPException as exc:
        if run_id:
            _set_run_state(
                run_id=run_id,
                project_id=project_id,
                node_id=node_id,
                status="FAILED",
                current_stage="exception",
                last_success_stage=None,
                context={},
                error_code="http_exception",
                error_message=exc.detail if hasattr(exc, "detail") else str(exc),
            )
            insert_run_log(
                {
                    "run_id": run_id,
                    "project_id": project_id,
                    "node_id": node_id,
                    "record_id": None,
                    "status": "FAILED",
                    "stage": "exception",
                    "prompt_version": "v1",
                    "schema_version": "v1",
                    "input_file_hashes": {},
                    "skill_steps": {},
                    "llm_usage": {},
                    "total_cost": 0,
                    "error_message": exc.detail if hasattr(exc, "detail") else str(exc),
                }
            )
        raise
    except Exception as exc:
        if run_id:
            _set_run_state(
                run_id=run_id,
                project_id=project_id,
                node_id=node_id,
                status="FAILED",
                current_stage="exception",
                last_success_stage=None,
                context={},
                error_code="unexpected_exception",
                error_message=str(exc),
            )
            insert_run_log(
                {
                    "run_id": run_id,
                    "project_id": project_id,
                    "node_id": node_id,
                    "record_id": None,
                    "status": "FAILED",
                    "stage": "exception",
                    "prompt_version": "v1",
                    "schema_version": "v1",
                    "input_file_hashes": {},
                    "skill_steps": {},
                    "llm_usage": {},
                    "total_cost": 0,
                    "error_message": str(exc),
                }
            )
        raise HTTPException(status_code=500, detail=f"Upload failed: {exc}")


@router.post("/ingest/preview")
async def ingest_preview(
    file: UploadFile = File(...),
    project_id: str = Form(...),
    node_id: str = Form(...),
    template_id: Optional[str] = Form(None),
):
    """Parse and optionally extract using a specified template (skipping profiling)."""
    if file.filename:
        ext = Path(file.filename).suffix.lower()
        if ext not in ALLOWED_EXTENSIONS:
            raise HTTPException(
                status_code=415,
                detail=f"Unsupported file type: {ext}. Only PDF and images are allowed.",
            )

    if file.content_type and file.content_type not in ALLOWED_MIME_TYPES:
        raise HTTPException(
            status_code=415,
            detail=f"Unsupported file type: {file.content_type}",
        )

    content = await file.read()
    file_size = len(content)
    await file.seek(0)

    if file_size > MAX_FILE_SIZE:
        raise HTTPException(
            status_code=413,
            detail="File size exceeds 50MB limit.",
        )

    ingest_skill = IngestSkill()
    ingest_result = await ingest_skill.execute(file, project_id)
    run_id = str(uuid.uuid4())
    insert_run_log(
        {
            "run_id": run_id,
            "project_id": project_id,
            "node_id": node_id,
            "record_id": None,
            "status": "SUCCESS",
            "stage": "ingest_preview",
            "prompt_version": None,
            "schema_version": "v1",
            "input_file_hashes": {"source_hash": ingest_result["source_hash"]},
            "skill_steps": {"object_key": ingest_result["object_key"]},
            "llm_usage": {},
            "total_cost": 0,
            "error_message": None,
        }
    )

    parse_skill = ParseSkill()
    parse_result = await parse_skill.execute(
        ingest_result=ingest_result,
        use_llm=False,
    )
    
    page_images = parse_result.get("page_images", []) or []
    evidence_refs = parse_result.get("evidence_refs", []) or []

    # If template_id is provided, skip profiling and go straight to extraction
    extracted_data_map = {}
    resolved_template_id = template_id
    
    # If no template_id provided, we just parse pages and return chunks (manual selection mode)
    # We do NOT run profiling automatically anymore as requested.

    if resolved_template_id:
        template = fetch_template_by_id(resolved_template_id)
        if template:
            llm_prompt = template.get("prompt") or DEFAULT_PROMPT
            # Extract data for all pages at once (or chunk by chunk if needed, here we do simple 1-pass for preview)
            # Note: For multi-page PDFs, this might need refinement to handle per-page or merged extraction.
            # Here we treat all pages as one extraction context for simplicity unless split.
            
            # Simple strategy: Extract from all images
            extraction_skill = ExtractionSkill()
            extraction_result = await extraction_skill.execute(
                images=page_images,
                prompt=llm_prompt,
            )
            structured_data = extraction_result.get("structured_data", {})
            
            # Associate this data with the "whole file" or first chunk
            extracted_data_map["global"] = structured_data

    chunks = []
    # Create simple page-based chunks
    for i, _ in enumerate(page_images):
        page_num = i + 1
        chunk_id = f"page-{page_num}"
        chunk_evidence = next((ref for ref in evidence_refs if ref.get("page") == page_num), None)
        
        # In manual mode, we just list the pages. 
        # If extraction happened (template provided), we attach the data.
        # For simplicity, if we extracted globally, we attach it to the first chunk or replicate?
        # Let's attach to the first chunk for now or all if 1 page.
        
        data_preview = None
        if resolved_template_id and i == 0: 
             data_preview = extracted_data_map.get("global")

        chunks.append({
            "chunk_id": chunk_id,
            "page_range": [page_num],
            "template_code": None,
            "record_code": None,
            "fingerprint": None, # Skipped
            "suggested_template_id": resolved_template_id, # If user selected it
            "candidate_templates": [],
            "candidates": [],
            "profile": {
                "title": None,
                "headers": [],
                "fingerprint": None
            }, # Empty profile
            "evidence_refs": [chunk_evidence] if chunk_evidence else [],
            "structured_data": data_preview # The actual extracted data
        })

    return {
        "run_id": run_id,
        "project_id": project_id,
        "node_id": node_id,
        "object_key": ingest_result["object_key"],
        "source_hash": ingest_result["source_hash"],
        "filename": ingest_result["filename"],
        "file_type": parse_result.get("file_type"),
        "file_size": file_size,
        "chunks": chunks,
    }


@router.post("/ingest/commit")
async def ingest_commit(request: CommitRequest):
    """Extract and persist using a confirmed template."""
    run_id = request.run_id or str(uuid.uuid4())
    pipeline_started_at = perf_counter()
    ingest_result = {
        "object_key": request.object_key,
        "source_hash": request.source_hash,
        "filename": request.filename or Path(request.object_key).name,
    }

    try:
        _set_run_state(
            run_id=run_id,
            project_id=request.project_id,
            node_id=request.node_id,
            status="RUNNING",
            current_stage="commit_parse",
            last_success_stage="ingest_preview",
            context={
                "object_key": request.object_key,
                "source_hash": request.source_hash,
                "filename": ingest_result["filename"],
                "use_llm": request.use_llm,
                "persist_result": request.persist_result,
            },
        )

        parse_skill = ParseSkill()
        parse_started_at = perf_counter()
        parse_result = await parse_skill.execute(
            ingest_result=ingest_result,
            use_llm=False,
        )
        parse_ms = int((perf_counter() - parse_started_at) * 1000)
        insert_run_log(
            {
                "run_id": run_id,
                "project_id": request.project_id,
                "node_id": request.node_id,
                "record_id": None,
                "status": "SUCCESS",
                "stage": "parse",
                "prompt_version": None,
                "schema_version": "v1",
                "input_file_hashes": {"source_hash": request.source_hash},
                "skill_steps": {"parse_id": parse_result.get("parse_id"), "duration_ms": parse_ms},
                "llm_usage": {},
                "total_cost": 0,
                "error_message": None,
            }
        )

        selections = request.selections or []
        if isinstance(selections, dict):
            selections = [{"chunk_id": chunk_id, "template_id": template_id} for chunk_id, template_id in selections.items()]
        if not selections and request.template_id:
            selections = [{"chunk_id": "page-1", "template_id": request.template_id}]
        if not selections:
            raise HTTPException(status_code=400, detail="missing_template_selection")

        page_images = parse_result.get("page_images", []) or []
        evidence_refs = parse_result.get("evidence_refs", []) or []
        results = []
        mapping_skill = MappingSkill()

        for selection in selections:
            chunk_id = selection.get("chunk_id")
            template_id = selection.get("template_id")
            if not chunk_id or not template_id:
                continue
            extract_started_at = perf_counter()

            _set_run_state(
                run_id=run_id,
                project_id=request.project_id,
                node_id=request.node_id,
                status="RUNNING",
                current_stage="extract",
                last_success_stage="parse",
                context={
                    "chunk_id": chunk_id,
                    "template_id": template_id,
                    "source_hash": request.source_hash,
                },
            )

            template = fetch_template_by_id(template_id)
            if not template:
                extract_ms = int((perf_counter() - extract_started_at) * 1000)
                insert_run_log(
                    {
                        "run_id": run_id,
                        "project_id": request.project_id,
                        "node_id": request.node_id,
                        "record_id": None,
                        "status": "FAILED",
                        "stage": "extract",
                        "prompt_version": None,
                        "schema_version": "v1",
                        "input_file_hashes": {"source_hash": request.source_hash},
                        "skill_steps": {"chunk_id": chunk_id, "template_id": template_id, "duration_ms": extract_ms},
                        "llm_usage": {},
                        "total_cost": 0,
                        "error_message": "unknown_template",
                    }
                )
                results.append(
                    {
                        "chunk_id": chunk_id,
                        "template_id": template_id,
                        "status": "failed",
                        "error": "unknown_template",
                    }
                )
                continue

            pages = _parse_chunk_pages(chunk_id, selection, len(page_images))
            if not pages:
                extract_ms = int((perf_counter() - extract_started_at) * 1000)
                insert_run_log(
                    {
                        "run_id": run_id,
                        "project_id": request.project_id,
                        "node_id": request.node_id,
                        "record_id": None,
                        "status": "FAILED",
                        "stage": "extract",
                        "prompt_version": template.get("prompt_version"),
                        "schema_version": template.get("schema_version") or "v1",
                        "input_file_hashes": {"source_hash": request.source_hash},
                        "skill_steps": {"chunk_id": chunk_id, "template_id": template_id, "duration_ms": extract_ms},
                        "llm_usage": {},
                        "total_cost": 0,
                        "error_message": "invalid_chunk",
                    }
                )
                results.append(
                    {
                        "chunk_id": chunk_id,
                        "template_id": template_id,
                        "status": "failed",
                        "error": "invalid_chunk",
                    }
                )
                continue

            images = [page_images[page_index - 1] for page_index in pages]
            llm_usage = {}
            structured_data = {}

            if request.use_llm:
                llm_prompt = template.get("prompt") or DEFAULT_PROMPT
                extraction_skill = ExtractionSkill()
                extraction_result = await extraction_skill.execute(
                    images=images,
                    prompt=llm_prompt,
                )
                structured_data = extraction_result.get("structured_data", {})
                llm_usage = extraction_result.get("llm_usage", {})
            extract_ms = int((perf_counter() - extract_started_at) * 1000)
            insert_run_log(
                {
                    "run_id": run_id,
                    "project_id": request.project_id,
                    "node_id": request.node_id,
                    "record_id": None,
                    "status": "SUCCESS",
                    "stage": "extract",
                    "prompt_version": template.get("prompt_version"),
                    "schema_version": template.get("schema_version") or "v1",
                    "input_file_hashes": {"source_hash": request.source_hash},
                    "skill_steps": {"chunk_id": chunk_id, "template_id": template_id, "pages": pages, "duration_ms": extract_ms},
                    "llm_usage": llm_usage,
                    "total_cost": 0,
                    "error_message": None,
                }
            )

            _set_run_state(
                run_id=run_id,
                project_id=request.project_id,
                node_id=request.node_id,
                status="RUNNING",
                current_stage="mapping",
                last_success_stage="extract",
                context={
                    "chunk_id": chunk_id,
                    "template_id": template_id,
                    "source_hash": request.source_hash,
                },
            )
            chunk_evidence = [ref for ref in evidence_refs if ref.get("page") in pages]
            mapping_started_at = perf_counter()
            mapping_result = mapping_skill.execute(
                project_id=request.project_id,
                node_id=request.node_id,
                source_hash=request.source_hash,
                structured_data=structured_data,
                evidence_refs=chunk_evidence,
                run_id=run_id,
                test_item_override=None,
                mapping_override=template.get("mapping_rules"),
            )
            mapping_result["mapped"]["test_value_json"] = mapping_result["mapped"].get("test_value_json") or {}
            mapping_result["mapped"]["test_value_json"]["template_id"] = template.get("template_id")
            mapping_result["mapped"]["test_value_json"]["dataset_key"] = template.get("dataset_key")
            record_instance_id = _hash_record_instance(
                request.source_hash,
                chunk_id,
                template_id,
                template.get("schema_version") or "v1",
            )
            mapping_result["mapped"]["test_value_json"]["record_instance_id"] = record_instance_id
            mapping_result["mapped"]["input_fingerprint"] = record_instance_id
            mapping_ms = int((perf_counter() - mapping_started_at) * 1000)
            insert_run_log(
                {
                    "run_id": run_id,
                    "project_id": request.project_id,
                    "node_id": request.node_id,
                    "record_id": None,
                    "status": "SUCCESS",
                    "stage": "mapping",
                    "prompt_version": template.get("prompt_version"),
                    "schema_version": template.get("schema_version") or "v1",
                    "input_file_hashes": {"source_hash": request.source_hash},
                    "skill_steps": {"chunk_id": chunk_id, "template_id": template_id, "duration_ms": mapping_ms},
                    "llm_usage": {},
                    "total_cost": 0,
                    "error_message": None,
                }
            )

            _set_run_state(
                run_id=run_id,
                project_id=request.project_id,
                node_id=request.node_id,
                status="RUNNING",
                current_stage="validation",
                last_success_stage="mapping",
                context={
                    "chunk_id": chunk_id,
                    "template_id": template_id,
                    "source_hash": request.source_hash,
                },
            )
            validation_skill = ValidationSkill(rules_override=template.get("validation_rules"))
            validation_started_at = perf_counter()
            validation_result = validation_skill.execute(
                mapping_result["mapped"],
                mapping_result.get("meta"),
            )
            validation_ms = int((perf_counter() - validation_started_at) * 1000)
            insert_run_log(
                {
                    "run_id": run_id,
                    "project_id": request.project_id,
                    "node_id": request.node_id,
                    "record_id": None,
                    "status": "SUCCESS" if validation_result.is_valid else "FAILED",
                    "stage": "validation",
                    "prompt_version": template.get("prompt_version"),
                    "schema_version": template.get("schema_version") or "v1",
                    "input_file_hashes": {"source_hash": request.source_hash},
                    "skill_steps": {
                        "chunk_id": chunk_id,
                        "template_id": template_id,
                        "errors": validation_result.errors,
                        "warnings": validation_result.warnings,
                        "duration_ms": validation_ms,
                    },
                    "llm_usage": {},
                    "total_cost": 0,
                    "error_message": None if validation_result.is_valid else "; ".join(validation_result.errors),
                }
            )

            record_id = None
            deduped = False
            if request.persist_result and validation_result.is_valid:
                _set_run_state(
                    run_id=run_id,
                    project_id=request.project_id,
                    node_id=request.node_id,
                    status="RUNNING",
                    current_stage="persist",
                    last_success_stage="validation",
                    context={
                        "chunk_id": chunk_id,
                        "template_id": template_id,
                        "source_hash": request.source_hash,
                    },
                )
                from models.db import fetch_record_id_by_fingerprint

                persist_started_at = perf_counter()
                record_id = fetch_record_id_by_fingerprint(
                    input_fingerprint=record_instance_id,
                )
                if record_id:
                    deduped = True
                else:
                    record_id = insert_professional_data(validation_result.normalized)
                persist_ms = int((perf_counter() - persist_started_at) * 1000)
                insert_run_log(
                    {
                        "run_id": run_id,
                        "project_id": request.project_id,
                        "node_id": request.node_id,
                        "record_id": record_id,
                        "status": "SUCCESS",
                        "stage": "persist",
                        "prompt_version": template.get("prompt_version"),
                        "schema_version": template.get("schema_version") or "v1",
                        "input_file_hashes": {"source_hash": request.source_hash},
                        "skill_steps": {
                            "chunk_id": chunk_id,
                            "template_id": template_id,
                            "deduped": deduped,
                            "record_id": record_id,
                            "duration_ms": persist_ms,
                        },
                        "llm_usage": {},
                        "total_cost": 0,
                        "error_message": None,
                    }
                )

            results.append(
                {
                    "chunk_id": chunk_id,
                    "template_id": template_id,
                    "status": "success" if validation_result.is_valid else "failed",
                    "record_id": record_id,
                    "inserted_record_ids": [record_id] if record_id and not deduped else [],
                    "deduped": deduped,
                    "data": validation_result.normalized,
                    "validation_result": {
                        "is_valid": validation_result.is_valid,
                        "errors": validation_result.errors,
                        "warnings": validation_result.warnings,
                        "policy": validation_result.policy,
                    },
                }
            )

        has_failed = any(item.get("status") == "failed" for item in results)
        _set_run_state(
            run_id=run_id,
            project_id=request.project_id,
            node_id=request.node_id,
            status="FAILED" if has_failed else "SUCCESS",
            current_stage="completed",
            last_success_stage="validation",
            context={
                "result_count": len(results),
                "failed_count": sum(1 for item in results if item.get("status") == "failed"),
                "source_hash": request.source_hash,
                "duration_ms": int((perf_counter() - pipeline_started_at) * 1000),
            },
            error_code="commit_partial_failed" if has_failed else None,
            error_message="One or more chunks failed in commit." if has_failed else None,
        )
        return {
            "run_id": run_id,
            "results": results,
        }

    except Exception as exc:
        _set_run_state(
            run_id=run_id,
            project_id=request.project_id,
            node_id=request.node_id,
            status="FAILED",
            current_stage="exception",
            last_success_stage=None,
            context={"source_hash": request.source_hash},
            error_code="commit_exception",
            error_message=str(exc),
        )
        insert_run_log(
            {
                "run_id": run_id,
                "project_id": request.project_id,
                "node_id": request.node_id,
                "record_id": None,
                "status": "FAILED",
                "stage": "exception",
                "prompt_version": "v1",
                "schema_version": "v1",
                "input_file_hashes": {},
                "skill_steps": {},
                "llm_usage": {},
                "total_cost": 0,
                "error_message": f"Commit failed: {str(exc)}",
            }
        )
        raise HTTPException(status_code=500, detail=f"Commit failed: {str(exc)}")


@router.post("/collection/confirm")
async def confirm_result(request: ConfirmRequest):
    """Confirm and persist mapped payload after user approval."""
    run_id = request.run_id or str(uuid.uuid4())
    template_id = (
        request.mapped_payload.get("test_value_json", {}).get("template_id")
        if isinstance(request.mapped_payload.get("test_value_json"), dict)
        else None
    )
    template = fetch_template_by_id(template_id) if template_id else None
    validation_rules = template.get("validation_rules") if template else None
    validation_skill = ValidationSkill(rules_override=validation_rules)
    validation_result = validation_skill.execute(request.mapped_payload, {})

    insert_run_log(
        {
            "run_id": run_id,
            "project_id": request.project_id,
            "node_id": request.node_id,
            "record_id": None,
            "status": "SUCCESS" if validation_result.is_valid else "FAILED",
            "stage": "confirm",
            "prompt_version": "v1",
            "schema_version": "v1",
            "input_file_hashes": {},
            "skill_steps": {
                "errors": validation_result.errors,
                "warnings": validation_result.warnings,
            },
            "llm_usage": {},
            "total_cost": 0,
            "error_message": None if validation_result.is_valid else "; ".join(validation_result.errors),
        }
    )

    if not validation_result.is_valid:
        raise HTTPException(
            status_code=400,
            detail={
                "message": "validation_failed",
                "errors": validation_result.errors,
                "warnings": validation_result.warnings,
                "policy": validation_result.policy,
            },
        )

    record_id = insert_professional_data(validation_result.normalized)
    insert_run_log(
        {
            "run_id": run_id,
            "project_id": request.project_id,
            "node_id": request.node_id,
            "record_id": record_id,
            "status": "SUCCESS",
            "stage": "persist",
            "prompt_version": "v1",
            "schema_version": "v1",
            "input_file_hashes": {},
            "skill_steps": {"record_id": record_id},
            "llm_usage": {},
            "total_cost": 0,
            "error_message": None,
        }
    )

    return {
        "record_id": record_id,
        "run_id": run_id,
        "validation_result": {
            "is_valid": validation_result.is_valid,
            "errors": validation_result.errors,
            "warnings": validation_result.warnings,
            "policy": validation_result.policy,
        },
    }


@router.post("/collection/resume")
async def resume_collection_run(request: ResumeRequest):
    """Resume a failed collection run from post-ingest stage."""
    state = fetch_run_state(request.run_id)
    if not state:
        raise HTTPException(status_code=404, detail="run_not_found")
    context = state.get("context") or {}
    ingest_result = context.get("ingest_result")
    if not ingest_result:
        raise HTTPException(status_code=400, detail="resume_context_missing_ingest_result")

    if state.get("status") == "SUCCESS":
        raise HTTPException(status_code=400, detail="run_already_succeeded")

    from_stage = request.from_stage or "parse"
    if from_stage != "parse":
        raise HTTPException(status_code=400, detail="only_parse_stage_resume_supported")

    try:
        return await _run_post_ingest_pipeline(
            run_id=request.run_id,
            project_id=state["project_id"],
            node_id=state.get("node_id"),
            node_label=context.get("node_label"),
            prompt=context.get("prompt"),
            template_id=context.get("template_id"),
            use_llm=bool(context.get("use_llm", True)),
            persist_result=bool(context.get("persist_result", False)),
            ingest_result=ingest_result,
            file_type=context.get("file_type") or ("pdf" if str(ingest_result.get("filename", "")).lower().endswith(".pdf") else "image"),
            file_size=int(context.get("file_size") or 0),
        )
    except Exception as exc:
        _set_run_state(
            run_id=request.run_id,
            project_id=state["project_id"],
            node_id=state.get("node_id"),
            status="FAILED",
            current_stage="exception",
            last_success_stage=state.get("last_success_stage"),
            context=context,
            error_code="resume_failed",
            error_message=str(exc),
        )
        raise HTTPException(status_code=500, detail=f"Resume failed: {str(exc)}")
