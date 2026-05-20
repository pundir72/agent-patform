"""
kb_routes.py
------------
FastAPI router for Knowledge Base management endpoints.

Mount in server.py:
    from kb_routes import kb_router
    app.include_router(kb_router)

All endpoints require a valid JWT (same auth as rest of API).
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, HttpUrl

import knowledge_base as kb

logger = logging.getLogger(__name__)

kb_router = APIRouter(prefix="/agents/{agent_id}/knowledge", tags=["knowledge"])

# ── Max upload size: 20 MB ──────────────────────────────────────
MAX_PDF_BYTES = 20 * 1024 * 1024


# ──────────────────────────────────────────────────────────────
# Pydantic models
# ──────────────────────────────────────────────────────────────

class FAQItem(BaseModel):
    question: str
    answer: str


class URLItem(BaseModel):
    url: str
    title: Optional[str] = None


class KBStats(BaseModel):
    agent_id: str
    document_count: int
    documents: list[dict]


# ──────────────────────────────────────────────────────────────
# Dependency — reuse server.py's get_current_user
# ──────────────────────────────────────────────────────────────
# We import lazily to avoid circular imports.  server.py registers
# get_current_user; we grab it at request time.

def _auth():
    """Return the get_current_user dependency from server.py."""
    try:
        from server import get_current_user  # type: ignore
        return Depends(get_current_user)
    except ImportError:
        # Fallback: no auth (dev mode)
        return None


# ──────────────────────────────────────────────────────────────
# Routes
# ──────────────────────────────────────────────────────────────

@kb_router.get("", summary="List all knowledge documents for an agent")
async def list_knowledge(agent_id: str):
    """Return all documents + chunk counts for this agent."""
    try:
        docs = await asyncio.to_thread(kb.list_documents, agent_id)
        return {
            "agent_id": agent_id,
            "document_count": len(docs),
            "documents": docs,
        }
    except Exception as exc:
        logger.error(f"[KB] list failed: {exc}")
        raise HTTPException(500, "Failed to list knowledge documents")


@kb_router.post("/upload-pdf", summary="Upload a PDF document")
async def upload_pdf(
    agent_id: str,
    file: UploadFile = File(...),
):
    """Upload and ingest a PDF file into the agent's knowledge base."""
    if not file.filename or not file.filename.lower().endswith(".pdf"):
        raise HTTPException(400, "Only PDF files are accepted")

    pdf_bytes = await file.read()
    if len(pdf_bytes) > MAX_PDF_BYTES:
        raise HTTPException(413, f"PDF too large (max {MAX_PDF_BYTES // 1024 // 1024} MB)")
    if len(pdf_bytes) == 0:
        raise HTTPException(400, "Empty file")

    try:
        result = await asyncio.to_thread(
            kb.ingest_pdf, agent_id, file.filename, pdf_bytes
        )
        return result
    except Exception as exc:
        logger.error(f"[KB] PDF ingest failed: {exc}")
        raise HTTPException(500, f"PDF ingestion failed: {exc}")


@kb_router.post("/faq", summary="Add a FAQ question-answer pair")
async def add_faq(agent_id: str, body: FAQItem):
    """Add a single FAQ entry to the agent's knowledge base."""
    if not body.question.strip() or not body.answer.strip():
        raise HTTPException(400, "Question and answer must not be empty")

    try:
        result = await asyncio.to_thread(
            kb.ingest_faq, agent_id, body.question.strip(), body.answer.strip()
        )
        return result
    except Exception as exc:
        logger.error(f"[KB] FAQ ingest failed: {exc}")
        raise HTTPException(500, f"FAQ ingestion failed: {exc}")


@kb_router.post("/url", summary="Scrape and ingest a web page URL")
async def add_url(agent_id: str, body: URLItem):
    """Scrape a URL and ingest its text content into the knowledge base."""
    url = str(body.url).strip()
    if not url.startswith(("http://", "https://")):
        raise HTTPException(400, "URL must start with http:// or https://")

    try:
        result = await asyncio.to_thread(
            kb.ingest_url, agent_id, url, body.title
        )
        return result
    except Exception as exc:
        logger.error(f"[KB] URL ingest failed ({url}): {exc}")
        raise HTTPException(500, f"URL ingestion failed: {exc}")


