"""Note search and opt-in processing of versioned embeddings."""

import argparse
import json
import math
import os
import queue
import re
from datetime import date
from threading import Lock, Thread
from urllib.parse import urlparse

import requests


# The revision must be an immutable Hugging Face commit, not a mutable branch.
MODEL_PATTERN = re.compile(r"^sentence-transformers/all-MiniLM-L6-v2@[0-9a-f]{40}$")
_SERVICE_SLOT = Lock()
_SERVICE_DEADLINE = 4.5
NOTES = """
    SELECT 'injury_logs'::text AS source, i.id::text AS source_id,
           i.log_date::date AS note_date, i.log_type::text AS note_type,
           i.original_text AS text, i.activity_id::text AS activity_id
    FROM injury_logs i WHERE i.original_text IS NOT NULL AND i.original_text <> ''
    UNION ALL
    SELECT 'activity_events', e.activity_id::text,
           COALESCE(t.activity_date::date, e.created_at::date),
           'activity_feedback', e.note, e.activity_id::text
    FROM activity_events e LEFT JOIN training_metrics t ON t.activity_id = e.activity_id
    WHERE e.note IS NOT NULL AND e.note <> ''
"""


def _configured_service():
    url = os.getenv("NOTE_EMBEDDING_URL", "").strip()
    model = os.getenv("NOTE_EMBEDDING_MODEL", "").strip()
    if not url or not MODEL_PATTERN.fullmatch(model):
        raise ValueError("embedding service URL or immutable compatible model revision not configured")
    parsed = urlparse(url)
    if not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("invalid embedding service URL")
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "::1", "localhost")
    ):
        raise ValueError("embedding service requires HTTPS except on loopback")
    return url, model


def embed(text, url, model):
    """Request a vector from the configured private service without loading a model."""
    if not _SERVICE_SLOT.acquire(blocking=False):
        raise ValueError("embedding service request is still in progress")
    result = queue.Queue(maxsize=1)

    def request():
        try:
            outcome = (True, _request_embedding(text, url, model))
        except Exception as error:
            outcome = (False, error)
        finally:
            _SERVICE_SLOT.release()
        result.put(outcome)

    Thread(target=request, daemon=True).start()
    try:
        ok, value = result.get(timeout=_SERVICE_DEADLINE)
    except queue.Empty:
        raise ValueError("embedding service deadline exceeded") from None
    if not ok:
        raise value
    return value


def _request_embedding(text, url, model):
    response = requests.post(
        url, json={"text": text, "model": model}, timeout=(1.0, 3.0),
        allow_redirects=False,
    )
    response.raise_for_status()
    if response.status_code != 200:
        raise ValueError("embedding service returned a non-200 response")
    data = response.json()
    vector = data.get("embedding") if isinstance(data, dict) else None
    if (not isinstance(data, dict) or data.get("model") != model
            or not isinstance(vector, list) or len(vector) != 384
            or any(isinstance(v, bool) or not isinstance(v, (int, float))
                   or not math.isfinite(v) for v in vector)
            or not any(vector)):
        raise ValueError("embedding service returned an incompatible model or vector")
    return vector


def _has_index(cur):
    cur.execute("SELECT to_regclass('public.note_embeddings') AS name")
    return cur.fetchone()["name"] is not None


def audit(conn, model):
    """Count current, pending and stale indexed notes; legacy vectors are unverified."""
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) AS total, count(embedding) AS with_vector FROM injury_logs")
        legacy = dict(cur.fetchone())
        indexed = _has_index(cur)
        if not indexed:
            cur.execute(f"WITH notes AS ({NOTES}) SELECT count(*) AS total FROM notes")
            return {"index_installed": False, "total": cur.fetchone()["total"],
                    "legacy": legacy, "legacy_provenance": "unknown"}
        cur.execute(f"""
            WITH notes AS ({NOTES})
            SELECT count(*) AS total,
                   count(*) FILTER (WHERE e.source_text = n.text) AS current,
                   count(*) FILTER (WHERE e.source_id IS NULL) AS missing,
                   count(*) FILTER (WHERE e.source_id IS NOT NULL AND e.source_text <> n.text) AS stale
            FROM notes n LEFT JOIN note_embeddings e
              ON e.source = n.source AND e.source_id = n.source_id AND e.model_id = %s
        """, (model,))
        counts = dict(cur.fetchone())
        cur.execute(f"""
            WITH notes AS ({NOTES})
            SELECT count(*) AS orphaned FROM note_embeddings e
            LEFT JOIN notes n ON n.source = e.source AND n.source_id = e.source_id
            WHERE e.model_id = %s AND n.source_id IS NULL
        """, (model,))
        return {"index_installed": True, **counts, "orphaned": cur.fetchone()["orphaned"],
                "legacy": legacy, "legacy_provenance": "unknown"}


