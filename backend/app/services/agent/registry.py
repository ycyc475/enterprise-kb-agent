"""Dynamic prompt and tool assembly driven by RouteDecision.intent."""

from app.services.agent.prompts import (
    BASE_SYSTEM_PROMPT,
    EXPENSE_RULES,
    POLICY_QA_RULES,
    SYSTEM,
    TRIP_RULES,
)
from app.services.agent.tools import (
    build_all_tools,
    build_calculate_travel_budget_tool,
    build_get_employee_profile_tool,
    build_propose_expense_context_tool,
    build_propose_trip_context_tool,
    build_search_knowledge_tool,
)
from app.services.routing.schemas import RouteDecision


def assemble_agent(execution, decision: RouteDecision | None) -> tuple[str, list]:
    """Return ``(system_prompt, tools)`` tailored to the routed intent.

    When routing falls back (``source == 'fallback'``) or ``intent == 'mixed'`` or
    the user has already confirmed a travel budget in this turn, bind the full safe
    toolset so no legitimate business flow is blocked.
    """
    if decision is None or decision.source == "fallback" or decision.intent == "mixed":
        return SYSTEM, build_all_tools(execution)

    if execution.budget_confirmed and decision.intent not in {"trip_budget", "mixed"}:
        return SYSTEM, build_all_tools(execution)

    if decision.intent == "employee_profile":
        prompt = "\n".join([BASE_SYSTEM_PROMPT, POLICY_QA_RULES])
        return prompt, [build_get_employee_profile_tool(execution)]

    if decision.intent == "policy_qa":
        prompt = "\n".join([BASE_SYSTEM_PROMPT, POLICY_QA_RULES])
        return prompt, [
            build_search_knowledge_tool(execution),
            build_get_employee_profile_tool(execution),
        ]

    if decision.intent == "trip_budget":
        if not execution.budget_confirmed and not execution.guide_requested:
            prompt = "\n".join([BASE_SYSTEM_PROMPT, TRIP_RULES])
            return prompt, [
                build_propose_trip_context_tool(execution),
                build_get_employee_profile_tool(execution),
            ]
        prompt = "\n".join([BASE_SYSTEM_PROMPT, TRIP_RULES, POLICY_QA_RULES])
        return prompt, [
            build_search_knowledge_tool(execution),
            build_get_employee_profile_tool(execution),
            build_propose_trip_context_tool(execution),
            build_calculate_travel_budget_tool(execution),
        ]

    if decision.intent == "expense_calc":
        prompt = "\n".join([BASE_SYSTEM_PROMPT, POLICY_QA_RULES, EXPENSE_RULES])
        return prompt, [
            build_search_knowledge_tool(execution),
            build_get_employee_profile_tool(execution),
            build_propose_expense_context_tool(execution),
        ]

    return SYSTEM, build_all_tools(execution)
