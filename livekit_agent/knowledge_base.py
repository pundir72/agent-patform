"""
knowledge_base.py
-----------------
RAG knowledge base for Voice AI Agents.

Storage  : PostgreSQL + pgvector (vectors only; agent/call data stays in SQLite)
Embedding: OpenAI text-embedding-3-small  (1536 dims, cheap & fast)
Retrieval: cosine similarity, top-K chunks injected into LLM system prompt

Supported source types
  - pdf      : uploaded PDF file (bytes)
  - faq      : question + answer pair
  - url      : web page scraped at ingest time
  - text     : plain text snippet

Environment variables required
  OPENAI_API_KEY
  KB_DATABASE_URL   e.g. postgresql://voiceai:secret@localhost:5432/voiceai
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import re
import textwrap
import time
import uuid
from dataclasses import dataclass
from typing import Any

import httpx
import psycopg2
import psycopg2.extras
from psycopg2 import pool
from openai import OpenAI

logger = logging.getLogger("knowledge-base")

# BOLNA.AI OPTIMIZATION: Connection pooling for PostgreSQL
# Prevents connection overhead on every KB query (major latency improvement)
_connection_pool: pool.SimpleConnectionPool | None = None

# ──────────────────────────────────────────────
# Config
# ──────────────────────────────────────────────
EMBEDDING_MODEL = "text-embedding-3-small"
EMBEDDING_DIMS  = 1536
CHUNK_SIZE      = 400       # words per chunk
CHUNK_OVERLAP   = 50        # words overlap between adjacent chunks
TOP_K_DEFAULT   = 5         # chunks returned per query
MAX_CONTEXT_CHARS = 3000    # hard cap on injected KB text

_openai_client: OpenAI | None = None


def _get_openai() -> OpenAI:
    global _openai_client
    if _openai_client is None:
        _openai_client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])
    return _openai_client


def _get_db_url() -> str:
    url = os.getenv("KB_DATABASE_URL")
    if not url:
        raise RuntimeError("KB_DATABASE_URL env var is not set")
    return url


# ──────────────────────────────────────────────
# DB helpers
# ──────────────────────────────────────────────

def _init_connection_pool():
    """Initialize the connection pool (called once on first use)."""
    global _connection_pool
    if _connection_pool is None:
        try:
            # BOLNA.AI STANDARD: Pool of 5-20 connections for production workloads
            _connection_pool = pool.SimpleConnectionPool(
                minconn=2,
                maxconn=10,
                dsn=_get_db_url(),
                connect_timeout=3
            )
            logger.info("[KB] Connection pool initialized (2-10 connections)")
        except Exception as e:
            logger.error(f"[KB] Failed to initialize connection pool: {e}")
            raise


def get_conn():
    """
    Return a pooled psycopg2 connection (caller must call putconn() when done).
    
    BOLNA.AI OPTIMIZATION: Uses connection pooling instead of creating new connections.
    This reduces latency by ~50-100ms per KB query.
    """
    global _connection_pool
    if _connection_pool is None:
        _init_connection_pool()
    
    try:
        conn = _connection_pool.getconn()
        psycopg2.extras.register_uuid(conn)
        conn.autocommit = False
        return conn
    except Exception as e:
        logger.error(f"[KB] Failed to get connection from pool: {e}")
        # Fallback to direct connection if pool fails
        conn = psycopg2.connect(_get_db_url(), connect_timeout=3)
        psycopg2.extras.register_uuid(conn)
        conn.autocommit = False
        return conn


def putconn(conn):
    """Return a connection to the pool."""
    global _connection_pool
    if _connection_pool is not None:
        try:
            _connection_pool.putconn(conn)
        except Exception as e:
            logger.warning(f"[KB] Failed to return connection to pool: {e}")
            try:
                conn.close()
            except:
                pass
    else:
        try:
            conn.close()
        except:
            pass


def init_db() -> None:
    """Create tables + pgvector extension if they don't exist."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            # Each statement must be a separate cur.execute() call —
            # psycopg2 does not support multiple statements in one call.

            cur.execute("CREATE EXTENSION IF NOT EXISTS vector;")

            cur.execute("""
                CREATE TABLE IF NOT EXISTS kb_documents (
                    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                    agent_id    TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    title       TEXT NOT NULL,
                    source_url  TEXT,
                    file_hash   TEXT,
                    metadata    JSONB DEFAULT '{}',
                    created_at  TIMESTAMPTZ DEFAULT NOW()
                )
            """)

            cur.execute(f"""
                CREATE TABLE IF NOT EXISTS kb_chunks (
                    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                    document_id UUID NOT NULL REFERENCES kb_documents(id) ON DELETE CASCADE,
                    agent_id    TEXT NOT NULL,
                    chunk_index INT  NOT NULL,
                    content     TEXT NOT NULL,
                    embedding   vector({EMBEDDING_DIMS}),
                    created_at  TIMESTAMPTZ DEFAULT NOW()
                )
            """)

            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_kb_chunks_agent
                    ON kb_chunks(agent_id)
            """)

            # hnsw works on empty tables; ivfflat requires existing rows.
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_kb_chunks_embedding
                    ON kb_chunks USING hnsw (embedding vector_cosine_ops)
            """)

        conn.commit()
        logger.info("[KB] Database initialised")
    except Exception as exc:
        conn.rollback()
        logger.error(f"[KB] init_db failed: {exc}")
        raise
    finally:
        putconn(conn)


