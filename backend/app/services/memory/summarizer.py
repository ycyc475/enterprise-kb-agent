"""Permission-bound rolling conversation summaries with strict version & profile invalidation."""

import inspect
import json
import logging
import uuid

from langchain_core.messages import HumanMessage, SystemMessage
from sqlalchemy import select

from app.core.telemetry import log_event
from app.models import ConversationSummary, DocumentVersion, Message, MessageSource, User
from app.services import conversations, documents
from app.services.chat_models import reserve, settle
from app.services.providers.llm import ChatProvider

SUMMARY_SYSTEM = """你是企业知识会话摘要器。请将已授权的历史问答压缩为简洁、客观的中文滚动摘要（不超过400字）。
仅保留用户已确认的业务背景、关注主题和已核对的上下文，禁止编造未提及的制度、金额或职级。"""


async def load_valid_summary_with_deps(
    db,
    settings,
    user: User,
    kb_ids: list[uuid.UUID],
    conversation_id: uuid.UUID,
    profile_revision: int,
) -> tuple[str | None, set[uuid.UUID]]:
    """Return ``(summary_text, dependent_version_ids)`` ONLY if profile and versions remain visible."""
    summary = await db.scalar(
        select(ConversationSummary).where(ConversationSummary.conversation_id == conversation_id)
    )
    if summary is None or not summary.summary_text.strip():
        return None, set()
    if summary.profile_revision != profile_revision:
        return None, set()

    dep_ids: set[uuid.UUID] = set()
    for raw in summary.dependent_version_ids or []:
        try:
            dep_ids.add(uuid.UUID(str(raw)))
        except ValueError:
            return None, set()

    if dep_ids:
        if not kb_ids:
            return None, set()
        visible_versions = set(
            (
                await db.scalars(
                    documents.visible_chunks(user, kb_ids, settings)
                    .with_only_columns(DocumentVersion.id)
                    .where(DocumentVersion.id.in_(dep_ids))
                    .distinct()
                )
            ).all()
        )
        if visible_versions != dep_ids:
            return None, set()

    return summary.summary_text, dep_ids


async def load_valid_summary(
    db,
    settings,
    user: User,
    kb_ids: list[uuid.UUID],
    conversation_id: uuid.UUID,
    profile_revision: int,
) -> str | None:
    """Return summary text ONLY if profile_revision matches and ALL dependent_version_ids remain visible."""
    text, _ = await load_valid_summary_with_deps(
        db, settings, user, kb_ids, conversation_id, profile_revision
    )
    return text


def _resolve_summary_provider(app):
    explicit = getattr(app.state, "summary_provider", None)
    if explicit is not None:
        return explicit
    provider = getattr(app.state, "chat_provider", None)
    if isinstance(provider, ChatProvider) and provider.ready:
        return provider
    return None


async def refresh_summary(
    app,
    conversation_id: uuid.UUID,
    actor_id: uuid.UUID,
    profile_revision: int,
    *,
    run_id: uuid.UUID | None = None,
) -> bool:
    """Generate or update a permission-bound rolling summary once valid turns reach threshold."""
    settings = app.state.settings
    if not getattr(settings, "memory_summary_enabled", True):
        return False
    provider = _resolve_summary_provider(app)
    if provider is None:
        return False

    trigger_turns = getattr(settings, "memory_summary_trigger_turns", 6)
    async with app.state.sessions() as db:
        user = await db.get(User, actor_id)
        if user is None or not user.is_active:
            return False
        rows = list(
            (
                await db.scalars(
                    select(Message)
                    .where(Message.conversation_id == conversation_id)
                    .order_by(Message.created_at.asc(), Message.id.asc())
                )
            ).all()
        )
        valid_pairs: list[tuple[Message, Message]] = []
        pending_user = None
        for msg in rows:
            if msg.role == "user":
                pending_user = msg
            elif pending_user is not None:
                sr = msg.structured_result or {}
                basis = (sr.get("decision") or {}).get("basis")
                if (
                    msg.status not in {"failed", "cancelled", "timeout"}
                    and basis != "system_info"
                    and sr.get("profile_revision", profile_revision) == profile_revision
                ):
                    visible, _, _ = await conversations.visibility(
                        db, settings, user, conversation_id, msg
                    )
                    if visible:
                        valid_pairs.append((pending_user, msg))
                pending_user = None

        if len(valid_pairs) < trigger_turns:
            return False

        # Summarize all turns except the most recent 2 turns (kept verbatim in short-term window).
        to_summarize = valid_pairs[:-2] if len(valid_pairs) > 2 else valid_pairs
        covered_until = to_summarize[-1][1].id
        existing = await db.scalar(
            select(ConversationSummary).where(
                ConversationSummary.conversation_id == conversation_id
            )
        )
        if (
            existing is not None
            and existing.covered_until_message_id == covered_until
            and existing.profile_revision == profile_revision
        ):
            return False

        assistant_ids = [assistant.id for _, assistant in to_summarize]
        dep_versions = sorted(
            {
                str(vid)
                for vid in (
                    await db.scalars(
                        select(MessageSource.version_id)
                        .where(MessageSource.message_id.in_(assistant_ids))
                        .distinct()
                    )
                ).all()
            }
        )
        transcript = [
            {"user": u.content[:300], "assistant": a.content[:400]} for u, a in to_summarize
        ]

    summary_model = getattr(settings, "summary_model", "") or settings.chat_model or "qwen3.7-flash"
    provider_name = getattr(settings, "summary_provider", "dashscope") or "dashscope"
    messages = [
        SystemMessage(content=SUMMARY_SYSTEM),
        HumanMessage(content=json.dumps({"turns": transcript}, ensure_ascii=False)),
    ]
    record_id = None
    try:
        record_id = await reserve(
            app.state.sessions,
            settings,
            summary_model,
            {"messages": [m.model_dump() for m in messages]},
            actor_id=actor_id,
            run_id=run_id,
            operation="memory_summary",
            provider=provider_name,
        )
        create_fn = provider.create
        params = inspect.signature(create_fn).parameters
        if "provider" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        ):
            llm = create_fn(summary_model, provider=provider_name, timeout=15, max_tokens=512)
        else:
            llm = create_fn(summary_model)
        response = await llm.ainvoke(messages)
        await settle(app.state.sessions, record_id, response, provider=provider_name)
        text = str(getattr(response, "content", "") or "").strip()[:1200]
        if not text:
            return False
    except Exception as exc:
        if record_id is not None:
            await settle(app.state.sessions, record_id, provider=provider_name)
        log_event(
            "memory.summary_failed",
            level=logging.WARNING,
            error_type=type(exc).__name__,
        )
        return False

    async with app.state.sessions() as db:
        existing = await db.scalar(
            select(ConversationSummary)
            .where(ConversationSummary.conversation_id == conversation_id)
            .with_for_update()
        )
        if existing is None:
            db.add(
                ConversationSummary(
                    conversation_id=conversation_id,
                    summary_text=text,
                    covered_until_message_id=covered_until,
                    profile_revision=profile_revision,
                    dependent_version_ids=dep_versions,
                )
            )
        else:
            existing.summary_text = text
            existing.covered_until_message_id = covered_until
            existing.profile_revision = profile_revision
            existing.dependent_version_ids = dep_versions
        await db.commit()
    return True
