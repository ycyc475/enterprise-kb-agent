"""M7e tests: SKIP LOCKED concurrent run claiming, stale run reaping, and SSE progress streaming."""

import asyncio
import uuid
from datetime import timedelta

from app.core.security import now
from app.models import AgentRun
from app.services.worker import claim_next_run, reap_stale_runs
from tests.test_m3 import API, execute, submit

pytest_plugins = ["tests.test_m3"]


def test_skip_locked_concurrent_claim_and_stale_reaper(setup_chat):
    client, records, _, _, alice, conv1, _ = setup_chat
    conv2 = client.post(
        f"{API}/conversations",
        headers=alice,
        json={"knowledge_base_ids": [records["common"]]},
    ).json()["data"]
    run1, _ = submit(client, alice, conv1, content="北京住宿标准是什么？")
    run2, _ = submit(client, alice, conv2, content="上海住宿标准是什么？")

    async def exercise():
        claimed = await asyncio.gather(
            claim_next_run(client.app.state.sessions, "worker-a"),
            claim_next_run(client.app.state.sessions, "worker-b"),
            claim_next_run(client.app.state.sessions, "worker-c"),
        )
        non_null = [r for r in claimed if r is not None]
        assert len(non_null) == 2
        assert len(set(non_null)) == 2
        assert set(non_null) == {uuid.UUID(run1["id"]), uuid.UUID(run2["id"])}

        # Simulate stale zombie run whose heartbeat expired > 60s ago
        async with client.app.state.sessions() as db:
            row = await db.get(AgentRun, uuid.UUID(run1["id"]))
            row.heartbeat_at = now() - timedelta(seconds=120)
            await db.commit()

        reaped = await reap_stale_runs(client.app.state.sessions, stale_seconds=60)
        assert reaped == 1
        async with client.app.state.sessions() as db:
            row1 = await db.get(AgentRun, uuid.UUID(run1["id"]))
            row2 = await db.get(AgentRun, uuid.UUID(run2["id"]))
            assert row1.status == "failed" and row1.stop_reason == "INTERRUPTED"
            assert row2.status == "running"

    client.portal.call(exercise)


def test_sse_events_stream_emits_stages_and_completed_with_resume(setup_chat):
    client, _, _, _, alice, conv, _ = setup_chat
    run, _ = submit(client, alice, conv, content="你好")
    execute(client, run)

    with client.stream(
        "GET",
        f"{API}/runs/{run['id']}/events/stream",
        headers=alice,
    ) as response:
        assert response.status_code == 200
        assert "text/event-stream" in response.headers["content-type"]
        body = "".join(response.iter_text())
    assert "event: stage" in body
    assert "event: completed" in body

    # Resume with Last-Event-ID skips already seen stages and emits terminal completed event.
    with client.stream(
        "GET",
        f"{API}/runs/{run['id']}/events/stream",
        headers={**alice, "Last-Event-ID": "999"},
    ) as resumed:
        assert resumed.status_code == 200
        resumed_body = "".join(resumed.iter_text())
    assert "event: stage" not in resumed_body
    assert "event: completed" in resumed_body


def test_chat_worker_releases_semaphore_and_recovers_after_claim_error(setup_chat, monkeypatch):
    import importlib

    worker_mod = importlib.import_module("app.services.worker.chat_worker")

    client, _, _, _, _, _, _ = setup_chat
    attempts = {"count": 0}
    executed = []
    done = asyncio.Event()
    fake_run_id = uuid.uuid4()

    async def flaky_claim(sessions, worker_id):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise RuntimeError("transient db blip")
        if attempts["count"] == 2:
            return fake_run_id
        return None

    async def fake_execute_run(app, run_id, *, already_claimed=False):
        executed.append((run_id, already_claimed))
        done.set()

    async def noop_listen(settings, wakeup):
        await asyncio.sleep(60)

    async def noop_reap(sessions, **kwargs):
        return 0

    real_sleep = asyncio.sleep

    async def fast_sleep(seconds):
        await real_sleep(0.01)

    monkeypatch.setattr(worker_mod, "claim_next_run", flaky_claim)
    monkeypatch.setattr(worker_mod, "_listen_wakeups", noop_listen)
    monkeypatch.setattr(worker_mod, "reap_stale_runs", noop_reap)
    monkeypatch.setattr("app.services.agent.orchestrator.execute_run", fake_execute_run)
    monkeypatch.setattr(worker_mod.asyncio, "sleep", fast_sleep)

    async def exercise():
        client.app.state.settings.max_concurrent_runs = 1
        task = asyncio.create_task(worker_mod.chat_worker(client.app))
        try:
            await asyncio.wait_for(done.wait(), timeout=2.0)
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        assert executed == [(fake_run_id, True)]
        assert attempts["count"] >= 2

    client.portal.call(exercise)


def test_reap_stale_runs_writes_failed_message_and_finish_event(setup_chat):
    from sqlalchemy import select

    from app.models import Message, RunEvent

    client, _, _, _, alice, conv, _ = setup_chat
    run, _ = submit(client, alice, conv, content="僵尸任务测试")
    run_id = uuid.UUID(run["id"])

    async def exercise():
        async with client.app.state.sessions() as db:
            row = await db.get(AgentRun, run_id)
            row.status = "running"
            row.heartbeat_at = now() - timedelta(seconds=120)
            await db.commit()

        reaped = await reap_stale_runs(client.app.state.sessions, stale_seconds=60)
        assert reaped == 1
        async with client.app.state.sessions() as db:
            row = await db.get(AgentRun, run_id)
            assert row.status == "failed"
            assert row.stop_reason == "INTERRUPTED"
            assert row.response_message_id is not None
            msg = await db.get(Message, row.response_message_id)
            assert msg is not None and msg.status == "failed"
            assert "中断" in msg.content
            events = (
                await db.scalars(
                    select(RunEvent).where(
                        RunEvent.run_id == run_id, RunEvent.event_type == "finished"
                    )
                )
            ).all()
            assert len(events) == 1

    client.portal.call(exercise)


def test_sse_aborts_immediately_when_token_revoked_without_leaking_answer(setup_chat):
    from sqlalchemy import select

    from app.models import AuthTokenFamily, User

    client, _, _, _, alice, conv, _ = setup_chat
    run, _ = submit(client, alice, conv, content="北京住宿标准是什么？")
    execute(client, run)

    # Mark run queued again momentarily? Even simpler: keep run completed, revoke token family
    # inside a middleware/hook? Wait: ready_context checks before entering stream_events, so
    # test the mid-stream revocation by keeping run 'running', revoking family on first poll tick.
    run2, _ = submit(client, alice, conv, content="第二轮鉴权测试")
    run2_id = uuid.UUID(run2["id"])

    async def revoke_soon():
        await asyncio.sleep(0.05)
        async with client.app.state.sessions() as db:
            user = await db.scalar(select(User).where(User.username == "alice"))
            families = (
                await db.scalars(
                    select(AuthTokenFamily).where(AuthTokenFamily.user_id == user.id)
                )
            ).all()
            for fam in families:
                fam.revoked_at = now()
            row = await db.get(AgentRun, run2_id)
            row.status = "completed"
            await db.commit()

    # Schedule revocation slightly after SSE stream opens.
    fut = client.portal.start_task_soon(revoke_soon)
    try:
        with client.stream(
            "GET",
            f"{API}/runs/{run2['id']}/events/stream",
            headers=alice,
        ) as resp:
            assert resp.status_code == 200
            body = "".join(resp.iter_text())
    finally:
        fut.result()
    assert "event: error" in body
    assert "AUTH_REQUIRED" in body
    assert "event: completed" not in body