def process_pending(conn, url, model, batch_size=100):
    """Process a bounded batch; changed/deleted notes cannot acquire stale vectors."""
    if not MODEL_PATTERN.fullmatch(model) or not 1 <= batch_size <= 1000:
        raise ValueError("invalid model or batch size")
    with conn.cursor() as cur:
        if not _has_index(cur):
            raise RuntimeError("note_embeddings schema is not installed")
        cur.execute(f"""
            WITH notes AS ({NOTES})
            SELECT n.source, n.source_id, n.text FROM notes n
            LEFT JOIN note_embeddings e
              ON e.source = n.source AND e.source_id = n.source_id AND e.model_id = %s
            WHERE e.source_id IS NULL OR e.source_text IS DISTINCT FROM n.text
            ORDER BY n.source, n.source_id LIMIT %s
        """, (model, batch_size))
        pending = [dict(row) for row in cur.fetchall()]
    updated = 0
    for row in pending:
        vector = embed(row["text"], url, model)
        with conn.cursor() as cur:
            cur.execute(f"""
                WITH notes AS ({NOTES})
                INSERT INTO note_embeddings (source, source_id, model_id, source_text, embedding)
                SELECT n.source, n.source_id, %s, n.text, %s::vector FROM notes n
                WHERE n.source = %s AND n.source_id = %s AND n.text = %s
                ON CONFLICT (source, source_id, model_id) DO UPDATE
                SET source_text = EXCLUDED.source_text, embedding = EXCLUDED.embedding
                WHERE note_embeddings.source_text IS DISTINCT FROM EXCLUDED.source_text
            """, (model, str(vector), row["source"], row["source_id"], row["text"]))
            updated += cur.rowcount
        conn.commit()
    return {"selected": len(pending), "updated": updated}


def search(conn, query, start_date=None, end_date=None, note_type=None,
           activity_id=None, limit=10, *, active_only=False):
    if not isinstance(query, str) or not query.strip():
        raise ValueError("query must not be empty")
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
        raise ValueError("limit must be between 1 and 100")
    start = date.fromisoformat(start_date) if start_date else None
    end = date.fromisoformat(end_date) if end_date else None
    if start and end and start > end:
        raise ValueError("start_date must not be after end_date")
    clauses, params = [], []
    for field, value, operator in (("note_date", start, ">="), ("note_date", end, "<="),
                                    ("note_type", note_type, "="), ("activity_id", activity_id, "=")):
        if value is not None:
            clauses.append(f"n.{field} {operator} %s")
            params.append(value)
    filters = "".join(f" AND {clause}" for clause in clauses)
    if active_only:
        filters += """ AND (n.note_type NOT IN ('workout_note', 'workout_description', 'activity_feedback')
            OR n.activity_id IS NULL OR EXISTS
            (SELECT 1 FROM training_metrics t WHERE t.activity_id = n.activity_id AND t.is_deleted = false))"""
    limitations = []
    model = None
    vector = None
    try:
        url, model = _configured_service()
        with conn.cursor() as cur:
            indexed = _has_index(cur)
        if indexed:
            vector = embed(query, url, model)
        else:
            limitations.append("Versioned embedding index is not installed.")
    except (ValueError, requests.RequestException) as error:
        limitations.append(f"Semantic service unavailable or incompatible: {error}")
    with conn.cursor() as cur:
        if vector is not None:
            cur.execute(f"""
                WITH notes AS ({NOTES})
                SELECT n.*, 1 - (e.embedding <=> %s::vector) AS similarity
                FROM notes n JOIN note_embeddings e ON e.source = n.source
                  AND e.source_id = n.source_id AND e.model_id = %s AND e.source_text = n.text
                WHERE true {filters}
                ORDER BY e.embedding <=> %s::vector, n.source, n.source_id LIMIT %s
            """, (str(vector), model, *params, str(vector), limit))
            mode = "semantic"
            limitations.append("Only current embeddings for the configured model are searched; pending and legacy vectors are excluded.")
        else:
            escaped = query.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            cur.execute(f"""
                WITH notes AS ({NOTES})
                SELECT n.* FROM notes n
                WHERE n.text ILIKE %s ESCAPE E'\\\\' {filters}
                ORDER BY n.note_date DESC NULLS LAST, n.source, n.source_id LIMIT %s
            """, (f"%{escaped}%", *params, limit))
            mode = "text"
            limitations.append("Literal case-insensitive substring search; synonyms and accent variants may not match.")
        rows = [dict(row) for row in cur.fetchall()]
    for row in rows:
        if row["note_date"] is not None:
            row["note_date"] = row["note_date"].isoformat()
    return {"mode": mode, "results": rows, "limitations": limitations}


def main():
    import psycopg2
    from psycopg2.extras import RealDictCursor
    from dotenv import load_dotenv

    load_dotenv()
    parser = argparse.ArgumentParser(description="Audit or process versioned note embeddings.")
    parser.add_argument("action", choices=("audit", "process"))
    parser.add_argument("--batch-size", type=int, default=100)
    args = parser.parse_args()
    model = os.getenv("NOTE_EMBEDDING_MODEL", "")
    if not MODEL_PATTERN.fullmatch(model):
        parser.error("NOTE_EMBEDDING_MODEL must name all-MiniLM-L6-v2 and an immutable 40-character revision")
    uri = os.getenv("SUPABASE_POOLER_DB_URI") or os.getenv("SUPABASE_DB_URI")
    if not uri:
        parser.error("SUPABASE_POOLER_DB_URI or SUPABASE_DB_URI is required")
    with psycopg2.connect(uri, cursor_factory=RealDictCursor) as conn:
        if args.action == "audit":
            result = audit(conn, model)
        else:
            url, model = _configured_service()
            result = process_pending(conn, url, model, args.batch_size)
        print(json.dumps(result))


if __name__ == "__main__":
    main()
