from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Callable

QUOTA_METRICS: dict[str, str] = {
    "voice": "voice_limit",
    "weekly_report": "weekly_reports_limit",
    "monthly_report": "monthly_reports_limit",
}

UNLIMITED = -1

REFUND_WINDOW_DAYS = 3
REFUND_MAX_USED_RATIO = 0.10

class DenyReason(str, Enum):
    NO_SUBSCRIPTION = "no_subscription"
    FEATURE_NOT_IN_PLAN = "feature_not_in_plan"
    QUOTA_EXCEEDED = "quota_exceeded"


class GrantResult(str, Enum):
    GRANTED = "granted"
    ALREADY_USED = "already_used"        # пробный период уже был
    HAS_ACTIVE = "has_active"            # есть действующая подписка
    PLAN_MISSING = "plan_missing"


@dataclass(frozen=True)
class AccessDecision:
    allowed: bool
    reason: DenyReason | None = None
    limit: int | None = None             # None = без лимита или не применимо
    used: int | None = None



def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def make_payload(plan_code: str, user_id: int) -> str:
    return f"plan:{plan_code}:user:{user_id}"


def period_key(now: datetime) -> str:
    """Единственное место, где задаётся формат периода: календарный месяц по UTC."""
    return now.astimezone(timezone.utc).strftime("%Y-%m")


# def _parse_limit(features: dict, metric: str) -> int | None:
#     """None = метрики нет в тарифе, UNLIMITED = без ограничений, иначе лимит."""
#     raw = features.get(QUOTA_METRICS[metric])
#     if raw is True:
#         return UNLIMITED
#     if raw is None or raw is False:
#         return None
#     if isinstance(raw, int) and raw != 0:
#         return raw
#     return None

def _parse_limit(features: dict, metric: str) -> int | None:
    raw = features.get(QUOTA_METRICS[metric])
    if not isinstance(raw, int) or isinstance(raw, bool) or raw == 0:
        return None
    return raw


def reason_text(decision: AccessDecision, _: Callable[[str], str] ) -> str:
    assert decision.reason is not None
    text = {
        DenyReason.NO_SUBSCRIPTION: _("This feature needs a subscription."),
        DenyReason.FEATURE_NOT_IN_PLAN: _("Your plan does not include this feature."),
        DenyReason.QUOTA_EXCEEDED: _("Monthly limit reached."),
    }[decision.reason]

    return text


def parse_payload(payload: str) -> tuple[str, int]:
    parts = payload.split(":")
    if len(parts) != 4 or parts[0] != "plan" or parts[2] != "user":
        raise ValueError("bad payload")
    return parts[1], int(parts[3])


