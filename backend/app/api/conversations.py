import asyncio
import json
import time
import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.router import ok
from app.chat_protocol import ConversationCreate, ConversationPatch, MessageSubmit, TripPatch
from app.core.db import get_db
from app.core.security import now
from app.models import AgentRun, AuthTokenFamily, Conversation, Message, RunEvent, User
from app.services import auth
from app.services import conversations as service
from app.services.chat_errors import public_error

router = APIRouter(prefix="/api/v1")


@router.get("/chat/config")
async def config(request: Request, context=Depends(auth.ready_context)):
    return ok(
        request,
        {
            "ready": request.app.state.chat_provider.ready,
            "model": request.app.state.settings.chat_model,
            "limits": {
                "search": request.app.state.settings.max_search_attempts,
                "model": request.app.state.settings.max_model_attempts,
                "seconds": request.app.state.settings.max_run_seconds,
            },
        },
    )


@router.get("/conversations")
async def conversations(
    request: Request,
    context=Depends(auth.ready_context),
    db: AsyncSession = Depends(get_db),
    offset: int = Query(default=0, ge=0, le=10000),
):
    values = (
        await db.scalars(
            select(Conversation)
            .where(Conversation.owner_id == context.user.id, Conversation.deleted_at.is_(None))
            .order_by(Conversation.updated_at.desc(), Conversation.id)
            .offset(offset)
            .limit(30)
        )
    ).all()
    return ok(
        request,
        {
            "items": [await service.conversation_out(db, conv, context.user) for conv in values],
            "next_offset": offset + 30 if len(values) == 30 else None,
        },
    )


@router.post("/conversations", status_code=201)
async def create(
    body: ConversationCreate,
    request: Request,
    context=Depends(auth.ready_context),
    db: AsyncSession = Depends(get_db),
):
    return ok(request, await service.create(db, context.user, body.title, body.knowledge_base_ids))


@router.get("/conversations/{conversation_id}")
async def read(
    conversation_id: uuid.UUID,
    request: Request,
    context=Depends(auth.ready_context),
    db: AsyncSession = Depends(get_db),
):
    return ok(
        request,
        await service.conversation_out(
            db, await service.owned(db, context.user.id, conversation_id), context.user
        ),
    )


@router.patch("/conversations/{conversation_id}")
async def patch(
    conversation_id: uuid.UUID,
    body: ConversationPatch,
    request: Request,
    context=Depends(auth.ready_context),
    db: AsyncSession = Depends(get_db),
):
    return ok(request, await service.update(db, context.user, conversation_id, body))


@router.patch("/conversations/{conversation_id}/trip-context")
async def trip(
    conversation_id: uuid.UUID,
    body: TripPatch,
    request: Request,
    context=Depends(auth.ready_context),
    db: AsyncSession = Depends(get_db),
):
    return ok(request, await service.update(db, context.user, conversation_id, body))


@router.delete("/conversations/{conversation_id}", status_code=204)
async def delete(
    conversation_id: uuid.UUID,
    context=Depends(auth.ready_context),
    db: AsyncSession = Depends(get_db),
):
    await service.remove(db, context.user, conversation_id)


@router.get("/conversations/{conversation_id}/messages")
async def messages(
    conversation_id: uuid.UUID,
    request: Request,
    before: datetime | None = None,
    context=Depends(auth.ready_context),
    db: AsyncSession = Depends(get_db),
):
    return ok(
        request,
        await service.messages(
            db, request.app.state.settings, context.user, conversation_id, before
        ),
    )


@router.post("/conversations/{conversation_id}/messages", status_code=202)
async def submit(
    conversation_id: uuid.UUID,
    body: MessageSubmit,
    request: Request,
    context=Depends(auth.ready_context),
    db: AsyncSession = Depends(get_db),
):
    settings = request.app.state.settings
    if settings.rate_limit_enabled:
        request.app.state.rate_limiter.check(
            f"chat:{context.user.id}",
            settings.chat_rate_limit_per_minute,
        )
    return ok(request, await service.submit(request.app, db, context, conversation_id, body))


@router.get("/runs/{run_id}")
async def run(
    run_id: uuid.UUID,
    request: Request,
    context=Depends(auth.ready_context),
    db: AsyncSession = Depends(get_db),
):
    return ok(request, service.run_out(await service.own_run(db, context.user.id, run_id)))


@router.get("/runs/{run_id}/events")
async def events(
    run_id: uuid.UUID,
    request: Request,
    after_seq: int = Query(default=0, ge=0),
    context=Depends(auth.ready_context),
    db: AsyncSession = Depends(get_db),
):
    await service.own_run(db, context.user.id, run_id)
    rows = (
        await db.scalars(
            select(RunEvent)
            .where(RunEvent.run_id == run_id, RunEvent.seq > after_seq)
            .order_by(RunEvent.seq)
            .limit(100)
        )
    ).all()
    return ok(
        request,
        {
            "items": [
                {
                    "seq": row.seq,
                    "type": row.event_type,
                    "label": row.label,
                    "duration_ms": row.duration_ms,
                    "meta": row.meta,
                    "created_at": row.created_at.isoformat() if row.created_at else None,
                }
                for row in rows
            ],
            "next_seq": rows[-1].seq if rows else after_seq,
        },
    )


