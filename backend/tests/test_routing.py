"""M7b unit and integration tests for two-tier routing, query rewriting, and dynamic assembly."""

import asyncio
import uuid

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field
from sqlalchemy import select

from app.models import AgentRun, UsageRecord
from app.services.agent.execution import Execution
from app.services.agent.registry import assemble_agent
from app.services.chat_agent import execute_run
from app.services.routing import RouteDecision, route_turn
from tests.test_m3 import API, ScriptedModel, submit

pytest_plugins = ["tests.test_m3"]


class ScriptedRouterModel(BaseChatModel):
    decision: dict = Field(default_factory=dict)
    delay: float = 0.0
    fail: bool = False
    malformed: bool = False
    calls: int = 0

    @property
    def _llm_type(self):
        return "scripted-router"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, **kwargs):
        raise NotImplementedError

    async def _agenerate(self, messages, **kwargs):
        self.calls += 1
        if self.delay > 0:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError("router boom")
        if self.malformed:
            return ChatResult(
                generations=[ChatGeneration(message=AIMessage(content="not a tool call"))]
            )
        return ChatResult(
            generations=[
                ChatGeneration(
                    message=AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "RouteDecision",
                                "args": self.decision,
                                "id": uuid.uuid4().hex,
                            }
                        ],
                        usage_metadata={
                            "input_tokens": 40,
                            "output_tokens": 20,
                            "total_tokens": 60,
                        },
                    )
                )
            ]
        )


class ScriptedRouterProvider:
    def __init__(self, model: ScriptedRouterModel):
        self.model = model
        self.ready = True

    def create(self, model_name, **kwargs):
        return self.model


def test_l1_fast_path_skips_l2_model_and_retrieval(setup_chat):
    client, _, _, _, alice, conv, _ = setup_chat
    router_model = ScriptedRouterModel(decision={"intent": "policy_qa"})
    client.app.state.router_provider = ScriptedRouterProvider(router_model)
    try:
        run, _ = submit(client, alice, conv, content="你好")
        client.portal.call(execute_run, client.app, uuid.UUID(run["id"]))
        assert router_model.calls == 0
        detail = client.get(f"{API}/runs/{run['id']}", headers=alice).json()["data"]
        assert detail["status"] == "completed"
        assert detail["search_attempts"] == 0
        assert detail["model_attempts"] == 0
    finally:
        if hasattr(client.app.state, "router_provider"):
            delattr(client.app.state, "router_provider")


def test_l2_colloquial_system_info_uses_authoritative_server_answer(setup_chat):
    client, _, _, _, alice, conv, _ = setup_chat
    router_model = ScriptedRouterModel(
        decision={
            "intent": "system_info",
            "system_topics": ["model"],
            "need_initial_retrieval": False,
            "rewritten_query": "",
        }
    )
    client.app.state.router_provider = ScriptedRouterProvider(router_model)
    client.app.state.settings.chat_model = "qwen3.7-flash"
    client.app.state.settings.router_model = "qwen3.7-flash"
    try:
        run, _ = submit(client, alice, conv, content="请问背后驱动你的AI引擎版本是啥来着")
        client.portal.call(execute_run, client.app, uuid.UUID(run["id"]))
        assert router_model.calls == 1
        assert client.app.state.chat_provider.model.calls == 0
        detail = client.get(f"{API}/runs/{run['id']}", headers=alice).json()["data"]
        assert detail["status"] == "completed"
        assert detail["search_attempts"] == 0
        msgs = client.get(f"{API}/conversations/{conv['id']}/messages", headers=alice).json()[
            "data"
        ]["items"]
        assert "qwen3.7-flash" in msgs[-1]["content"]
        assert "text-embedding-v4" in msgs[-1]["content"]

        async def check_usage():
            async with client.app.state.sessions() as db:
                row = await db.scalar(
                    select(UsageRecord).where(
                        UsageRecord.run_id == uuid.UUID(run["id"]),
                        UsageRecord.operation == "routing",
                    )
                )
                assert row is not None
                assert row.status == "estimated"
                assert row.input_tokens == 40
                assert row.output_tokens == 20

        client.portal.call(check_usage)
    finally:
        if hasattr(client.app.state, "router_provider"):
            delattr(client.app.state, "router_provider")