# ──────────────────────────────────────────────
# Text extraction
# ──────────────────────────────────────────────

def _extract_pdf_text(pdf_bytes: bytes) -> str:
    """Extract plain text from PDF bytes using pypdf."""
    try:
        import pypdf
        reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
        parts = []
        for page in reader.pages:
            text = page.extract_text() or ""
            parts.append(text)
        return "\n\n".join(parts)
    except Exception as exc:
        logger.error(f"[KB] PDF extraction failed: {exc}")
        raise


def _scrape_url(url: str) -> str:
    """Fetch a web page and return its plain text (basic, no JS rendering)."""
    try:
        resp = httpx.get(url, timeout=15, follow_redirects=True,
                         headers={"User-Agent": "VoiceAI-KB-Scraper/1.0"})
        resp.raise_for_status()
        # Strip HTML tags
        html = resp.text
        text = re.sub(r"<style[^>]*>.*?</style>", " ", html, flags=re.S)
        text = re.sub(r"<script[^>]*>.*?</script>", " ", text, flags=re.S)
        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"\s{3,}", "\n\n", text)
        return text.strip()
    except Exception as exc:
        logger.error(f"[KB] URL scrape failed ({url}): {exc}")
        raise


# ──────────────────────────────────────────────
# Chunking
# ──────────────────────────────────────────────

def _chunk_text(text: str, chunk_size: int = CHUNK_SIZE,
                overlap: int = CHUNK_OVERLAP) -> list[str]:
    words = text.split()
    if not words:
        return []
    chunks = []
    step = max(1, chunk_size - overlap)
    for i in range(0, len(words), step):
        chunk = " ".join(words[i : i + chunk_size])
        if chunk.strip():
            chunks.append(chunk.strip())
        if i + chunk_size >= len(words):
            break
    return chunks


# ──────────────────────────────────────────────
# Embedding
# ──────────────────────────────────────────────

def _embed_texts(texts: list[str]) -> list[list[float]]:
    """Embed a list of texts, batching to stay under API limits."""
    BATCH = 100
    all_vectors: list[list[float]] = []
    client = _get_openai()
    for i in range(0, len(texts), BATCH):
        batch = texts[i : i + BATCH]
        resp = client.embeddings.create(model=EMBEDDING_MODEL, input=batch)
        all_vectors.extend([item.embedding for item in resp.data])
    return all_vectors


def _embed_query(query: str) -> list[float]:
    client = _get_openai()
    resp = client.embeddings.create(model=EMBEDDING_MODEL, input=[query])
    return resp.data[0].embedding


# ──────────────────────────────────────────────
# Ingest pipeline
# ──────────────────────────────────────────────

def _ingest_chunks(conn, document_id: str, agent_id: str,
                   chunks: list[str]) -> int:
    """Embed and insert chunks for a document. Returns chunk count."""
    if not chunks:
        return 0

    vectors = _embed_texts(chunks)

    with conn.cursor() as cur:
        psycopg2.extras.execute_values(
            cur,
            """
            INSERT INTO kb_chunks (document_id, agent_id, chunk_index, content, embedding)
            VALUES %s
            """,
            [
                (document_id, agent_id, idx, text,
                 psycopg2.extensions.AsIs(f"'{vec}'::vector"))
                for idx, (text, vec) in enumerate(zip(chunks, vectors))
            ],
        )
    return len(chunks)


