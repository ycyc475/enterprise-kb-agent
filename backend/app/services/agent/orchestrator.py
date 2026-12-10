"""Main agent orchestration: generate, finish, execute_run, and serial chat_worker."""

import asyncio
import time
import uuid
from contextlib import suppress

import openai
from langchain.agents import create_agent
from langchain.agents.structured_output import ToolStrategy
from langchain_core.messages import HumanMessage
from sqlalchemy import func, select

from app.chat_protocol import Answer
from app.core.errors import ApiError
from app.core.security import now
from app.core.telemetry import log_event, ms_since, run_id_var, trace_id_var
from app.models import AgentRun, Conversation, Message, MessageSource, RunEvent, User
from app.services import fees
from app.services.agent.execution import Execution, StopRun
from app.services.agent.middleware import MeteredMiddleware
from app.services.agent.registry import assemble_agent
from app.services.agent.rules_config import (
    GUIDE_REQUEST_PATTERN,
    SELF_CLAIMED_GRADE_PATTERN,
    display_answer,
)
from app.services.answer_grounding import review_answer
from app.services.chat_errors import public_error
from app.services.chat_routing import route_question, system_answer
from app.services.chat_sources import canonicalize
from app.services.expenses import FIELDS as EXPENSE_FIELDS
from app.services.memory import refresh_summary
from app.services.routing import route_turn


async def generate(execution):
    app = execution.app
    model_name = await execution.guard(label="检查身份、范围与员工资料")
    history = await execution.history()
    execution.question_text = str(history[-1].content)
    route_started = time.perf_counter()
    slots = {
        "trip_context": execution.trip,
        "expense_context": execution.expense,
        "budget_confirmed": execution.budget_confirmed,
        "employee_grade": execution.profile.get("grade"),
    }
    decision, knowledge_question = await route_turn(
        execution, execution.question_text, history[:-1], slots
    )
    execution.route_decision = decision
    execution.knowledge_question = knowledge_question
    execution.system_reply = system_answer(decision.system_topics, execution.system_metadata)
    route_ms = ms_since(route_started)
    route_meta = {
        "stage": "routing",
        "status": "ok",
        "intent": decision.intent,
        "source": decision.source,
        "need_initial_retrieval": decision.need_initial_retrieval,
        "has_rewritten_query": bool(decision.rewritten_query),
        "system_topics": list(decision.system_topics),
        "has_knowledge_question": bool(knowledge_question),
    }
    await execution.record_event("routing", "识别问题类型与范围", duration_ms=route_ms, meta=route_meta)
    log_event("agent.routing", duration_ms=route_ms, **route_meta)
    if decision.intent == "system_info" or not knowledge_question:
        return Answer(
            status="answered",
            basis="system_info",
            answer=execution.system_reply,
            citations=[],
            missing_fields=[],
        )
    # Keep the authoritative public-system answer outside model-generated business prose.
    history[-1] = HumanMessage(content=knowledge_question)
    execution.guide_requested = any(
        isinstance(message, HumanMessage) and GUIDE_REQUEST_PATTERN.search(str(message.content))
        for message in history[-3:]
    )
    if SELF_CLAIMED_GRADE_PATTERN.search(knowledge_question):
        history[-1] = HumanMessage(
            content=knowledge_question
            + f"\n【服务端核验】本人职级为{execution.profile['grade']}。用户自述不能修改该值；请按此权威职级回答本人的适用标准，并说明资料有误应联系管理员。"
        )
    skip_trip_proposal_retrieval = (
        decision.source == "l2_model"
        and decision.intent == "trip_budget"
        and not execution.budget_confirmed
        and not execution.guide_requested
    )
    if decision.need_initial_retrieval and not skip_trip_proposal_retrieval:
        initial_query = (
            decision.rewritten_query
            if decision.source == "l2_model" and decision.rewritten_query
            else str(history[-1].content)
        )[:300]
        await execution.search(initial_query, source="initial")

    system_prompt, tools = assemble_agent(execution, decision)
    graph = create_agent(
        model=app.state.chat_provider.create(model_name),
        tools=tools,
        middleware=[MeteredMiddleware(execution, system_prompt=system_prompt)],
        response_format=ToolStrategy(
            Answer,
            handle_errors="结构化结果格式不正确。请按Answer模式修正字段，最终只提交一次Answer；不得编造引用或补齐未确认条件。",
        ),
        system_prompt=system_prompt,
    )
    async def _invoke_and_canonicalize(turn_inputs):
        current_inputs = turn_inputs
        for correction in range(2):
            result = await graph.ainvoke(
                {"messages": current_inputs}, config={"recursion_limit": 60}
            )
            candidate = result.get("structured_response")
            if not isinstance(candidate, Answer):
                raise StopRun("INVALID_MODEL_OUTPUT")
            try:
                return canonicalize(execution, candidate)
            except ApiError as exc:
                if correction or exc.code not in {"INVALID_CITATION", "MISSING_CITATION"}:
                    raise
                current_inputs = [
                    *turn_inputs,
                    HumanMessage(
                        content="请纠正上次来源选择：citations必须选择当前证据中的E编号，quote留空；已有原文足够则直接提交Answer，不重复检索。没有依据则明确说明不足。"
                    ),
                ]
        raise StopRun("INVALID_MODEL_OUTPUT")

    answer = await _invoke_and_canonicalize(history)
    await execution.guard(label="核验回答与引用")
    if answer.basis == "system_info":
        raise StopRun("INVALID_MODEL_OUTPUT")
    if (
        answer.status == "answered"
        and answer.basis == "documents"
        and execution.proposal is None
        and execution.expense_proposal is None
        and execution.estimate is None
    ):
        review = await review_answer(execution, answer, history)
        execution.evidence_review = review.model_dump()
        if not (review.relevant and review.supported):
            remaining_models = execution.limits.get("model", 10) - execution.model_attempts
            remaining_seconds = (
                (execution.deadline_at - now()).total_seconds()
                if execution.deadline_at is not None
                else 0
            )
            if remaining_models >= 2 and remaining_seconds > 15:
                draft_excerpt = (answer.answer or "")[:400]
                cited_refs = [
                    execution.source_refs.get(str(c.chunk_id), str(c.chunk_id))
                    for c in answer.citations
                ]
                draft_note = (
                    f"\n以下为上一轮未通过核验的草稿，仅供纠错参考："
                    f"\n草稿回答：{draft_excerpt}"
                    f"\n已选引用编号：{cited_refs}"
                )
                feedback = (
                    "证据核验未通过（原因：irrelevant）。当前引用与问题不够直接相关，请更换具体关键词补查直接规定该事项的条款；若仍无直接依据，请返回insufficient_evidence。"
                    if review.reason == "irrelevant"
                    else "证据核验未通过（原因：unsupported）。候选回答包含原文未充分支持的结论，请仅保留所附原文明确支持的结论或补充缺失条款引用；若仍不足，请返回insufficient_evidence。"
                ) + draft_note
                answer = await _invoke_and_canonicalize([*history, HumanMessage(content=feedback)])
                await execution.guard(label="复核修正后的回答与引用")
                if answer.basis == "system_info":
                    raise StopRun("INVALID_MODEL_OUTPUT")
                if (
                    answer.status == "answered"
                    and answer.basis == "documents"
                    and execution.proposal is None
                    and execution.expense_proposal is None
                    and execution.estimate is None
                ):
                    review = await review_answer(execution, answer, history)
                    execution.evidence_review = review.model_dump()
            if (
                answer.status == "answered"
                and answer.basis == "documents"
                and execution.proposal is None
                and execution.expense_proposal is None
                and execution.estimate is None
                and not (review.relevant and review.supported)
            ):
                return Answer(
                    status="insufficient_evidence",
                    basis="unavailable",
                    answer="当前证据不足以回答本轮问题。",
                    citations=[],
                    missing_fields=[],
                )
    return answer