@router.get("/runs/{run_id}/events/stream")
async def stream_events(
    run_id: uuid.UUID,
    request: Request,
    after_seq: int = Query(default=0, ge=0),
    context=Depends(auth.ready_context),
    db: AsyncSession = Depends(get_db),
):
    await service.own_run(db, context.user.id, run_id)
    last_event_id = request.headers.get("last-event-id")
    start_seq = after_seq
    if last_event_id and last_event_id.isdigit():
        start_seq = max(start_seq, int(last_event_id))

    sessions = request.app.state.sessions
    settings = request.app.state.settings
    user_id = context.user.id
    family_id = context.family.id
    auth_version = context.version

    def _format_sse(event_name: str, payload: dict, event_id: int | None = None) -> str:
        lines = []
        if event_id is not None:
            lines.append(f"id: {event_id}")
        lines.append(f"event: {event_name}")
        lines.append(f"data: {json.dumps(payload, ensure_ascii=False)}")
        return "\n".join(lines) + "\n\n"

    async def _auth_still_valid(session: AsyncSession, conv_id: uuid.UUID | None) -> tuple[bool, User | None]:
        user_row = await session.get(User, user_id)
        family_row = await session.get(AuthTokenFamily, family_id)
        if (
            user_row is None
            or family_row is None
            or not user_row.is_active
            or user_row.auth_version != auth_version
            or family_row.revoked_at is not None
            or family_row.expires_at <= now()
        ):
            return False, None
        if conv_id is not None:
            conv_row = await session.get(Conversation, conv_id)
            if conv_row is None or conv_row.deleted_at is not None or conv_row.owner_id != user_id:
                return False, None
        return True, user_row

    async def event_generator():
        seq = start_seq
        last_emit = time.monotonic()
        tick = 0
        while True:
            if await request.is_disconnected():
                break
            emitted = False
            async with sessions() as session:
                current_run = await session.get(AgentRun, run_id)
                if current_run is None:
                    yield _format_sse("error", {"error": public_error("RUN_STOPPED")})
                    break
                if tick % 4 == 0 or current_run.status not in service.ACTIVE:
                    valid, user_row = await _auth_still_valid(session, current_run.conversation_id)
                    if not valid:
                        yield _format_sse(
                            "error",
                            {"error": {"code": "AUTH_REQUIRED", "message": "登录状态或会话已失效，请重新登录"}},
                            event_id=seq,
                        )
                        break
                else:
                    user_row = None

                rows = (
                    await session.scalars(
                        select(RunEvent)
                        .where(RunEvent.run_id == run_id, RunEvent.seq > seq)
                        .order_by(RunEvent.seq)
                        .limit(100)
                    )
                ).all()
                for row in rows:
                    seq = row.seq
                    emitted = True
                    yield _format_sse(
                        "stage",
                        {
                            "seq": row.seq,
                            "type": row.event_type,
                            "label": row.label,
                            "duration_ms": row.duration_ms,
                            "meta": row.meta,
                            "created_at": row.created_at.isoformat() if row.created_at else None,
                        },
                        event_id=row.seq,
                    )
                if current_run.status not in service.ACTIVE:
                    msg_data = None
                    if current_run.response_message_id:
                        msg_row = await session.get(Message, current_run.response_message_id)
                        if user_row is None:
                            user_row = await session.get(User, user_id)
                        if msg_row is not None and user_row is not None:
                            msg_data = await service.message_out(
                                session, settings, user_row, msg_row
                            )
                    payload = {"run": service.run_out(current_run), "message": msg_data}
                    if current_run.status == "cancelled":
                        yield _format_sse("cancelled", payload, event_id=seq)
                    elif current_run.status in {"failed", "timeout"}:
                        payload["error"] = (
                            public_error(current_run.stop_reason)
                            if current_run.stop_reason
                            else None
                        )
                        yield _format_sse("error", payload, event_id=seq)
                    else:
                        yield _format_sse("completed", payload, event_id=seq)
                    break
            if emitted:
                last_emit = time.monotonic()
            elif time.monotonic() - last_emit >= 15.0:
                yield ": keepalive\n\n"
                last_emit = time.monotonic()
            tick += 1
            await asyncio.sleep(0.25)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/runs/{run_id}/trace")
async def trace(
    run_id: uuid.UUID,
    request: Request,
    context=Depends(auth.ready_context),
    db: AsyncSession = Depends(get_db),
):
    run = await service.own_run(db, context.user.id, run_id)
    return ok(request, await service.run_trace(db, run))


@router.post("/runs/{run_id}/cancel", status_code=202)
async def cancel(
    run_id: uuid.UUID,
    request: Request,
    context=Depends(auth.ready_context),
    db: AsyncSession = Depends(get_db),
):
    run = await service.own_run(db, context.user.id, run_id)
    if run.status in service.ACTIVE:
        run.cancel_requested = True
        if run.status == "queued":
            run.status, run.stop_reason = "cancelled", "CANCELLED"
        await db.execute(
            text("SELECT pg_notify('agent_run_wakeup', :payload)"), {"payload": str(run.id)}
        )
        await db.commit()
    return ok(request, service.run_out(run))


@router.get("/citations/{source_id}")
async def citation(
    source_id: uuid.UUID,
    request: Request,
    context=Depends(auth.ready_context),
    db: AsyncSession = Depends(get_db),
):
    return ok(
        request, await service.citation(db, request.app.state.settings, context.user, source_id)
    )
