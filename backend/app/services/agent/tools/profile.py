"""Employee profile tool builder."""

import json

from langchain_core.tools import tool


def build_get_employee_profile_tool(execution):
    @tool
    async def get_employee_profile() -> str:
        """读取当前登录者本人由管理员维护的姓名、部门、职级；不接受其他员工ID。"""
        await execution.guard(label="读取本人权威资料")
        return json.dumps(execution.profile, ensure_ascii=False)

    return get_employee_profile
