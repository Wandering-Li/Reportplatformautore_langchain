# YanLi_modification

## Summary of changes in this session

### Backend LangChain refactor (collection pipeline)
- Replaced direct LLM calls in routes with LangChain tool wrappers.
- Updated `backend/api/collection_routes.py` to use:
  - `ParseSkill` (LangChain tool wrapper)
  - `TemplateProfileSkill` (LangChain tool wrapper)
  - `ExtractionSkill` (new tool for structured extraction)
- Added `backend/services/skills/extraction_tool.py`.
- Rewrote `backend/services/skills/parse_skill.py` to:
  - define `@tool("parse_document")`
  - use `ainvoke` and async LLM calls when `use_llm=True`
- Rewrote `backend/services/skills/template_profile_skill.py` to:
  - define `@tool("profile_template")`
  - expose `TemplateProfileSkill.execute()` as an async wrapper
- Removed temporary files:
  - `backend/services/skills/parse_skill2.py`
  - `backend/api/collection_routes2.py`
- Backups kept:
  - `backend/services/skills/parse_skill.py.save`
  - `backend/api/collection_routes.py.save`

### Dependency updates
- `backend/requirements.txt`:
  - Unlocked pydantic: `pydantic>=2.7.4,<3.0.0`
  - Locked LangChain: `langchain==1.2.0`

### Environment fixes for local run
- `backend/.env` path corrections:
  - `STORAGE_BASE_PATH` updated to the current repo path
  - `POPPLER_BIN_PATH` updated to the bundled poppler path

### Local debugging context (no code changes)
- Identified PowerShell profile error caused by stale conda init path.
- Resolved Python stub priority issues by disabling App Execution Aliases.

## Files touched (code/config)
- `backend/api/collection_routes.py`
- `backend/services/skills/parse_skill.py`
- `backend/services/skills/template_profile_skill.py`
- `backend/services/skills/extraction_tool.py` (new)
- `backend/requirements.txt`
- `backend/.env`

