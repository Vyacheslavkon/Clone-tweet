from dataclasses import dataclass
from enum import Enum

from core.models import UserBot, Subscription, Payment
from html import escape

from core.models.billing import RefundRequest
from services.billing.utils import Eligibility

INT32 = 2**31 - 1
INT64 = 2**63 - 1

MAX_EVENT_ATTEMPTS = 10
UNLIMITED = -1

class RetryResult(str, Enum):
    APPLIED = "applied"
    FAILED = "failed"
    NOT_FOUND = "not_found"
    ALREADY_PROCESSED = "already_processed"

@dataclass(frozen=True)
class QuotaLine:
    metric: str
    used: int
    limit: int | None        # None: нет в тарифе, -1: безлимит


@dataclass(frozen=True)
class UserCard:
    user: UserBot
    subscription: Subscription | None
    quotas: list[QuotaLine]
    payments: list[Payment]
    trial_used: bool
    pending_refunds: int



@dataclass(frozen=True)
class RefundView:
    request: RefundRequest
    payment: Payment
    user: UserBot
    eligibility: Eligibility


def _limit_text(limit: int | None) -> str:
    return "not in plan" if limit is None else "∞" if limit == UNLIMITED else str(limit)


def format_card(card: UserCard) -> str:
    """HTML для Telegram. Всё, что ввёл пользователь, экранируется."""
    u = card.user
    status = ("🚫 BLOCKED" + (f": {escape(u.blocked_reason)}" if u.blocked_reason else "")
              if u.is_blocked else "bot blocked by user" if not u.is_active else "ok")
    name = escape(u.first_name) + (f" (@{escape(u.username)})" if u.username else "")
    lines = [
        f"<b>User #{u.id}</b>  tg_id=<code>{u.tg_id}</code>",
        f"Name: {name}",
        f"Lang/TZ/Cur: {escape(u.language_code)} / {escape(u.timezone)} / {escape(u.currency)}",
        f"Registered: {u.created_at:%Y-%m-%d %H:%M}",
        f"Status: {status}",
        "",
    ]
    if card.subscription:
        s = card.subscription
        lines.append(f"<b>Subscription:</b> {escape(s.plan.name)} until {s.expires_at:%Y-%m-%d %H:%M} UTC")
        lines += [f"• {q.metric}: {q.used} / {_limit_text(q.limit)}" for q in card.quotas]
    else:
        lines.append("<b>Subscription:</b> none")
    lines.append(f"Trial used: {'yes' if card.trial_used else 'no'}")
    lines.append(f"Pending refund requests: {card.pending_refunds}")
    lines.append("")
    lines.append("<b>Last payments:</b>" if card.payments else "<b>Payments:</b> none")
    lines += [f"• {p.created_at:%Y-%m-%d} {p.amount} {escape(p.currency)} {p.status} "
              f"<code>{escape(p.external_payment_id)}</code>" for p in card.payments]
    return "\n".join(lines)