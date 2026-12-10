"""Three-stage hybrid retrieval: permission-filtered BM25 + pgvector -> RRF -> Rerank."""

import logging

from sqlalchemy import func, text
from sqlalchemy.exc import SQLAlchemyError

from app.core.telemetry import log_event
from app.models import DocumentChunk
from app.services.providers.rerank import DashScopeRerankProvider, NoopRerankProvider
from app.services.retrieval.tokenizer import tokenize_for_bm25


def _rerank_ready(app) -> bool:
    provider = getattr(app.state, "rerank_provider", None)
    if provider is None or isinstance(provider, NoopRerankProvider):
        return False
    if isinstance(provider, DashScopeRerankProvider):
        return bool(app.state.settings.dashscope_api_key.get_secret_value())
    return True


async def _bm25_recall(db, base, query: str, limit: int = 20):
    bm25_q = tokenize_for_bm25(query)
    if not bm25_q:
        return []
    # Deduplicate query terms for cleaner BM25 scoring while preserving order.
    dedup_q = " ".join(dict.fromkeys(bm25_q.split()))
    stmt = (
        base.where(
            text(
                "(document_chunks.bm25_title_heading ||| (:bm25_q)::pdb.boost(2.0)"
                " OR document_chunks.bm25_body ||| :bm25_q)"
            ).bindparams(bm25_q=dedup_q)
        )
        .order_by(text("pdb.score(document_chunks.id) DESC"), DocumentChunk.id)
        .limit(limit)
    )
    return (await db.execute(stmt)).all()


async def _tsvector_recall(db, base, query: str, tokens_fn, limit: int = 20):
    keyword_query = " | ".join(dict.fromkeys(tokens_fn(query).split()))
    if not keyword_query:
        return []
    tsquery = func.to_tsquery("simple", keyword_query)
    return (
        await db.execute(
            base.where(DocumentChunk.search_vector.op("@@")(tsquery))
            .order_by(func.ts_rank_cd(DocumentChunk.search_vector, tsquery).desc(), DocumentChunk.id)
            .limit(limit)
        )
    ).all()


async def hybrid_search(
    app,
    db,
    base,
    query: str,
    vector: list[float],
    hit_out_fn,
    tokens_fn,
    *,
    actor_id=None,
    run_id=None,
    mode: str = "bm25_rerank",
    top_k: int = 6,
) -> list[dict]:
    if mode == "tsvector":
        keyword_rows = await _tsvector_recall(db, base, query, tokens_fn, limit=20)
    else:
        try:
            async with db.begin_nested():
                keyword_rows = await _bm25_recall(db, base, query, limit=20)
        except SQLAlchemyError as exc:
            log_event(
                "retrieval.bm25_fallback",
                level=logging.WARNING,
                error_type=type(exc).__name__,
            )
            keyword_rows = await _tsvector_recall(db, base, query, tokens_fn, limit=20)

    distance = DocumentChunk.embedding.cosine_distance(vector)
    vector_rows = (await db.execute(base.order_by(distance, DocumentChunk.id).limit(20))).all()

    merged: dict[str, dict] = {}
    for branch, rows in [("keyword", keyword_rows), ("vector", vector_rows)]:
        for rank, row in enumerate(rows, 1):
            chunk, version, doc = row
            item = merged.setdefault(
                str(chunk.id),
                {**hit_out_fn(chunk, version, doc), "score": 0.0, "branches": []},
            )
            item["score"] += 1.0 / (60 + rank)
            item["branches"].append(branch)

    candidates = sorted(merged.values(), key=lambda item: (-item["score"], item["chunk_id"]))[:15]
    if not candidates:
        return []

    if mode == "bm25_rerank" and _rerank_ready(app):
        try:
            ranked = await app.state.rerank_provider.rerank(
                query,
                [item["content"] for item in candidates],
                top_n=top_k,
                actor_id=actor_id,
                run_id=run_id,
            )
            if ranked:
                reranked_items = []
                for idx, score in ranked:
                    entry = dict(candidates[idx])
                    entry["rerank_score"] = score
                    reranked_items.append(entry)
                return reranked_items[:top_k]
        except Exception as exc:
            log_event(
                "retrieval.rerank_fallback",
                level=logging.WARNING,
                error_type=type(exc).__name__,
            )

    return candidates[:top_k]
