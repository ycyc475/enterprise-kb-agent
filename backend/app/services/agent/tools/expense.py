"""Expense context proposal tool builder for office/training/hospitality expenses."""

import json
import re
from decimal import Decimal, InvalidOperation

from langchain_core.tools import tool

from app.expense_protocol import ExpenseContext, ExpenseKind
from app.services.agent.rules_config import (
    EXPENSE_AMOUNT_PATTERN,
    EXPENSE_KIND_MARKERS,
    explicit_quantities,
)


def build_propose_expense_context_tool(execution):
    @tool
    async def propose_expense_context(
        kind: ExpenseKind, quantity: int | None = None, actual_amount: str | None = None
    ) -> str:
        """提议办公采购office/培训training/业务招待hospitality的待确认条件，不计算。quantity为套数/人数，actual_amount为用户明确提供的实际申请金额。"""
        await execution.guard(label="识别其他费用条件，等待用户确认")
        if execution.proposal is not None:
            return "本轮已在处理差旅条件；请一次确认一种费用。"
        if not re.search(EXPENSE_KIND_MARKERS[kind], execution.question_text):
            return "费用类型不明确，请先询问用户。"
        proposed = {"kind": kind}
        if quantity is not None and explicit_quantities(
            execution.question_text, "套" if kind == "office" else "人"
        ) == {quantity}:
            proposed["quantity"] = quantity
        amounts = EXPENSE_AMOUNT_PATTERN.findall(execution.question_text)
        if actual_amount is not None:
            try:
                value = Decimal(actual_amount)
                if value in {Decimal(amount) for amount in amounts}:
                    proposed["actual_amount"] = actual_amount
            except InvalidOperation:
                return "实际申请金额格式不合法。"
        try:
            context = ExpenseContext.model_validate(proposed)
        except ValueError:
            return "费用条件不合法，请确认整数数量及最多两位小数的非负金额。"
        execution.expense_proposal = {
            "expense_context": context.model_dump(mode="json", exclude_none=True),
            "context_revision": execution.context_revision,
            "profile_revision": execution.profile["revision"],
        }
        return json.dumps(
            {"status": "needs_confirmation", **execution.expense_proposal}, ensure_ascii=False
        )

    return propose_expense_context