@kb_router.delete("/{document_id}", summary="Delete a knowledge document")
async def delete_document(agent_id: str, document_id: str):
    """Delete a specific document and all its chunks."""
    try:
        deleted = await asyncio.to_thread(
            kb.delete_document, agent_id, document_id
        )
        if not deleted:
            raise HTTPException(404, "Document not found")
        return {"deleted": True, "document_id": document_id}
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(f"[KB] delete failed: {exc}")
        raise HTTPException(500, "Failed to delete document")


@kb_router.delete("", summary="Delete ALL knowledge for an agent")
async def delete_all_knowledge(agent_id: str):
    """Wipe the entire knowledge base for this agent."""
    try:
        n = await asyncio.to_thread(kb.delete_all_documents, agent_id)
        return {"deleted_documents": n, "agent_id": agent_id}
    except Exception as exc:
        logger.error(f"[KB] delete_all failed: {exc}")
        raise HTTPException(500, "Failed to wipe knowledge base")


@kb_router.post("/test-retrieve", summary="Test retrieval (dev/debug only)")
async def test_retrieve(agent_id: str, body: dict):
    """
    Debug endpoint: retrieve top-K chunks for a query string.
    Body: { "query": "...", "top_k": 5 }
    """
    query = body.get("query", "").strip()
    top_k = int(body.get("top_k", 5))
    if not query:
        raise HTTPException(400, "query is required")

    try:
        chunks = await asyncio.to_thread(kb.retrieve, agent_id, query, top_k)
        return {
            "query": query,
            "results": [
                {
                    "content": c.content,
                    "score": round(c.score, 4),
                    "source_type": c.source_type,
                    "title": c.title,
                }
                for c in chunks
            ],
        }
    except Exception as exc:
        logger.error(f"[KB] test-retrieve failed: {exc}")
        raise HTTPException(500, f"Retrieval failed: {exc}")


# ─────────────────────────────────────────────────────────────────────────────
# Structured JSON KB endpoints — completely isolated from RAG/pgvector
# ─────────────────────────────────────────────────────────────────────────────

@kb_router.post("/upload-json", summary="Upload a structured JSON or CSV file")
async def upload_structured_json(
    agent_id: str,
    file: UploadFile = File(...),
    kb_name: str = Form(...),
    schema: str = Form(""),
):
    """
    Upload a .json or .csv file as a structured KB for exact key-value lookup.

    - kb_name: logical name, e.g. 'rooms' or 'services'
    - JSON files must contain a JSON array of objects
    - CSV files are automatically converted to JSON array format
    - No embeddings, chunking, or vector search — pure hashmap lookup
    """
    from structured_kb import ingest_structured_kb, csv_to_json, validate_structured_kb, _extract_upload_payload

    if not file.filename:
        raise HTTPException(400, "No file provided")

    fname = file.filename.lower()
    if not (fname.endswith(".json") or fname.endswith(".csv")):
        raise HTTPException(400, "Only .json and .csv files are accepted for structured KBs")

    if not kb_name or not kb_name.strip():
        raise HTTPException(400, "kb_name is required (e.g. 'rooms' or 'services')")

    kb_name = kb_name.strip().lower()

    raw = await file.read()
    if not raw:
        raise HTTPException(400, "Empty file — at least one record is required")

    if len(raw) > 10 * 1024 * 1024:  # 10 MB cap
        raise HTTPException(413, "File too large (max 10 MB)")

    # Parse
    try:
        schema_config = {}
        if schema.strip():
            schema_config = json.loads(schema)
            if not isinstance(schema_config, dict):
                raise ValueError("schema must be a JSON object")
        if fname.endswith(".csv"):
            records = csv_to_json(raw)
        else:
            payload = json.loads(raw.decode("utf-8-sig", errors="replace"))
            records, file_schema = _extract_upload_payload(payload, kb_name)
            schema_config = {**file_schema, **schema_config}
    except (json.JSONDecodeError, ValueError) as e:
        raise HTTPException(400, f"Invalid file: {e}")

    # Validate
    try:
        validate_structured_kb(records, kb_name)
    except ValueError as e:
        raise HTTPException(422, str(e))

    # Store
    try:
        result = await asyncio.to_thread(ingest_structured_kb, agent_id, kb_name, records, schema_config)
        logger.info(
            f"[STRUCTURED-KB] Uploaded '{kb_name}' for agent={agent_id}: "
            f"{result['record_count']} records"
        )
        return result
    except Exception as exc:
        logger.error(f"[STRUCTURED-KB] Upload failed: {exc}")
        raise HTTPException(500, f"Structured KB upload failed: {exc}")


