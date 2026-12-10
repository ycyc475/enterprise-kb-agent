"""Trip context proposal and deterministic travel budget calculation tool builders."""

import json

from langchain_core.tools import tool

from app.chat_protocol import TripContext
from app.models import AgentRun, Conversation, User
from app.services import fees
from app.services.agent.rules_config import GUIDE_HEADING_PATTERN, explicit_quantities


def build_propose_trip_context_tool(execution):
    @tool
    async def propose_trip_context(
        destination: str | None = None,
        travel_days: int | None = None,
        lodging_nights: int | None = None,
    ) -> str:
        """提取用户明确给出的出差条件，生成待确认卡，不保存或计算。未提及的参数不传；禁止推断住宿晚数。"""
        await execution.guard(label="识别出差条件，等待用户确认")
        if execution.expense_proposal is not None:
            return "本轮已在确认其他费用，请一次确认一种费用。"
        try:
            given = TripContext(
                destination=destination, travel_days=travel_days, lodging_nights=lodging_nights
            ).model_dump(exclude_none=True)
            for field, unit in [("travel_days", "天"), ("lodging_nights", "晚")]:
                if field not in given:
                    continue
                explicit = explicit_quantities(execution.question_text, unit)
                if not explicit:
                    # The confirmed card may be carried forward, but an unmentioned
                    # field can never acquire a new value just because the model guessed.
                    if given[field] != execution.trip.get(field):
                        given.pop(field)
                elif explicit != {given[field]}:
                    return json.dumps(
                        {"error": f"{field}与用户明确输入不符或存在歧义，请先澄清，不得猜测"},
                        ensure_ascii=False,
                    )
            if "destination" in given and given["destination"] != execution.trip.get("destination"):
                if given["destination"] not in execution.question_text or (
                    not given["destination"].endswith("市")
                    and given["destination"] + "市" in execution.question_text
                ):
                    return json.dumps(
                        {
                            "error": "请保留用户明确使用的目的地名称，不能自行补齐或归一化城市；不明确时先澄清"
                        },
                        ensure_ascii=False,
                    )
            merged = {**execution.trip, **given}
            if (
                merged.get("travel_days") is not None
                and merged.get("lodging_nights") is not None
                and merged["lodging_nights"] >= merged["travel_days"]
            ):
                merged.pop("lodging_nights")
            proposed = TripContext.model_validate(merged).model_dump(exclude_none=True)
        except ValueError:
            return json.dumps(
                {"error": "条件不合法，请询问1至30整数天及少于天数的非负整数晚数"},
                ensure_ascii=False,
            )
        execution.proposal = {
            "trip_context": proposed,
            "context_revision": execution.context_revision,
            "profile_revision": execution.profile["revision"],
        }
        return json.dumps(
            {"status": "needs_confirmation", **execution.proposal}, ensure_ascii=False
        )

    return propose_trip_context


def build_calculate_travel_budget_tool(execution):
    app = execution.app

    @tool
    async def calculate_travel_budget() -> str:
        """按已确认条件和服务端职级调用程序计算预算。不接受城市、单价、身份或金额参数；未确认则只返回待确认条件。"""
        await execution.guard(label="核对预算确认状态与有效规则")
        if execution.expense_proposal is not None:
            return "本轮正在确认其他费用，不能执行差旅预算。"
        if not execution.budget_confirmed or execution.proposal is not None:
            if execution.proposal is None:
                execution.proposal = {
                    "trip_context": execution.trip,
                    "context_revision": execution.context_revision,
                    "profile_revision": execution.profile["revision"],
                }
            return json.dumps(
                {"status": "needs_confirmation", **execution.proposal}, ensure_ascii=False
            )
        if execution.guide_requested and not execution.guide_loaded:
            # A combined budget/guide question spans several topics. This bounded
            # Supplementary lookup shares the run's configured limits and authorization guards.
            found = await execution.search(
                "差旅办理流程 出行前申请批准 出行与返回后 保存行程费用凭证 提交报销材料人工审核",
                source="guide",
            )
            execution.guide_loaded = True
            for item in found.get("sources", []):
                if GUIDE_HEADING_PATTERN.search(item["anchor"].get("heading", "")):
                    execution.guide_sources[item["chunk_id"]] = item["content"]
        async with app.state.sessions() as db:
            run = await db.get(AgentRun, execution.run_id)
            user = await db.get(User, run.actor_id)
            conv = await db.get(Conversation, run.conversation_id)
            result, evidence = await fees.prepare(db, app.state.settings, user, conv)
        execution.estimate = result
        execution.seen.update(evidence)
        await execution.guard()
        return json.dumps(result, ensure_ascii=False)

    return calculate_travel_budget
