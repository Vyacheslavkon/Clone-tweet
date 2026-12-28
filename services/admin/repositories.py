from datetime import datetime
from typing import Sequence

from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from core.models import UserBot, UsageCounter, Payment
from core.models.billing import RefundRequest, PaymentEvent
from core.models.enums import RefundStatus
from core.config import MAX_EVENT_ATTEMPTS

from services.admin.utils import INT32, INT64, QuotaLine, UserCard, RefundView, RetryResult
from services.billing.repositories import get_active_subscription, had_trial, refund_eligibility, log_admin_action, \
    process_event
from services.billing.utils import utcnow, period_key, parse_limit, QUOTA_METRICS


async def find_users(session: AsyncSession, query: str, limit: int = 5) -> list[UserBot]:
    """tg_id (число), #id (внутренний), @username. Только точные совпадения."""
    q = query.strip()
    if not q:
        return []
    stmt = select(UserBot)
    if q.startswith("#") and q[1:].isdigit():
        n = int(q[1:])
        if n > INT32:                      # иначе DataError на int4
            return []
        stmt = stmt.where(UserBot.id == n)
    elif q.isdigit():
        n = int(q)
        if n > INT64:
            return []
        stmt = stmt.where(UserBot.tg_id == n)
    else:
        stmt = stmt.where(func.lower(UserBot.username) == q.lstrip("@").lower())
    return list((await session.scalars(stmt.limit(limit))).all())



async def get_user_card(session: AsyncSession, user_id: int,
                        now: datetime | None = None) -> UserCard | None:
    now = now or utcnow()
    user = await session.get(UserBot, user_id)
    if user is None:
        return None

    sub = await get_active_subscription(session, user_id, now)
    quotas: list[QuotaLine] = []
    if sub is not None:
        rows = await session.execute(
            select(UsageCounter.metric, UsageCounter.used).where(
                UsageCounter.user_id == user_id, UsageCounter.period_key == period_key(now)))
        used = dict(rows.all())
        quotas = [QuotaLine(m, used.get(m, 0), parse_limit(sub.plan.features, m))
                  for m in QUOTA_METRICS]

    payments = list((await session.scalars(
        select(Payment).where(Payment.user_id == user_id)
        .order_by(Payment.created_at.desc()).limit(5))).all())
    pending = await session.scalar(
        select(func.count()).select_from(RefundRequest).where(
            RefundRequest.user_id == user_id, RefundRequest.status == RefundStatus.PENDING)) or 0

    return UserCard(user, sub, quotas, payments, await had_trial(session, user_id), pending)


async def set_user_blocked(session: AsyncSession, admin_tg_id: int, user_id: int,
                           blocked: bool, reason: str | None = None) -> bool:
    """True, если состояние изменилось. Действие и запись в журнале атомарны. Коммитит вызывающий."""
    user = await session.scalar(select(UserBot).where(UserBot.id == user_id).with_for_update())
    if user is None or user.is_blocked == blocked:
        return False
    user.is_blocked = blocked
    user.blocked_reason = reason if blocked else None
    user.blocked_at = utcnow() if blocked else None
    await log_admin_action(session, admin_tg_id, "user_block" if blocked else "user_unblock",
                           user, reason=reason)
    return True


async def get_refund_view(session: AsyncSession, request_id: int,
                          now: datetime | None = None) -> RefundView | None:
    req = await session.get(RefundRequest, request_id)
    if req is None:
        return None
    payment = await session.get(Payment, req.payment_id)
    user = await session.get(UserBot, req.user_id)
    return RefundView(req, payment, user, await refund_eligibility(session, payment, now))


async def list_refunds(session: AsyncSession, statuses: Sequence[RefundStatus],
                       limit: int = 10, newest_first: bool = False) -> list[RefundRequest]:
    order = RefundRequest.created_at.desc() if newest_first else RefundRequest.created_at
    return list((await session.scalars(
        select(RefundRequest).where(RefundRequest.status.in_(statuses))
        .order_by(order).limit(limit))).all())


async def list_open_refunds(session: AsyncSession, limit: int = 10) -> list[RefundRequest]:
    return await list_refunds(session, [RefundStatus.PENDING, RefundStatus.PROCESSING], limit)

# async def list_open_refunds(session: AsyncSession, limit: int = 10) -> list[RefundRequest]:
#     return list((await session.scalars(
#         select(RefundRequest)
#         .where(RefundRequest.status.in_([RefundStatus.PENDING, RefundStatus.PROCESSING]))
#         .order_by(RefundRequest.created_at).limit(limit))).all())


async def list_stuck_events(session: AsyncSession, limit: int = 10) -> list[PaymentEvent]:
    return list((await session.scalars(
        select(PaymentEvent).where(PaymentEvent.processed_at.is_(None),
                                   PaymentEvent.attempts >= MAX_EVENT_ATTEMPTS)
        .order_by(PaymentEvent.received_at).limit(limit))).all())


async def retry_event(session: AsyncSession, admin_tg_id: int, event_id: int) -> RetryResult:
    """Ручная повторная обработка (после исправления причины). Коммитит сама."""
    ev = await session.scalar(
        select(PaymentEvent).where(PaymentEvent.id == event_id).with_for_update())
    if ev is None:
        return RetryResult.NOT_FOUND
    if ev.processed_at is not None:
        await session.rollback()
        return RetryResult.ALREADY_PROCESSED
    try:
        async with session.begin_nested():
            await process_event(session, ev)
    except Exception as exc:  # noqa: PIE786 - причина попадает в last_error и в журнал
        ev.attempts += 1
        ev.last_error = str(exc)[:500]
        await log_admin_action(session, admin_tg_id, "event_retry_failed",
                               external_id=ev.external_id, error=str(exc)[:200])
        await session.commit()
        return RetryResult.FAILED
    await log_admin_action(session, admin_tg_id, "event_retry_ok", external_id=ev.external_id)
    await session.commit()
    return RetryResult.APPLIED