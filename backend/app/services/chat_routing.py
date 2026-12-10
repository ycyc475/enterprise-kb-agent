"""Backwards-compatible facade re-exporting L1 routing symbols from ``app.services.routing``."""

from app.services.routing.rules import (
    MODEL,
    PATTERNS,
    SUBJECT,
    WHEN,
    WHICH,
    route_question,
    system_answer,
    topic_for,
)
from app.services.routing.schemas import QuestionRoute

__all__ = [
    "MODEL",
    "PATTERNS",
    "QuestionRoute",
    "SUBJECT",
    "WHEN",
    "WHICH",
    "route_question",
    "system_answer",
    "topic_for",
]
