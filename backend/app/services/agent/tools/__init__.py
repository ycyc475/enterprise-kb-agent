"""Tool builders for the enterprise knowledge QA agent."""

from app.services.agent.tools.expense import build_propose_expense_context_tool
from app.services.agent.tools.profile import build_get_employee_profile_tool
from app.services.agent.tools.retrieval import build_search_knowledge_tool
from app.services.agent.tools.trip import (
    build_calculate_travel_budget_tool,
    build_propose_trip_context_tool,
)


def build_all_tools(execution):
    return [
        build_search_knowledge_tool(execution),
        build_get_employee_profile_tool(execution),
        build_propose_trip_context_tool(execution),
        build_calculate_travel_budget_tool(execution),
        build_propose_expense_context_tool(execution),
    ]


__all__ = [
    "build_all_tools",
    "build_calculate_travel_budget_tool",
    "build_get_employee_profile_tool",
    "build_propose_expense_context_tool",
    "build_propose_trip_context_tool",
    "build_search_knowledge_tool",
]
