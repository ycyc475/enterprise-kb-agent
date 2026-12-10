"""Layered memory manager: purified short-term history, permission-bound summary, slots, preferences."""

import json

from langchain_core.messages import AIMessage, HumanMessage
from sqlalchemy import select

from app.models import Message
from app.services import conversations
from app.services.memory.preferences import get_preferences
from app.services.memory.summarizer import load_valid_summary_with_deps

NOISE_STATUSES = frozenset({"failed", "cancelled", "timeout"})
MAX_SHORT_TERM_TURNS = 6
MAX_SHORT_TERM_BYTES = 3500


async def load_short_term_history(db, settings, user, run, question):
    """Load purified, permission-checked short-term conversation history."""
    rows = list(
        (
            await db.scalars(
                select(Message)
                .where(
                    Message.conversation_id == run.conversation_id,
                    Message.created_at < question.created_at,
                )
                .order_by(Message.created_at.desc(), Message.id.desc())
                .limit(20)
            )
        ).all()
    )
    history: list[HumanMessage | AIMessage] = []
    pending = None
    for message in reversed(rows):
        if message.role == "user":
            pending = message
        elif pending is not None:
            sr = message.structured_result or {}
            basis = (sr.get("decision") or {}).get("basis")
            if message.status in NOISE_STATUSES or basis == "system_info":
                pending = None
                continue
            visible, _, _ = await conversations.visibility(
                db, settings, user, run.conversation_id, message
            )
            if visible and sr.get("profile_revision", run.profile_revision) == run.profile_revision:
                history.extend(
                    [
                        HumanMessage(content=pending.content),
                        AIMessage(content=message.content),
                    ]
                )
            pending = None

    if len(history) > MAX_SHORT_TERM_TURNS * 2:
        history = history[-(MAX_SHORT_TERM_TURNS * 2) :]
    while (
        history
        and len(json.dumps([m.content for m in history], ensure_ascii=False).encode())
        > MAX_SHORT_TERM_BYTES
    ):
        history = history[2:]
    return [*history, HumanMessage(content=question.content)]


async def load_memory_context(db, settings, user, kb_ids, conv, run) -> dict:
    """Assemble permission-checked rolling summary, unified working slots, and user preferences."""
    summary, dep_versions = await load_valid_summary_with_deps(
        db, settings, user, kb_ids, conv.id, run.profile_revision
    )
    prefs = await get_preferences(db, user.id)
    return {
        "summary": summary,
        "summary_dependent_versions": dep_versions,
        "working_slots": {
            "trip_context": conv.trip_context or {},
            "expense_context": conv.expense_context or {},
            "context_revision": run.context_revision,
            "budget_confirmed": run.config_snapshot.get("budget_confirmed", False),
        },
        "preferences": prefs,
    }
