"""Centralized rule patterns and deterministic text/quantity helpers for the chat agent."""

import re

GUIDE_REQUEST_PATTERN = re.compile(r"指南|流程|办理|报销材料|步骤")
GUIDE_HEADING_PATTERN = re.compile(r"出行前|出行与返回|返回后")
SELF_CLAIMED_GRADE_PATTERN = re.compile(r"我(?:是|的职级(?:是|为))\s*S[12]", re.IGNORECASE)

EXPENSE_KIND_MARKERS = {
    "office": r"办公|采购|用品",
    "training": r"培训",
    "hospitality": r"招待|接待",
}

EXPENSE_AMOUNT_PATTERN = re.compile(
    r"(?:实际(?:申请金额|金额|支出|费用|花费)?|申请金额|申请报销金额|总价|合计花费|报价|花了|培训费|招待费|采购费用)\s*(?:是|为|共|约|：|:)?\s*(\d+(?:\.\d{1,2})?)\s*元"
)


def explicit_quantities(question, unit):
    """A model suggestion must be grounded in a literal integer-day/night expression."""
    digits = {c: i for i, c in enumerate("零一二三四五六七八九")}
    digits.update({"两": 2, "〇": 0})
    values = set()
    for match in re.finditer(
        rf"(?<![\d.负\-至到])([0-9]{{1,3}}|[零〇一二两三四五六七八九十]{{1,3}})\s*(?:个)?{unit}(?!半)",
        question,
    ):
        value = match[1]
        if value.isdecimal():
            values.add(int(value))
        elif "十" in value:
            parts = value.split("十")
            if len(parts) == 2 and all(len(p) <= 1 and (not p or p in digits) for p in parts):
                values.add((digits.get(parts[0], 1) * 10) + digits.get(parts[1], 0))
        elif len(value) == 1:
            values.add(digits[value])
    return values


def display_answer(content, identifiers, references=None):
    content = re.sub(r"[\[［]\s*\d{1,2}(?:\s*[,，、]\s*\d{1,2})*\s*[\]］]", "", content)
    for identifier in sorted(identifiers, key=len, reverse=True):
        pattern = re.escape(identifier)
        if re.fullmatch(r"E\d+", identifier, flags=re.IGNORECASE):
            pattern = (
                rf"(?:[\[［]\s*{pattern}\s*[\]］]|(?<![a-zA-Z0-9_]){pattern}(?![a-zA-Z0-9_]))"
            )
        content = re.sub(
            pattern, (references or {}).get(identifier.upper(), ""), content, flags=re.IGNORECASE
        )
    content = re.sub(r"chunk_id\s*[:：]?\s*`*\s*`*", "原文引用", content, flags=re.IGNORECASE)
    content = re.sub(r"[\[［][\s,，、]*[\]］]|`{2,}", "", content)
    content = re.sub(r"(?:依据|来源)见[^\n。]*原文引用[^\n。]*。?", "依据见下方原文引用。", content)
    return re.sub(r"[（(]\s*[）)]", "", content)
