"""
app/sales_copilot/style_memory.py
AI Sales Copilot V2 — Dynamic Situational Style-RAG Vector Store.
Stores L2-normalized 768-dim `gemini-embedding-001` vectors in PostgreSQL REAL[]
(compatible with postgres:15-alpine without requiring pgvector or numpy) with
an in-RAM cosine similarity cache (<15ms over 1,500+ rows).
"""

import asyncio
import hashlib
import logging
import math
import os
import time
from typing import Any, Dict, List, Optional, Sequence

from psycopg2.extras import RealDictCursor

logger = logging.getLogger(__name__)

EMBEDDING_MODEL = os.getenv("COPILOT_EMBEDDING_MODEL", "gemini-embedding-001")
EMBEDDING_DIM = 768
_CACHE_TTL_SEC = 300.0


def l2_normalize(vec: Sequence[float]) -> List[float]:
    norm = math.sqrt(sum(float(x) * float(x) for x in vec))
    if norm <= 1e-12:
        return [0.0 for _ in vec]
    return [float(x) / norm for x in vec]


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        fx = float(x)
        fy = float(y)
        dot += fx * fy
        na += fx * fx
        nb += fy * fy
    if na <= 1e-12 or nb <= 1e-12:
        return 0.0
    return dot / (math.sqrt(na) * math.sqrt(nb))


def compute_episode_hash(client_turn: str, tamer_reply: str) -> str:
    norm = f"{(client_turn or '').strip().lower()}||{(tamer_reply or '').strip().lower()}"
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:32]


def _col(row: Any, key: str, default: Any = None) -> Any:
    if row is None:
        return default
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        return row[key]
    except (TypeError, KeyError, IndexError):
        return default