def test_l2_employee_profile_skips_initial_retrieval(setup_chat, monkeypatch):
    client, _, _, _, alice, conv, _ = setup_chat
    router_model = ScriptedRouterModel(
        decision={
            "intent": "employee_profile",
            "system_topics": [],
            "need_initial_retrieval": False,
            "rewritten_query": "",
        }
    )
    client.app.state.router_provider = ScriptedRouterProvider(router_model)
    client.app.state.settings.router_model = "qwen3.7-flash"

    async def profile_answer(self, messages, **kwargs):
        self.calls += 1
        return ChatResult(
            generations=[
                ChatGeneration(
                    message=AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "Answer",
                                "args": {
                                    "status": "answered",
                                    "basis": "employee_profile",
                                    "answer": "你是Alice",
                                    "citations": [],
                                    "missing_fields": [],
                                },
                                "id": uuid.uuid4().hex,
                            }
                        ],
                        usage_metadata={"input_tokens": 50, "output_tokens": 20, "total_tokens": 70},
                    )
                )
            ]
        )

    monkeypatch.setattr(ScriptedModel, "_agenerate", profile_answer)
    try:
        run, _ = submit(client, alice, conv, content="帮我看看我目前的职级和所在部门")
        client.portal.call(execute_run, client.app, uuid.UUID(run["id"]))
        detail = client.get(f"{API}/runs/{run['id']}", headers=alice).json()["data"]
        assert detail["status"] == "completed"
        assert detail["search_attempts"] == 0
    finally:
        if hasattr(client.app.state, "router_provider"):
            delattr(client.app.state, "router_provider")


def test_l2_query_rewrite_used_for_initial_retrieval(setup_chat, monkeypatch):
    client, _, _, _, alice, conv, _ = setup_chat
    router_model = ScriptedRouterModel(
        decision={
            "intent": "policy_qa",
            "system_topics": [],
            "need_initial_retrieval": True,
            "rewritten_query": "S1职级在北京的出差住宿标准",
        }
    )
    client.app.state.router_provider = ScriptedRouterProvider(router_model)
    client.app.state.settings.router_model = "qwen3.7-flash"
    captured_queries = []
    original_search = Execution.search

    async def spy_search(self, query, *, source="tool"):
        captured_queries.append((source, query))
        return await original_search(self, query, source=source)

    monkeypatch.setattr(Execution, "search", spy_search)
    try:
        run, _ = submit(client, alice, conv, content="那北京呢？")
        client.portal.call(execute_run, client.app, uuid.UUID(run["id"]))
        assert ("initial", "S1职级在北京的出差住宿标准") in captured_queries
    finally:
        if hasattr(client.app.state, "router_provider"):
            delattr(client.app.state, "router_provider")


def test_l2_timeout_and_malformed_fallback_to_policy_qa(setup_chat):
    client, _, _, _, alice, conv, _ = setup_chat
    client.app.state.settings.router_model = "qwen3.7-flash"
    run_resp, _ = submit(client, alice, conv, content="北京出差住宿标准是多少？")
    run_id = uuid.UUID(run_resp["id"])

    async def exercise():
        async with client.app.state.sessions() as db:
            run_row = await db.get(AgentRun, run_id)
            run_row.status = "running"
            await db.commit()
        execution = Execution(client.app, run_id)
        await execution.guard()

        # Timeout fallback
        client.app.state.router_provider = ScriptedRouterProvider(ScriptedRouterModel(delay=0.5))
        decision, kq = await route_turn(
            execution, "北京出差住宿标准是多少？", [], {}, timeout_seconds=0.05
        )
        assert decision.source == "fallback"
        assert decision.intent == "policy_qa"
        assert decision.need_initial_retrieval is True
        assert kq == "北京出差住宿标准是多少？"

        # Malformed output fallback
        client.app.state.router_provider = ScriptedRouterProvider(
            ScriptedRouterModel(malformed=True)
        )
        decision2, _ = await route_turn(execution, "北京出差住宿标准是多少？", [], {})
        assert decision2.source == "fallback"
        assert decision2.need_initial_retrieval is True

    try:
        client.portal.call(exercise)
    finally:
        if hasattr(client.app.state, "router_provider"):
            delattr(client.app.state, "router_provider")