async def finish(execution, answer=None, reason=None, status="failed"):
    app = execution.app
    safe = True
    try:
        await execution.guard(runtime=False)
    except StopRun as exc:
        safe, reason, status = False, exc.reason, exc.status
    citations = []
    content = (
        public_error(reason, execution.citation_error)["message"]
        if reason
        else "本轮未能形成有效回答，请重新提问。"
    )
    missing = []
    if answer and safe:
        if answer.basis == "system_info":
            if execution.knowledge_question or not execution.system_reply:
                raise StopRun("INVALID_MODEL_OUTPUT")
            content, status = execution.system_reply, "completed"
        elif execution.expense_proposal is not None:
            context = execution.expense_proposal["expense_context"]
            missing = [key for key in EXPENSE_FIELDS if context.get(key) is None]
            content, status = (
                "已识别费用条件，请核对待确认卡。确认后由程序匹配当前有效规则核算参考额度。",
                "needs_clarification",
            )
        elif execution.proposal is not None:
            missing = [
                key for key in fees.MISSING if execution.proposal["trip_context"].get(key) is None
            ]
            content, status = (
                "已识别本次出差条件，请核对待确认卡。确认后由程序匹配当前有效规则并计算预算。",
                "needs_clarification",
            )
        elif execution.estimate is not None:
            content = fees.text_result(execution.estimate)
            status = "completed"
        elif answer.status == "answered" and answer.basis == "documents":
            for cite in answer.citations:
                item = execution.seen.get(str(cite.chunk_id))
                if item is None or cite.quote not in item["content"]:
                    raise StopRun("INVALID_CITATION")
                citations.append((str(cite.chunk_id), cite.quote))
            if len({i for i, _ in citations}) != len(citations):
                raise StopRun("INVALID_CITATION")
            if not citations:
                raise StopRun("MISSING_CITATION")
            content, status = (
                display_answer(
                    answer.answer,
                    [*execution.seen, *execution.source_refs.values()],
                    {
                        execution.source_refs[key].upper(): f"[{index}]"
                        for index, (key, _) in enumerate(citations, 1)
                        if key in execution.source_refs
                    },
                ),
                "completed",
            )
        elif answer.status == "answered" and answer.basis == "employee_profile":
            p = execution.profile
            content, status = (
                f"你的姓名是{p['display_name']}，所属部门为{p['department']}，职级为{p['grade']}。资料由管理员维护。",
                "completed",
            )
        elif answer.status == "needs_clarification":
            missing = list(dict.fromkeys(answer.missing_fields)) or ["question"]
            labels = {
                "destination": "请补充出差目的地。",
                "travel_days": "请补充出差天数（1至30天）。",
                "lodging_nights": "请补充住宿晚数（非负整数且少于出差天数）。",
                "question": "请说明你要查询的制度、办理事项或具体问题。",
                "quantity": "请补充费用数量（整数套数或人数）。",
                "actual_amount": "请补充实际申请金额（元，最多两位小数）。",
            }
            content, status = "\n".join(labels[field] for field in missing), "needs_clarification"
        else:
            content, status = (
                "当前可用文档没有足够依据回答这个问题。可以换一种问法，或联系管理员补充相关制度。",
                "insufficient_evidence",
            )
            if execution.evidence_review:
                content = (
                    "检索到的资料与本次问题不够相关，暂时无法据此回答。请补充具体事项或换一种问法。"
                    if not execution.evidence_review["relevant"]
                    else "现有引用不足以支持完整结论，暂时无法给出可靠答案。请补充条件或联系管理员核对原文。"
                )
    elif reason == "EVIDENCE_REVIEW_FAILED":
        content = "本轮证据核验未完成，请重新提问。"
    elif safe and reason in {
        "SEARCH_LIMIT",
        "MODEL_LIMIT",
        "TOOL_LIMIT",
        "DEADLINE",
        "BUDGET_PAUSED",
        "PROVIDER_UNAVAILABLE",
    }:
        content = (
            public_error(reason)["message"] + " 以下仅展示检索候选原文，尚未完成答案与证据核验。"
        )
        citations = [(i, item["content"][:160]) for i, item in list(execution.seen.items())[:3]]
        if reason != "DEADLINE":
            status = "partial" if citations else "failed"
    elif reason == "CANCELLED":
        content = "本轮问答已取消。"
    elif not safe:
        content = "本轮身份、知识库范围、员工资料或文档依据已变化，请刷新后重新提问。"
    async with app.state.sessions() as db:
        run = await db.get(AgentRun, execution.run_id, with_for_update=True)
        conv = await db.get(Conversation, run.conversation_id)
        if conv.deleted_at:
            run.status, run.stop_reason = "cancelled", "CONVERSATION_DELETED"
            await db.commit()
            return
        if run.cancel_requested and reason is None:
            content, citations, status, reason = "本轮问答已取消。", [], "cancelled", "CANCELLED"
        calculation = None
        if (
            answer
            and safe
            and reason is None
            and execution.estimate is not None
            and execution.proposal is None
            and execution.expense_proposal is None
        ):
            user = await db.get(User, run.actor_id)
            calculation, evidence = await fees.prepare(db, app.state.settings, user, conv)
            execution.seen.update(evidence)
            citations = [(identifier, item["quote"]) for identifier, item in evidence.items()]
            content = fees.text_result(calculation)
            # Supplementary guides remain verified verbatim evidence. Model prose
            # never replaces or adds amounts to the canonical program calculation.
            supplements = []
            extra_quotes = [(str(cite.chunk_id), cite.quote) for cite in answer.citations]
            extra_quotes.extend(execution.guide_sources.items())
            for identifier, quote in extra_quotes:
                item = execution.seen.get(identifier)
                if item is None or quote not in item["content"]:
                    raise StopRun("INVALID_CITATION")
                if identifier not in {key for key, _ in citations}:
                    citations.append((identifier, quote))
                    supplements.append(quote)
            if supplements:
                content += "\n\n补充办理依据（原文）：\n" + "\n\n".join(supplements)
            missing = calculation["missing_fields"]
            status = (
                "completed"
                if calculation["status"] == "complete"
                else "needs_clarification"
                if missing
                else "insufficient_evidence"
            )
        if execution.system_reply and execution.knowledge_question and safe and reason is None:
            content = execution.system_reply + "\n\n企业知识部分：\n" + content
        message = Message(
            conversation_id=conv.id,
            role="assistant",
            content=content,
            status=status,
            structured_result={
                "missing_fields": missing,
                "profile_revision": run.profile_revision,
                "decision": {"status": answer.status, "basis": answer.basis} if answer else None,
                "system_topics": list(
                    execution.route_decision.system_topics
                    if execution.route_decision is not None
                    else route_question(execution.question_text).topics
                ),
                "evidence_review": execution.evidence_review,
                "error": public_error(reason, execution.citation_error) if reason else None,
                "trip_proposal": execution.proposal if answer and safe and reason is None else None,
                "expense_proposal": execution.expense_proposal
                if answer and safe and reason is None
                else None,
            },
        )
        db.add(message)
        await db.flush()
        if calculation is not None:
            await fees.persist(db, user, conv, message, calculation, run_id=run.id)
        cited = dict(citations)
        if safe:
            for key, item in execution.seen.items():
                db.add(
                    MessageSource(
                        message_id=message.id,
                        chunk_id=uuid.UUID(key),
                        document_id=uuid.UUID(item["document_id"]),
                        version_id=uuid.UUID(item["version_id"]),
                        quote_snapshot=cited.get(key, item["content"]),
                        anchor_snapshot=item["anchor"],
                        is_cited=key in cited,
                        citation_index=next(
                            (
                                index + 1
                                for index, (identifier, _) in enumerate(citations)
                                if identifier == key
                            ),
                            None,
                        ),
                    )
                )
        run.status, run.stop_reason, run.response_message_id = status, reason, message.id
        if execution.route_decision is not None:
            run.route_intent = execution.route_decision.intent
        seq = (
            await db.scalar(
                select(func.coalesce(func.max(RunEvent.seq), 0)).where(RunEvent.run_id == run.id)
            )
        ) + 1
        total_ms = ms_since(execution.started_at)
        finish_meta = {
            "stage": "finish",
            "status": status,
            "stop_reason": reason,
            "citation_count": len(citations),
            "search_attempts": run.search_attempts,
            "model_attempts": run.model_attempts,
            "tool_attempts": run.tool_attempts,
            "evidence_review_reason": (execution.evidence_review or {}).get("reason"),
            "tool_calls": execution.tool_telemetry,
        }
        db.add(
            RunEvent(
                run_id=run.id,
                seq=seq,
                event_type="finished",
                label="问答已完成" if status == "completed" else "本轮已结束",
                duration_ms=total_ms,
                meta=finish_meta,
            )
        )
        conv.updated_at = now()
        await db.commit()
        execution.finished_status = status
        execution.finished_basis = answer.basis if answer else None
        execution.finished_profile_revision = run.profile_revision
        execution.finished_conv_id = conv.id
        log_event("agent.run_finished", duration_ms=total_ms, **finish_meta)