class StyleMemoryStore:
    def __init__(
        self,
        db_helper=None,
        db_conn=None,
        embedding_model: Optional[str] = None,
        embedding_dim: int = EMBEDDING_DIM,
    ):
        self.db_helper = db_helper
        self._conn = db_conn
        self.embedding_model = (embedding_model or EMBEDDING_MODEL).strip()
        self.embedding_dim = int(embedding_dim)
        self._cache_rows: List[Dict[str, Any]] = []
        self._cache_loaded_at: float = 0.0

    def _get_conn(self):
        if self.db_helper is not None:
            self.db_helper.check_connection()
            return self.db_helper.conn
        return self._conn

    def invalidate_cache(self) -> None:
        self._cache_loaded_at = 0.0
        self._cache_rows = []

    async def embed_texts(
        self,
        texts: List[str],
        task_type: str = "RETRIEVAL_DOCUMENT",
        timeout_sec: float = 15.0,
    ) -> List[Optional[List[float]]]:
        clean_texts = [str(t or "").strip()[:1200] for t in texts]
        if not clean_texts:
            return []
        api_key = os.getenv("GEMINI_API_KEY", "").strip()
        if not api_key:
            return [None for _ in clean_texts]

        def _call() -> List[Optional[List[float]]]:
            from google import genai
            from google.genai import types

            client = genai.Client(api_key=api_key)
            resp = client.models.embed_content(
                model=self.embedding_model,
                contents=clean_texts,
                config=types.EmbedContentConfig(
                    output_dimensionality=self.embedding_dim,
                    task_type=task_type,
                ),
            )
            out: List[Optional[List[float]]] = []
            for emb in getattr(resp, "embeddings", []) or []:
                vals = list(getattr(emb, "values", []) or [])
                out.append(l2_normalize(vals) if vals else None)
            while len(out) < len(clean_texts):
                out.append(None)
            return out

        try:
            return await asyncio.wait_for(asyncio.to_thread(_call), timeout=timeout_sec)
        except Exception as exc:
            logger.warning(f"StyleMemoryStore: embed_texts failed ({type(exc).__name__}: {str(exc)[:100]})")
            return [None for _ in clean_texts]

    async def embed_query(self, text: str) -> Optional[List[float]]:
        res = await self.embed_texts([text], task_type="RETRIEVAL_QUERY", timeout_sec=10.0)
        return res[0] if res else None

    async def upsert_episode(
        self,
        client_turn_context: str,
        tamer_reply: str,
        intent_tag: str = "GENERAL_NEGOTIATION",
        language: str = "ar_eg",
        channel_quality_hint: Optional[str] = None,
        outcome: str = "WON_TRIAL",
        why_it_worked: Optional[str] = None,
        outcome_weight: float = 1.0,
        is_multi_bubble: bool = False,
        source: str = "mined_chat",
        embedding: Optional[Sequence[float]] = None,
    ) -> bool:
        ctx = str(client_turn_context or "").strip()[:500]
        rep = str(tamer_reply or "").strip()[:600]
        if not ctx or not rep:
            return False

        vec: Optional[List[float]] = None
        if embedding is not None:
            vec = l2_normalize(embedding)
        else:
            vec = await self.embed_query(ctx)
        if not vec:
            logger.debug("StyleMemoryStore: skipping upsert (no embedding available).")
            return False

        conn = self._get_conn()
        if conn is None:
            return False

        ep_hash = compute_episode_hash(ctx, rep)
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO copilot_style_memory (
                    episode_hash, source, intent_tag, language, channel_quality_hint,
                    client_turn_context, tamer_reply, outcome, why_it_worked,
                    outcome_weight, is_multi_bubble, embedding, updated_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
                ON CONFLICT (episode_hash) DO UPDATE SET
                    source = CASE
                        WHEN EXCLUDED.outcome_weight >= copilot_style_memory.outcome_weight THEN EXCLUDED.source
                        ELSE copilot_style_memory.source
                    END,
                    intent_tag = EXCLUDED.intent_tag,
                    language = EXCLUDED.language,
                    tamer_reply = EXCLUDED.tamer_reply,
                    outcome = CASE
                        WHEN EXCLUDED.outcome_weight >= copilot_style_memory.outcome_weight THEN EXCLUDED.outcome
                        ELSE copilot_style_memory.outcome
                    END,
                    outcome_weight = GREATEST(copilot_style_memory.outcome_weight, EXCLUDED.outcome_weight),
                    is_multi_bubble = EXCLUDED.is_multi_bubble,
                    embedding = EXCLUDED.embedding,
                    updated_at = NOW();
                """,
                (
                    ep_hash,
                    source,
                    str(intent_tag or "GENERAL_NEGOTIATION").upper()[:64],
                    str(language or "ar_eg")[:16],
                    (str(channel_quality_hint)[:64] if channel_quality_hint else None),
                    ctx,
                    rep,
                    str(outcome or "WON_TRIAL").upper()[:32],
                    (str(why_it_worked)[:240] if why_it_worked else None),
                    float(outcome_weight),
                    bool(is_multi_bubble),
                    vec,
                ),
            )
            conn.commit()
        self.invalidate_cache()
        return True

    def _load_cache(self, force: bool = False) -> List[Dict[str, Any]]:
        now = time.monotonic()
        if not force and self._cache_rows and (now - self._cache_loaded_at) < _CACHE_TTL_SEC:
            return self._cache_rows
        conn = self._get_conn()
        if conn is None:
            return []
        try:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    """
                    SELECT id, source, intent_tag, language, channel_quality_hint,
                           client_turn_context, tamer_reply, outcome, why_it_worked,
                           outcome_weight, is_multi_bubble, embedding
                    FROM copilot_style_memory
                    ORDER BY outcome_weight DESC, updated_at DESC
                    LIMIT 2000;
                    """
                )
                rows = [dict(r) for r in cur.fetchall()]
            self._cache_rows = rows
            self._cache_loaded_at = now
            return rows
        except Exception as exc:
            logger.debug(f"StyleMemoryStore: cache load failed ({exc})")
            return []

    def rank_candidates(
        self,
        query_vec: Sequence[float],
        language: str = "ar_eg",
        intent_tag: Optional[str] = None,
        top_k: int = 4,
    ) -> List[Dict[str, Any]]:
        rows = self._load_cache()
        if not rows or not query_vec:
            return []

        norm_q = l2_normalize(query_vec)
        target_lang = (language or "ar_eg").lower().strip()
        target_intent = (intent_tag or "").upper().strip()

        def _score(r: Dict[str, Any]) -> float:
            emb = _col(r, "embedding") or []
            sim = cosine_similarity(norm_q, emb)
            weight = float(_col(r, "outcome_weight", 1.0) or 1.0)
            intent_boost = 0.08 if target_intent and str(_col(r, "intent_tag", "")).upper() == target_intent else 0.0
            return sim * (1.0 + 0.18 * min(weight, 5.0)) + intent_boost

        same_lang = []
        other_lang = []
        for r in rows:
            emb = _col(r, "embedding")
            if not emb:
                continue
            r_lang = str(_col(r, "language", "ar_eg") or "ar_eg").lower().strip()
            sc = _score(r)
            sim = cosine_similarity(norm_q, emb)
            entry = {
                "client_turn_context": str(_col(r, "client_turn_context", "")),
                "tamer_reply": str(_col(r, "tamer_reply", "")),
                "intent_tag": str(_col(r, "intent_tag", "")),
                "language": r_lang,
                "outcome": str(_col(r, "outcome", "")),
                "outcome_weight": float(_col(r, "outcome_weight", 1.0) or 1.0),
                "is_multi_bubble": bool(_col(r, "is_multi_bubble", False)),
                "source": str(_col(r, "source", "mined_chat")),
                "similarity": round(sim, 4),
                "score": round(sc, 4),
            }
            if r_lang == target_lang:
                same_lang.append(entry)
            else:
                other_lang.append(entry)

        same_lang.sort(key=lambda x: x["score"], reverse=True)
        other_lang.sort(key=lambda x: x["score"], reverse=True)
        picked = same_lang[:top_k]
        if len(picked) < top_k:
            # Prefer ar_eg fallback before other languages
            if target_lang != "ar_eg":
                ar_fallback = [x for x in other_lang if x["language"] == "ar_eg"]
                rest = [x for x in other_lang if x["language"] != "ar_eg"]
                other_lang = ar_fallback + rest
            picked.extend(other_lang[: (top_k - len(picked))])
        return picked

    async def retrieve_similar(
        self,
        query_text: str,
        language: str = "ar_eg",
        intent_tag: Optional[str] = None,
        top_k: int = 4,
    ) -> List[Dict[str, Any]]:
        rows = self._load_cache()
        if not rows or not (query_text or "").strip():
            return []
        q_vec = await self.embed_query(query_text)
        if not q_vec:
            return []
        return self.rank_candidates(q_vec, language=language, intent_tag=intent_tag, top_k=top_k)

    def count(self) -> int:
        conn = self._get_conn()
        if conn is None:
            return 0
        try:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SELECT COUNT(*) AS n FROM copilot_style_memory;")
                return int(_col(cur.fetchone(), "n", 0) or 0)
        except Exception:
            return 0
