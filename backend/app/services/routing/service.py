"""Unified two-tier routing service entrypoint."""

from app.services.routing.classifier import ROUTER_TIMEOUT_SECONDS, classify_with_model
from app.services.routing.rules import try_l1_route
from app.services.routing.schemas import RouteDecision


async def route_turn(
    execution,
    question: str,
    recent_history: list,
    slots: dict,
    *,
    timeout_seconds: float = ROUTER_TIMEOUT_SECONDS,
) -> tuple[RouteDecision, str]:
    """Run L1 regex fast-path followed by L2 structured router with 5s timeout fallback.

    Returns ``(decision, knowledge_question)`` where ``knowledge_question`` is empty
    for pure ``system_info`` turns.
    """
    l1_route, l1_decision = try_l1_route(question)
    if l1_decision is not None:
        return l1_decision, ""

    target_question = l1_route.knowledge_question or question.strip()
    decision = await classify_with_model(
        execution,
        target_question,
        recent_history,
        slots,
        l1_topics=l1_route.topics,
        timeout_seconds=timeout_seconds,
    )
    if decision.intent == "system_info":
        if not decision.system_topics:
            decision = decision.model_copy(update={"system_topics": ["identity"]})
        return decision, ""
    return decision, target_question