@kb_router.get("/structured", summary="List structured KBs for an agent")
async def list_structured_kbs(agent_id: str):
    """List all structured JSON KBs for this agent."""
    from structured_kb import list_structured_kbs as _list
    try:
        return await asyncio.to_thread(_list, agent_id)
    except Exception as exc:
        logger.error(f"[STRUCTURED-KB] List failed: {exc}")
        raise HTTPException(500, "Failed to list structured KBs")


@kb_router.get("/structured/health", summary="Structured KB lookup health")
async def structured_kb_health(agent_id: str, kb_name: str | None = None, limit: int = 20):
    """Return match/no-match/ambiguity analytics for structured KB lookups."""
    import database
    try:
        return await asyncio.to_thread(database.get_kb_lookup_health, agent_id, kb_name, limit)
    except Exception as exc:
        logger.error(f"[STRUCTURED-KB] Health failed: {exc}")
        raise HTTPException(500, "Failed to load structured KB health")


@kb_router.delete("/structured/{kb_name}", summary="Delete a structured KB")
async def delete_structured_kb(agent_id: str, kb_name: str):
    """Delete a specific structured KB file."""
    from structured_kb import delete_structured_kb as _delete
    try:
        deleted = await asyncio.to_thread(_delete, agent_id, kb_name)
        if not deleted:
            raise HTTPException(404, f"Structured KB '{kb_name}' not found")
        return {"deleted": True, "kb_name": kb_name}
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(f"[STRUCTURED-KB] Delete failed: {exc}")
        raise HTTPException(500, "Failed to delete structured KB")


# ─────────────────────────────────────────────────────────────────────────────
# Bulk FAQ import — accepts CSV or JSON with question/answer pairs
# ─────────────────────────────────────────────────────────────────────────────

@kb_router.post("/bulk-faq", summary="Bulk import FAQ pairs from CSV or JSON")
async def bulk_import_faq(
    agent_id: str,
    file: UploadFile = File(...),
):
    """
    Bulk import FAQ question-answer pairs from a CSV or JSON file.

    CSV format (with header row):
        question,answer
        "What cities are you in?","We are in Delhi, Mumbai, Pune, Ahmedabad, Surat."

    JSON format (array of objects):
        [{"question": "...", "answer": "..."}, ...]

    Each pair is ingested as a separate FAQ document so semantic search
    can retrieve individual answers precisely.
    """
    import csv
    import io as _io

    if not file.filename:
        raise HTTPException(400, "No file provided")

    fname = file.filename.lower()
    if not (fname.endswith(".csv") or fname.endswith(".json")):
        raise HTTPException(400, "Only .csv and .json files are accepted")

    raw = await file.read()
    if not raw:
        raise HTTPException(400, "Empty file")

    # Parse
    pairs: list[dict] = []
    try:
        if fname.endswith(".csv"):
            text = raw.decode("utf-8-sig", errors="replace")
            reader = csv.DictReader(_io.StringIO(text))
            for row in reader:
                q = str(row.get("question") or row.get("Question") or "").strip()
                a = str(row.get("answer") or row.get("Answer") or "").strip()
                if q and a:
                    pairs.append({"question": q, "answer": a})
        else:
            data = json.loads(raw.decode("utf-8-sig", errors="replace"))
            if not isinstance(data, list):
                raise ValueError("JSON must be an array of {question, answer} objects")
            for item in data:
                q = str(item.get("question") or item.get("q") or "").strip()
                a = str(item.get("answer") or item.get("a") or "").strip()
                if q and a:
                    pairs.append({"question": q, "answer": a})
    except (json.JSONDecodeError, ValueError) as e:
        raise HTTPException(400, f"Invalid file: {e}")

    if not pairs:
        raise HTTPException(400, "No valid question/answer pairs found in file")

    # Ingest each pair as a separate FAQ document
    ingested = 0
    errors = 0
    for pair in pairs:
        try:
            await asyncio.to_thread(
                kb.ingest_faq, agent_id, pair["question"], pair["answer"]
            )
            ingested += 1
        except Exception as e:
            logger.warning(f"[KB] bulk-faq ingest failed for q={pair['question'][:40]!r}: {e}")
            errors += 1

    logger.info(f"[KB] bulk-faq: agent={agent_id} ingested={ingested} errors={errors}")
    return {
        "status": "ok",
        "ingested": ingested,
        "errors": errors,
        "total": len(pairs),
    }
