"""Per-run execution state, authorization guards, retrieval cache, and history loader."""

import logging
import re
import time
import uuid
from contextlib import suppress

from sqlalchemy import func, select

from app.core.errors import ApiError
from app.core.security import now
from app.core.telemetry import log_event, ms_since
from app.models import (
    AgentRun,
    AuthTokenFamily,
    Conversation,
    DocumentChunk,
    DocumentVersion,
    EmployeeProfile,
    Message,
    RunEvent,
    User,
)
from app.services import conversations, documents
from app.services.auth import AuthContext, profile_out
from app.services.memory import load_memory_context, load_short_term_history


class StopRun(Exception):
    def __init__(self, reason, status="failed"):
        self.reason, self.status = reason, status


class Execution:
    def __init__(self, app, run_id):
        self.app, self.run_id = app, run_id
        self.seen = {}
        self.actor_id = None
        self.conversation_id = None
        self.deadline_at = None
        self.profile = {}
        self.trip = {}
        self.expense = {}
        self.memory_loaded = False
        self.memory_summary = None
        self.summary_dependent_versions: set[uuid.UUID] = set()
        self.user_preferences = {}
        self.kb_ids = []
        self.proposal = None
        self.estimate = None
        self.expense_proposal = None
        self.context_revision = None
        self.budget_confirmed = False
        self.question_text = ""
        self.knowledge_question = ""
        self.system_reply = ""
        self.system_metadata = {}
        self.route_decision = None
        self.evidence_review = None
        self.source_refs = {}
        self.exposed_sources = set()
        self.evidence_order = []
        self.citation_error = None
        self.search_cache = {}
        self.stalled_searches = 0
        self.search_closed = False
        self.limits = {}
        self.model_attempts = 0
        self.guide_requested = False
        self.guide_sources = {}
        self.guide_loaded = False
        self.started_at = time.perf_counter()
        self.tool_telemetry = []

    async def guard(self, counter=None, *, runtime=True, label=None, reserve_models=0):
        model, _ = await self.guard_with_event(
            counter, runtime=runtime, label=label, reserve_models=reserve_models
        )
        return model

    async def guard_with_event(
        self, counter=None, *, runtime=True, label=None, reserve_models=0, meta=None
    ):
        async with self.app.state.sessions() as db:
            run = await db.get(AgentRun, self.run_id, with_for_update=True)
            conv = await db.get(Conversation, run.conversation_id)
            user = await db.get(User, run.actor_id)
            family = await db.get(AuthTokenFamily, run.family_id)
            profile = await db.get(EmployeeProfile, run.actor_id)
            if conv.deleted_at or conv.owner_id != run.actor_id:
                raise StopRun("CONVERSATION_DELETED", "cancelled")
            if (
                not user.is_active
                or user.auth_version != run.auth_version
                or family.revoked_at
                or family.expires_at <= now()
            ):
                raise StopRun("AUTH_CHANGED")
            if (
                profile is None
                or profile.revision != run.profile_revision
                or conv.context_revision != run.context_revision
            ):
                raise StopRun("CONTEXT_VERSION_CONFLICT")
            if runtime:
                if run.cancel_requested:
                    raise StopRun("CANCELLED", "cancelled")
                if run.deadline_at <= now():
                    raise StopRun("DEADLINE", "timeout")
                if run.status not in conversations.ACTIVE:
                    raise StopRun("RUN_STOPPED", "cancelled")
            self.kb_ids = await conversations.scopes(db, conv.id)
            try:
                await conversations.validate_scopes(db, user, self.kb_ids)
            except ApiError:
                raise StopRun("SCOPE_CHANGED") from None
            # Parallel searches may add evidence while this database read is awaiting.
            # Check one immutable snapshot; subsequent/final guards check the new entries too.
            seen_ids = {uuid.UUID(i) for i in self.seen}
            if seen_ids:
                found = set(
                    (
                        await db.scalars(
                            documents.visible_chunks(user, self.kb_ids, self.app.state.settings)
                            .with_only_columns(DocumentChunk.id)
                            .where(DocumentChunk.id.in_(seen_ids))
                        )
                    ).all()
                )
                if found != seen_ids:
                    raise StopRun("SOURCE_UNAVAILABLE")
            self.actor_id, self.profile, self.trip = (
                user.id,
                profile_out(profile),
                conv.trip_context,
            )
            self.conversation_id = conv.id
            self.deadline_at = run.deadline_at
            self.expense = conv.expense_context or {}
            if not self.memory_loaded:
                memory_ctx = await load_memory_context(
                    db, self.app.state.settings, user, self.kb_ids, conv, run
                )
                self.memory_summary = memory_ctx["summary"]
                self.summary_dependent_versions = set(
                    memory_ctx.get("summary_dependent_versions") or ()
                )
                self.user_preferences = memory_ctx["preferences"]
                self.memory_loaded = True
            elif self.memory_summary and self.summary_dependent_versions:
                visible_versions = set(
                    (
                        await db.scalars(
                            documents.visible_chunks(user, self.kb_ids, self.app.state.settings)
                            .with_only_columns(DocumentVersion.id)
                            .where(DocumentVersion.id.in_(self.summary_dependent_versions))
                            .distinct()
                        )
                    ).all()
                )
                if visible_versions != self.summary_dependent_versions:
                    self.memory_summary = None
            self.context_revision = run.context_revision
            self.budget_confirmed = run.config_snapshot.get("budget_confirmed", False)
            self.model_attempts = run.model_attempts
            self.limits = {
                "search": run.config_snapshot.get("search", 5),
                "model": run.config_snapshot.get("model_attempts", 10),
                "seconds": run.config_snapshot.get("seconds", 90),
            }
            if counter:
                name, limit, reason = {
                    "model": (
                        "model_attempts",
                        self.limits["model"] - reserve_models,
                        "MODEL_LIMIT",
                    ),
                    "search": ("search_attempts", self.limits["search"], "SEARCH_LIMIT"),
                    "tool": ("tool_attempts", 20, "TOOL_LIMIT"),
                }[counter]
                if getattr(run, name) >= limit:
                    raise StopRun(reason, "partial")
                setattr(run, name, getattr(run, name) + 1)
            event_id = None
            if label:
                seq = (
                    await db.scalar(
                        select(func.coalesce(func.max(RunEvent.seq), 0)).where(
                            RunEvent.run_id == run.id
                        )
                    )
                ) + 1
                event = RunEvent(
                    run_id=run.id,
                    seq=seq,
                    event_type=counter or "progress",
                    label=label,
                    meta=meta,
                )
                db.add(event)
                await db.flush()
                event_id = event.id
            model = run.config_snapshot["model"]
            self.system_metadata = {
                "chat_model": model,
                "embedding_model": run.config_snapshot.get(
                    "embedding_model", self.app.state.settings.embedding_model
                ),
                "embedding_dimensions": run.config_snapshot.get(
                    "embedding_dimensions", self.app.state.settings.embedding_dimensions
                ),
            }
            await db.commit()
            return model, event_id

    async def complete_event(self, event_id, *, duration_ms, meta=None):
        if event_id is None:
            return
        async with self.app.state.sessions() as db:
            event = await db.get(RunEvent, event_id)
            if event is not None:
                event.duration_ms = duration_ms
                if meta is not None:
                    event.meta = meta
                await db.commit()

    async def record_event(self, event_type, label, *, duration_ms=None, meta=None):
        async with self.app.state.sessions() as db:
            await db.get(AgentRun, self.run_id, with_for_update=True)
            seq = (
                await db.scalar(
                    select(func.coalesce(func.max(RunEvent.seq), 0)).where(
                        RunEvent.run_id == self.run_id
                    )
                )
            ) + 1
            event = RunEvent(
                run_id=self.run_id,
                seq=seq,
                event_type=event_type,
                label=label,
                duration_ms=duration_ms,
                meta=meta,
            )
            db.add(event)
            await db.commit()
            return event.id

    async def search(self, query, *, source="tool"):
        started = time.perf_counter()
        if not isinstance(query, str) or not 1 <= len(query.strip()) <= 300:
            return {"error": "检索问题应为1至300个字符"}
        await self.guard()
        if self.model_attempts >= self.limits["model"] - 2:
            self.search_closed = True
        cache_key = re.sub(r"[\s，,。！？!?；;]+", "", query).lower()
        if cache_key in self.search_cache:
            log_event(
                "agent.retrieval",
                status="cached",
                source=source,
                duration_ms=ms_since(started),
                hit_count=len(self.search_cache[cache_key].get("sources", [])),
            )
            return {
                **self.search_cache[cache_key],
                "notice": "相同查询已检索，未新增调用；请使用已有证据或说明不足",
            }
        if self.search_closed:
            log_event(
                "agent.retrieval",
                status="stopped",
                source=source,
                duration_ms=ms_since(started),
            )
            return {"sources": [], "notice": "检索已停止，请基于已有证据结束回答或说明依据不足"}
        # Actual attempts, including a failed/retried lookup, consume search slots.
        for retry in range(2):
            attempt_started = time.perf_counter()
            try:
                _, event_id = await self.guard_with_event(
                    "search", label="检索授权知识库" if not retry else "重试知识检索"
                )
            except StopRun as exc:
                if exc.reason != "SEARCH_LIMIT":
                    raise
                self.search_closed = True
                log_event(
                    "agent.retrieval",
                    status="limit_reached",
                    source=source,
                    duration_ms=ms_since(attempt_started),
                )
                return {
                    "sources": [],
                    "notice": "检索额度已用完，仍可使用已有原文提交最终回答，不再补查",
                }
            try:
                async with self.app.state.sessions() as db:
                    run = await db.get(AgentRun, self.run_id)
                    user, family = (
                        await db.get(User, run.actor_id),
                        await db.get(AuthTokenFamily, run.family_id),
                    )
                    result = await documents.search(
                        self.app,
                        db,
                        AuthContext(user, family, run.auth_version),
                        query.strip(),
                        self.kb_ids,
                        run_id=self.run_id,
                    )
                fresh = {item["chunk_id"] for item in result["items"]} - self.seen.keys()
                self.stalled_searches = 0 if fresh else self.stalled_searches + 1
                if self.stalled_searches >= 2:
                    self.search_closed = True
                keys = [item["chunk_id"] for item in result["items"]]
                self.evidence_order = keys + [key for key in self.evidence_order if key not in keys]
                for item in result["items"]:
                    # A repeated hit is recent evidence too; old insertion order must not
                    # evict the very clause returned by the latest supplementary search.
                    self.seen.pop(item["chunk_id"], None)
                    self.seen[item["chunk_id"]] = item
                duration = ms_since(attempt_started)
                meta = {
                    "stage": "retrieval",
                    "status": "ok",
                    "source": source,
                    "retry": retry,
                    "hit_count": len(result["items"]),
                    "fresh_count": len(fresh),
                }
                await self.complete_event(event_id, duration_ms=duration, meta=meta)
                log_event("agent.retrieval", duration_ms=duration, **meta)
                await self.guard()
                output = {"sources": result["items"]}
                self.search_cache[cache_key] = output
                return output
            except ApiError as exc:
                duration = ms_since(attempt_started)
                meta = {
                    "stage": "retrieval",
                    "status": "error",
                    "source": source,
                    "retry": retry,
                    "error_code": exc.code,
                }
                with suppress(Exception):
                    await self.complete_event(event_id, duration_ms=duration, meta=meta)
                log_event("agent.retrieval", level=logging.WARNING, duration_ms=duration, **meta)
                if exc.status not in {502, 503} or retry:
                    raise
        return {"sources": []}

    async def history(self):
        async with self.app.state.sessions() as db:
            run = await db.get(AgentRun, self.run_id)
            user = await db.get(User, run.actor_id)
            question = await db.get(Message, run.request_message_id)
            return await load_short_term_history(
                db, self.app.state.settings, user, run, question
            )

    async def heartbeat(self):
        async with self.app.state.sessions() as db:
            run = await db.get(AgentRun, self.run_id)
            conv = await db.get(Conversation, run.conversation_id)
            if run.cancel_requested or conv.deleted_at:
                raise StopRun("CANCELLED", "cancelled")
            if run.deadline_at <= now():
                raise StopRun("DEADLINE", "timeout")
            run.heartbeat_at = now()
            await db.commit()
