from datetime import datetime

from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from core.models import UserBot, UsageCounter, Payment, AdminAudit
from core.models.billing import RefundRequest
from core.models.enums import RefundStatus

from services.admin.utils import INT32, INT64, QuotaLine, UserCard
from services.billing.repositories import get_active_subscription, had_trial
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


async def log_admin_action(session: AsyncSession, admin_tg_id: int, action: str,
                           target: UserBot | None = None, **details) -> AdminAudit:
    """Не коммитит: запись попадает в ту же транзакцию, что и само действие."""
    entry = AdminAudit(admin_tg_id=admin_tg_id, action=action,
                       target_user_id=target.id if target else None,
                       target_tg_id=target.tg_id if target else None, details=details)
    session.add(entry)
    await session.flush()
    return entry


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