def ingest_pdf(agent_id: str, filename: str,
               pdf_bytes: bytes) -> dict[str, Any]:
    """Ingest a PDF into the knowledge base. Returns document metadata."""
    file_hash = hashlib.sha256(pdf_bytes).hexdigest()
    text = _extract_pdf_text(pdf_bytes)
    chunks = _chunk_text(text)

    conn = get_conn()
    try:
        # Dedup by hash
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM kb_documents WHERE agent_id=%s AND file_hash=%s",
                (agent_id, file_hash),
            )
            row = cur.fetchone()
            if row:
                return {"document_id": str(row[0]), "chunks": 0,
                        "status": "duplicate"}

        doc_id = str(uuid.uuid4())
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO kb_documents
                   (id, agent_id, source_type, title, file_hash)
                   VALUES (%s, %s, 'pdf', %s, %s)""",
                (doc_id, agent_id, filename, file_hash),
            )

        n = _ingest_chunks(conn, doc_id, agent_id, chunks)
        conn.commit()
        logger.info(f"[KB] PDF ingested: agent={agent_id} doc={doc_id} chunks={n}")
        return {"document_id": doc_id, "chunks": n, "status": "ok",
                "title": filename}
    except Exception:
        conn.rollback()
        raise
    finally:
        putconn(conn)


def ingest_faq(agent_id: str, question: str, answer: str) -> dict[str, Any]:
    """Ingest a single FAQ pair."""
    text = f"Q: {question}\nA: {answer}"
    chunks = [text]  # FAQ pairs are typically short — keep as single chunk

    conn = get_conn()
    try:
        doc_id = str(uuid.uuid4())
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO kb_documents
                   (id, agent_id, source_type, title, metadata)
                   VALUES (%s, %s, 'faq', %s, %s)""",
                (doc_id, agent_id,
                 question[:120],
                 psycopg2.extras.Json({"question": question, "answer": answer})),
            )
        n = _ingest_chunks(conn, doc_id, agent_id, chunks)
        conn.commit()
        return {"document_id": doc_id, "chunks": n, "status": "ok",
                "title": question[:120]}
    except Exception:
        conn.rollback()
        raise
    finally:
        putconn(conn)


def ingest_url(agent_id: str, url: str,
               title: str | None = None) -> dict[str, Any]:
    """Scrape a URL and ingest its text content."""
    text = _scrape_url(url)
    chunks = _chunk_text(text)
    doc_title = title or url

    conn = get_conn()
    try:
        doc_id = str(uuid.uuid4())
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO kb_documents
                   (id, agent_id, source_type, title, source_url)
                   VALUES (%s, %s, 'url', %s, %s)""",
                (doc_id, agent_id, doc_title, url),
            )
        n = _ingest_chunks(conn, doc_id, agent_id, chunks)
        conn.commit()
        logger.info(f"[KB] URL ingested: agent={agent_id} url={url} chunks={n}")
        return {"document_id": doc_id, "chunks": n, "status": "ok",
                "title": doc_title}
    except Exception:
        conn.rollback()
        raise
    finally:
        putconn(conn)


# ──────────────────────────────────────────────
# Retrieval
# ──────────────────────────────────────────────

@dataclass
class KBChunk:
    content: str
    score: float
    source_type: str
    title: str


def retrieve(agent_id: str, query: str,
             top_k: int = TOP_K_DEFAULT) -> list[KBChunk]:
    """
    Return the top-K most relevant chunks for a query.
    Called at the start of each LLM turn in StandardPipeline.
    """
    t0 = time.monotonic()
    vec = _embed_query(query)
    vec_str = "[" + ",".join(map(str, vec)) + "]"

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT c.content,
                       1 - (c.embedding <=> %s::vector) AS score,
                       d.source_type,
                       d.title
                FROM   kb_chunks c
                JOIN   kb_documents d ON d.id = c.document_id
                WHERE  c.agent_id = %s
                ORDER  BY c.embedding <=> %s::vector
                LIMIT  %s
                """,
                (vec_str, agent_id, vec_str, top_k),
            )
            rows = cur.fetchall()
    finally:
        putconn(conn)

    elapsed = (time.monotonic() - t0) * 1000
    logger.debug(f"[KB] retrieve agent={agent_id} query='{query[:60]}' "
                 f"results={len(rows)} latency={elapsed:.0f}ms")

    return [KBChunk(content=r[0], score=r[1], source_type=r[2], title=r[3])
            for r in rows]


