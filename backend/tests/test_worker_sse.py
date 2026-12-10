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
