"""Structured schemas for two-tier intent routing and query rewriting."""

from dataclasses import dataclass
from typing import Literal

from app.schemas import Input

IntentType = Literal[
    "system_info",
    "employee_profile",
    "policy_qa",
    "trip_budget",
    "expense_calc",
    "mixed",
]

SystemTopic = Literal[
    "model",
    "identity",
    "capabilities",
    "upload_help",
    "confirmation_help",
    "greeting",
    "thanks",
]


@dataclass(frozen=True)
class QuestionRoute:
    topics: tuple[str, ...]
    knowledge_question: str


class RouteDecision(Input):
    intent: IntentType
    system_topics: list[SystemTopic] = []
    need_initial_retrieval: bool = True
    rewritten_query: str = ""
    expense_kind_hint: Literal["office", "training", "hospitality"] | None = None
    source: Literal["l1_rule", "l2_model", "fallback"] = "l2_model"
