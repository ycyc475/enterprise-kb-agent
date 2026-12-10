"""Concurrent agent run worker using SKIP LOCKED, bounded Semaphore, LISTEN/NOTIFY, and stale-run reaping."""

import asyncio
import logging
import uuid
from contextlib import suppress
from datetime import timedelta

import psycopg
from sqlalchemy import func, or_, select

from app.core.security import now
from app.core.telemetry import log_event
from app.models import AgentRun, Message, RunEvent
from app.services.chat_errors import public_error

WAKEUP_CHANNEL = "agent_run_wakeup"
ZOMBIE_THRESHOLD_SECONDS = 60
REAP_INTERVAL_SECONDS = 30.0


async def claim_next_run(sessions, worker_id: str) -> uuid.UUID | None:
    """Atomically claim one queued run via FOR UPDATE SKIP LOCKED."""
    async with sessions() as db:
        run_id = await db.scalar(
            select(AgentRun.id)
            .where(AgentRun.status == "queued")
            .order_by(AgentRun.created_at)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if run_id is None:
            return None
        run = await db.get(AgentRun, run_id)
        run.status = "running"
        run.worker_id = worker_id
        run.heartbeat_at = now()
        await db.commit()
        return run_id


async def reap_stale_runs(sessions, *, stale_seconds: int = ZOMBIE_THRESHOLD_SECONDS) -> int:
    """Mark abandoned running tasks whose heartbeat has expired as failed/INTERRUPTED."""
    cutoff = now() - timedelta(seconds=stale_seconds)
    async with sessions() as db:
        stale = (
            await db.scalars(
                select(AgentRun)
                .where(
                    AgentRun.status == "running",
                    or_(
                        AgentRun.heartbeat_at < cutoff,
                        AgentRun.heartbeat_at.is_(None) & (AgentRun.updated_at < cutoff),
                    ),
                )
                .with_for_update(skip_locked=True)
            )
        ).all()
        for run in stale:
            run.status = "failed"
            run.stop_reason = "INTERRUPTED"
            if run.response_message_id is None:
                msg = Message(
                    conversation_id=run.conversation_id,
                    role="assistant",
                    content="本轮处理意外中断，请重新提问。",
                    status="failed",
                    structured_result={
                        "missing_fields": [],
                        "profile_revision": run.profile_revision,
                        "error": public_error("INTERRUPTED"),
                    },
                )
                db.add(msg)
                await db.flush()
                run.response_message_id = msg.id
            seq = (
                await db.scalar(
                    select(func.coalesce(func.max(RunEvent.seq), 0)).where(
                        RunEvent.run_id == run.id
                    )
                )
            ) + 1
            db.add(
                RunEvent(
                    run_id=run.id,
                    seq=seq,
                    event_type="finished",
                    label="本轮已中断",
                    meta={"stage": "finish", "status": "failed", "stop_reason": "INTERRUPTED"},
                )
            )
        if stale:
            await db.commit()
            log_event("worker.reaped_stale_runs", level=logging.WARNING, count=len(stale))
        return len(stale)


async def _listen_wakeups(settings, wakeup: asyncio.Event) -> None:
    """Listen on PostgreSQL NOTIFY channel to wake the worker immediately on new runs."""
    while True:
        try:
            async with await psycopg.AsyncConnection.connect(
                host=settings.postgres_host,
                port=settings.postgres_port,
                dbname=settings.postgres_db,
                user=settings.postgres_app_user,
                password=settings.postgres_app_password.get_secret_value(),
                autocommit=True,
            ) as conn:
                await conn.execute(f"LISTEN {WAKEUP_CHANNEL}")
                async for _ in conn.notifies():
                    wakeup.set()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log_event(
                "worker.listen_reconnect",
                level=logging.WARNING,
                error_type=type(exc).__name__,
            )
            await asyncio.sleep(2.0)


async def chat_worker(app):
    """Concurrent worker loop supporting horizontal scaling via SKIP LOCKED and bounded concurrency."""
    from app.services.agent.orchestrator import execute_run

    settings = app.state.settings
    worker_id = f"worker-{uuid.uuid4().hex[:8]}"
    max_concurrent = max(1, int(getattr(settings, "max_concurrent_runs", 4)))
    semaphore = asyncio.Semaphore(max_concurrent)
    in_flight: set[asyncio.Task] = set()
    wakeup = asyncio.Event()
    listener_task = asyncio.create_task(_listen_wakeups(settings, wakeup))
    last_reap = 0.0

    async def _run_claimed(run_id: uuid.UUID) -> None:
        try:
            await execute_run(app, run_id, already_claimed=True)
        finally:
            semaphore.release()

    try:
        # Clean up any previously abandoned runs on startup.
        await reap_stale_runs(app.state.sessions)
        while True:
            loop_now = asyncio.get_running_loop().time()
            if loop_now - last_reap >= REAP_INTERVAL_SECONDS:
                with suppress(Exception):
                    await reap_stale_runs(app.state.sessions)
                last_reap = loop_now

            await semaphore.acquire()
            try:
                run_id = await claim_next_run(app.state.sessions, worker_id)
                if run_id is not None:
                    task = asyncio.create_task(_run_claimed(run_id))
                    in_flight.add(task)
                    task.add_done_callback(in_flight.discard)
                    continue
                semaphore.release()
            except asyncio.CancelledError:
                semaphore.release()
                raise
            except Exception as exc:
                semaphore.release()
                log_event(
                    "worker.claim_failed",
                    level=logging.ERROR,
                    error_type=type(exc).__name__,
                )
                await asyncio.sleep(1.0)
                continue

            wakeup.clear()
            with suppress(TimeoutError):
                await asyncio.wait_for(wakeup.wait(), timeout=0.3)
    finally:
        listener_task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await listener_task
        for task in list(in_flight):
            task.cancel()
        if in_flight:
            await asyncio.gather(*in_flight, return_exceptions=True)
