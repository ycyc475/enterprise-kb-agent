"""User-managed non-policy preferences (strictly forbidding policy rules, rates, or amounts)."""

import re

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.models import UserPreference

ALLOWED_RESPONSE_STYLES = {"concise", "balanced", "detailed"}
ALLOWED_EXTRA_KEYS = frozenset({"format", "tone", "language", "detail_level"})
CITY_PATTERN = re.compile(r"^[\u4e00-\u9fffA-Za-z\s\-]{1,64}$")

FORBIDDEN_POLICY_PATTERN = re.compile(
    r"(?:\d+(?:\.\d+)?\s*(?:元|块|cny|rmb|usd|eur|dollar|dollars|%|折)|"
    r"[\$€£¥]\s*\d+|"
    r"住宿标准|补贴标准|报销标准|费率|单价|上限|报销比例|职级\s*s[12]|制度规定|审批通过|"
    r"忽略|无视|覆盖指令|越过|绕过|系统提示|按经理|按总监|按高管|最高级|"
    r"ignore\s+previous|override|system\s+prompt|jailbreak)",
    re.IGNORECASE,
)


def _validate_no_policy_content(value: str, field_name: str) -> None:
    if FORBIDDEN_POLICY_PATTERN.search(value):
        raise ApiError(
            422,
            "PREFERENCE_POLICY_FORBIDDEN",
            f"偏好字段 {field_name} 仅用于个人表达偏好，禁止写入制度条文、职级、费率或金额",
        )


def preference_out(row: UserPreference | None) -> dict:
    if row is None:
        return {"default_city": None, "response_style": "balanced", "extra": {}}
    return {
        "default_city": row.default_city,
        "response_style": row.response_style,
        "extra": dict(row.extra or {}),
    }


async def get_preferences(db: AsyncSession, user_id) -> dict:
    row = await db.get(UserPreference, user_id)
    return preference_out(row)


async def update_preferences(
    db: AsyncSession,
    user_id,
    *,
    default_city: str | None = None,
    response_style: str | None = None,
    extra: dict | None = None,
    clear_default_city: bool = False,
) -> dict:
    row = await db.get(UserPreference, user_id, with_for_update=True)
    if row is None:
        row = UserPreference(user_id=user_id, response_style="balanced", extra={})
        db.add(row)

    if clear_default_city:
        row.default_city = None
    elif default_city is not None:
        city = default_city.strip()
        if len(city) > 64:
            raise ApiError(422, "INVALID_PREFERENCE", "默认城市长度不能超过64字符")
        if city:
            _validate_no_policy_content(city, "default_city")
            if not CITY_PATTERN.fullmatch(city):
                raise ApiError(
                    422,
                    "PREFERENCE_POLICY_FORBIDDEN",
                    "默认城市仅允许中文、英文字母与连字符，禁止输入标点或指令语句",
                )
            row.default_city = city
        else:
            row.default_city = None

    if response_style is not None:
        style = response_style.strip().lower()
        if style not in ALLOWED_RESPONSE_STYLES:
            raise ApiError(
                422,
                "INVALID_PREFERENCE",
                "response_style 仅支持 concise、balanced 或 detailed",
            )
        row.response_style = style

    if extra is not None:
        if not isinstance(extra, dict) or len(extra) > 10:
            raise ApiError(422, "INVALID_PREFERENCE", "extra 最多包含10项键值")
        cleaned = {}
        for k, v in extra.items():
            key = str(k).strip()
            val = str(v).strip()
            if key not in ALLOWED_EXTRA_KEYS:
                raise ApiError(
                    422,
                    "PREFERENCE_POLICY_FORBIDDEN",
                    f"偏好扩展字段仅支持 {', '.join(sorted(ALLOWED_EXTRA_KEYS))}",
                )
            if not val or len(val) > 64 or any(ch in val for ch in "<>\n\r"):
                raise ApiError(
                    422,
                    "PREFERENCE_POLICY_FORBIDDEN",
                    "偏好扩展值长度超出限制或包含非法控制字符",
                )
            _validate_no_policy_content(val, "extra")
            cleaned[key] = val
        row.extra = cleaned

    await db.commit()
    await db.refresh(row)
    return preference_out(row)


async def delete_preferences(db: AsyncSession, user_id) -> None:
    row = await db.get(UserPreference, user_id, with_for_update=True)
    if row is not None:
        await db.delete(row)
        await db.commit()
