"""Two-tier intent routing and query rewriting package."""

from app.services.routing.classifier import (
    ROUTER_SYSTEM,
    ROUTER_TIMEOUT_SECONDS,
    classify_with_model,
    fallback_decision,
)
from app.services.routing.rules import (
    PATTERNS,
    route_question,
    system_answer,
    topic_for,
    try_l1_route,
)
from app.services.routing.schemas import QuestionRoute, RouteDecision
from app.services.routing.service import route_turn

__all__ = [
    "PATTERNS",
    "QuestionRoute",
    "ROUTER_SYSTEM",
    "ROUTER_TIMEOUT_SECONDS",
    "RouteDecision",
    "classify_with_model",
    "fallback_decision",
    "route_question",
    "route_turn",
    "system_answer",
    "topic_for",
    "try_l1_route",
]