def test_dynamic_registry_binds_tools_by_intent(setup_chat):
    client, _, _, _, _, _, _ = setup_chat
    execution = Execution(client.app, uuid.uuid4())

    _, profile_tools = assemble_agent(
        execution,
        RouteDecision(intent="employee_profile", need_initial_retrieval=False, source="l2_model"),
    )
    assert [t.name for t in profile_tools] == ["get_employee_profile"]

    _, policy_tools = assemble_agent(
        execution,
        RouteDecision(intent="policy_qa", need_initial_retrieval=True, source="l2_model"),
    )
    assert [t.name for t in policy_tools] == ["search_knowledge", "get_employee_profile"]

    _, trip_proposal_tools = assemble_agent(
        execution,
        RouteDecision(intent="trip_budget", need_initial_retrieval=True, source="l2_model"),
    )
    assert [t.name for t in trip_proposal_tools] == [
        "propose_trip_context",
        "get_employee_profile",
    ]

    execution.budget_confirmed = True
    _, trip_confirmed_tools = assemble_agent(
        execution,
        RouteDecision(intent="trip_budget", need_initial_retrieval=True, source="l2_model"),
    )
    assert [t.name for t in trip_confirmed_tools] == [
        "search_knowledge",
        "get_employee_profile",
        "propose_trip_context",
        "calculate_travel_budget",
    ]
    execution.budget_confirmed = False

    _, expense_tools = assemble_agent(
        execution,
        RouteDecision(
            intent="expense_calc",
            need_initial_retrieval=True,
            expense_kind_hint="office",
            source="l2_model",
        ),
    )
    assert [t.name for t in expense_tools] == [
        "search_knowledge",
        "get_employee_profile",
        "propose_expense_context",
    ]

    # Fallback and mixed always bind all 5 tools safely
    _, fallback_tools = assemble_agent(
        execution,
        RouteDecision(intent="policy_qa", need_initial_retrieval=True, source="fallback"),
    )
    assert len(fallback_tools) == 5
    _, mixed_tools = assemble_agent(
        execution,
        RouteDecision(intent="mixed", need_initial_retrieval=True, source="l2_model"),
    )
    assert len(mixed_tools) == 5


def test_middleware_hides_search_tool_when_search_closed(setup_chat):
    from langchain_core.messages import HumanMessage

    from app.services.agent.middleware import MeteredMiddleware
    from app.services.agent.tools import build_all_tools

    client, _, _, _, alice, conv, _ = setup_chat
    run, _ = submit(client, alice, conv, content="公司工资制度规定每月几号发薪？")
    run_id = uuid.UUID(run["id"])

    class FakeRequest:
        def __init__(self, tools):
            self.messages = [HumanMessage(content="公司工资制度规定每月几号发薪？")]
            self.tools = tools

        def override(self, **kwargs):
            return kwargs

    class FakeResponse:
        def __init__(self):
            self.result = [
                AIMessage(
                    content="done",
                    usage_metadata={"input_tokens": 20, "output_tokens": 10, "total_tokens": 30},
                )
            ]

    async def exercise():
        async with client.app.state.sessions() as db:
            row = await db.get(AgentRun, run_id)
            row.status = "running"
            await db.commit()
        execution = Execution(client.app, run_id)
        await execution.guard()
        execution.search_closed = True
        middleware = MeteredMiddleware(execution)
        captured = {}

        async def handler(revised):
            captured["tools"] = [t.name for t in revised["tools"]]
            return FakeResponse()

        await middleware.awrap_model_call(FakeRequest(build_all_tools(execution)), handler)
        assert "search_knowledge" not in captured["tools"]
        assert "get_employee_profile" in captured["tools"]

    client.portal.call(exercise)


def test_l2_routing_propagates_budget_paused_without_fallback(setup_chat):
    from decimal import Decimal

    import pytest

    from app.core.errors import ApiError

    client, _, _, _, alice, conv, _ = setup_chat
    client.app.state.settings.router_model = "qwen3.7-flash"
    run_resp, _ = submit(client, alice, conv, content="北京出差住宿标准是多少？")
    run_id = uuid.UUID(run_resp["id"])

    async def exercise():
        async with client.app.state.sessions() as db:
            run_row = await db.get(AgentRun, run_id)
            run_row.status = "running"
            db.add(
                UsageRecord(
                    operation="chat",
                    model="qwen3.7-flash",
                    status="estimated",
                    estimated_cost=client.app.state.settings.budget_limit_cny + Decimal("1"),
                )
            )
            await db.commit()
        execution = Execution(client.app, run_id)
        await execution.guard()
        client.app.state.router_provider = ScriptedRouterProvider(
            ScriptedRouterModel(decision={"intent": "policy_qa"})
        )
        with pytest.raises(ApiError) as exc:
            await route_turn(execution, "北京出差住宿标准是多少？", [], {})
        assert exc.value.code == "BUDGET_PAUSED"

    try:
        client.portal.call(exercise)
    finally:
        if hasattr(client.app.state, "router_provider"):
            delattr(client.app.state, "router_provider")