def build_kb_context(agent_id: str, query: str,
                     top_k: int = TOP_K_DEFAULT,
                     min_score: float = 0.30) -> str | None:
    """
    Retrieve relevant chunks and format them as a context block for the
    LLM system prompt.  Returns None if no relevant chunks are found.

    Inject into system prompt like:
        system_prompt += "\\n\\n" + (kb_context or "")
    """
    chunks = retrieve(agent_id, query, top_k=top_k)
    relevant = [c for c in chunks if c.score >= min_score]
    if not relevant:
        return None

    parts = ["## Relevant Knowledge Base Context\n"
             "Use the following information to answer the user accurately.\n"]
    total_chars = 0
    for chunk in relevant:
        entry = f"[{chunk.source_type.upper()} — {chunk.title}]\n{chunk.content}\n"
        if total_chars + len(entry) > MAX_CONTEXT_CHARS:
            break
        parts.append(entry)
        total_chars += len(entry)

    return "\n".join(parts)


# ──────────────────────────────────────────────
# Document management
# ──────────────────────────────────────────────

def has_documents(agent_id: str) -> bool:
    """Return True if the agent has at least one KB document. Fast COUNT query."""
    try:
        conn = get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM kb_documents WHERE agent_id=%s LIMIT 1",
                    (agent_id,),
                )
                return cur.fetchone() is not None
        finally:
            putconn(conn)
    except Exception as exc:
        logger.warning(f"[KB] has_documents check failed for agent={agent_id}: {exc}")
        return False


def list_documents(agent_id: str) -> list[dict]:
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT d.id, d.source_type, d.title, d.source_url,
                       d.created_at,
                       COUNT(c.id) AS chunk_count
                FROM   kb_documents d
                LEFT   JOIN kb_chunks c ON c.document_id = d.id
                WHERE  d.agent_id = %s
                GROUP  BY d.id
                ORDER  BY d.created_at DESC
                """,
                (agent_id,),
            )
            rows = cur.fetchall()
        return [dict(r) for r in rows]
    finally:
        putconn(conn)


def delete_document(agent_id: str, document_id: str) -> bool:
    """Delete a document and all its chunks (CASCADE). Returns True if deleted."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM kb_documents WHERE id=%s AND agent_id=%s",
                (document_id, agent_id),
            )
            deleted = cur.rowcount > 0
        conn.commit()
        return deleted
    except Exception:
        conn.rollback()
        raise
    finally:
        putconn(conn)


def delete_all_documents(agent_id: str) -> int:
    """Delete ALL knowledge for an agent. Returns number of documents deleted."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM kb_documents WHERE agent_id=%s",
                (agent_id,),
            )
            n = cur.rowcount
        conn.commit()
        return n
    except Exception:
        conn.rollback()
        raise
    finally:
        putconn(conn)


# ──────────────────────────────────────────────
# Compatibility helpers called by ivr_bridge and token_server
# ──────────────────────────────────────────────

def query_knowledge_base(agent_config: dict, query: str,
                         max_results: int = 5) -> str:
    """
    Called by ivr_bridge search_knowledge_base tool.
    Returns a formatted string of relevant KB chunks, or empty string if none.

    agent_config: the full agent dict (must contain 'id' key)
    query: the user's question / search string
    max_results: how many chunks to return (maps to top_k)
    """
    agent_id = agent_config.get("id", "") if isinstance(agent_config, dict) else str(agent_config)
    if not agent_id:
        return "Knowledge base not available — agent ID missing."
    try:
        ctx = build_kb_context(agent_id, query, top_k=max_results, min_score=0.10)
        return ctx or ""
    except Exception as exc:
        logger.warning(f"[KB] query_knowledge_base failed for agent={agent_id}: {exc}")
        return ""


def build_chat_context(agent_config: dict, user_message: str,
                       top_k: int = 5) -> str | None:
    """
    Called by token_server chat endpoint.
    Returns KB context string to prepend to LLM messages, or None if no match.

    agent_config: the full agent dict (must contain 'id' key)
    user_message: the user's chat message
    """
    agent_id = agent_config.get("id", "") if isinstance(agent_config, dict) else str(agent_config)
    if not agent_id:
        return None
    try:
        return build_kb_context(agent_id, user_message, top_k=top_k, min_score=0.28)
    except Exception as exc:
        logger.warning(f"[KB] build_chat_context failed for agent={agent_id}: {exc}")
        return None