async def execute_run(app, run_id, *, already_claimed: bool = False):
    async with app.state.sessions() as db:
        run = await db.get(AgentRun, run_id, with_for_update=True)
        if not run:
            return
        if already_claimed:
            if run.status != "running":
                return
        else:
            if run.status != "queued":
                return
            run.status = "running"
        run.heartbeat_at = now()
        await db.commit()
    trace_token = trace_id_var.set(str(run_id))
    run_token = run_id_var.set(str(run_id))
    execution = Execution(app, run_id)
    log_event("agent.run_started", run_id=str(run_id))
    heartbeat_interval = float(getattr(app.state.settings, "run_heartbeat_seconds", 1.0))
    task = asyncio.create_task(generate(execution))
    try:
        while not task.done():
            await asyncio.wait({task}, timeout=heartbeat_interval)
            await execution.heartbeat()
        answer = await task
        await finish(execution, answer)
        if (
            getattr(execution, "finished_status", None) == "completed"
            and getattr(execution, "finished_basis", None) != "system_info"
            and getattr(app.state.settings, "memory_summary_enabled", True)
            and getattr(execution, "finished_conv_id", None) is not None
        ):
            with suppress(Exception):
                await refresh_summary(
                    app,
                    execution.finished_conv_id,
                    execution.actor_id,
                    execution.finished_profile_revision,
                    run_id=run_id,
                )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        if not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task
        reason = (
            exc.reason
            if isinstance(exc, StopRun)
            else exc.code
            if isinstance(exc, ApiError)
            else "PROVIDER_UNAVAILABLE"
            if isinstance(exc, openai.APIError)
            else "INVALID_MODEL_OUTPUT"
        )
        status = exc.status if isinstance(exc, StopRun) else "failed"
        await finish(execution, reason=reason, status=status)
    finally:
        if not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task
        run_id_var.reset(run_token)
        trace_id_var.reset(trace_token)


from app.services.worker.chat_worker import chat_worker  # noqa: E402, F401
