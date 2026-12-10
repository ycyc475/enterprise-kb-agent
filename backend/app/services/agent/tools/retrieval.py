"""Knowledge retrieval tool builder."""

import json

from langchain_core.tools import tool


def build_search_knowledge_tool(execution):
    @tool
    async def search_knowledge(query: str) -> str:
        """在当前用户授权的会话知识库中补充检索。query为中文短查询，最多300字符。"""
        result = await execution.search(query)
        return json.dumps(
            {
                "count": len(result.get("sources", [])),
                "notice": result.get("notice", "原文已加入最新系统证据集"),
            },
            ensure_ascii=False,
        )

    return search_knowledge
