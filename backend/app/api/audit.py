import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.router import ok
from app.core.db import get_db
from app.core.evaluation import latency_stats
from app.core.security import now
from app.models import AgentRun, RunEvent, UsageRecord
from app.services import audit, auth

router = APIRouter(prefix="/api/v1/admin")


@router.get("/audit-events")
async def events(
    request: Request,
    entity_type: Literal["rule", "document", "account", "profile", "knowledge_base"] | None = None,
    entity_id: uuid.UUID | None = None,
    action: str | None = Query(default=None, max_length=64),
    before_id: int | None = Query(default=None, ge=1),
    limit: int = Query(default=50, ge=1, le=100),
    context=Depends(auth.admin_context),
    db: AsyncSession = Depends(get_db),
):
    return ok(
        request,
        await audit.page(
            db,
            entity_type=entity_type,
            entity_id=entity_id,
            action=action,
            before_id=before_id,
            limit=limit,
        ),
    )


@router.get("/metrics/summary")
async def metrics_summary(
    request: Request,
    days: int = Query(default=7, ge=1, le=90),
    context=Depends(auth.admin_context),
    db: AsyncSession = Depends(get_db),
):
    since = now() - timedelta(days=days)
    runs = (
        await db.scalars(select(AgentRun).where(AgentRun.created_at >= since))
    ).all()
    status_counts: dict[str, int] = {}
    by_intent: dict[str, int] = {}
    for r in runs:
        status_counts[r.status] = status_counts.get(r.status, 0) + 1
        if r.route_intent:
            by_intent[r.route_intent] = by_intent.get(r.route_intent, 0) + 1

    run_events = (
        await db.scalars(select(RunEvent).where(RunEvent.created_at >= since))
    ).all()
    by_source: dict[str, int] = {}
    finish_durations: list[float] = []
    review_total = 0
    review_passed = 0
    for ev in run_events:
        meta = ev.meta if isinstance(ev.meta, dict) else {}
        stage = meta.get("stage") or ev.event_type
        if stage == "routing" and meta.get("source"):
            src = str(meta["source"])
            by_source[src] = by_source.get(src, 0) + 1
            if meta.get("intent") and not by_intent.get(str(meta["intent"])):
                by_intent[str(meta["intent"])] = by_intent.get(str(meta["intent"]), 0) + 1
        elif stage == "evidence_review" and meta.get("status") == "ok":
            review_total += 1
            if meta.get("relevant") and meta.get("supported"):
                review_passed += 1
        elif ev.event_type == "finished" and isinstance(ev.duration_ms, (int, float)):
            finish_durations.append(float(ev.duration_ms))

    routed_total = sum(by_source.values())
    fallback_count = by_source.get("fallback", 0)

    usage_row = (
        await db.execute(
            select(
                func.coalesce(func.sum(UsageRecord.input_tokens), 0),
                func.coalesce(func.sum(UsageRecord.output_tokens), 0),
                func.coalesce(func.sum(UsageRecord.estimated_cost), Decimal("0")),
            ).where(UsageRecord.created_at >= since)
        )
    ).one()

    return ok(
        request,
        {
            "window_days": days,
            "total_runs": len(runs),
            "status_counts": status_counts,
            "routing": {
                "total": routed_total,
                "by_intent": by_intent,
                "by_source": by_source,
                "fallback_count": fallback_count,
                "fallback_rate_pct": round((fallback_count / routed_total) * 100, 2)
                if routed_total
                else 0.0,
            },
            "evidence_review": {
                "total": review_total,
                "passed": review_passed,
                "pass_rate_pct": round((review_passed / review_total) * 100, 2)
                if review_total
                else 0.0,
            },
            "latency_ms": latency_stats(finish_durations),
            "usage": {
                "input_tokens": int(usage_row[0]),
                "output_tokens": int(usage_row[1]),
                "estimated_cost_cny": str(usage_row[2]),
            },
        },
    )
