from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from enum import Enum
from typing import Any, cast # import for mypy

from loguru import logger
from redis import RedisError
from sqlalchemy.engine import CursorResult  # import for mypy
from sqlalchemy import exists, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from core.db_worker import get_isolated_session
from core.models.billing import (
    Plan, PlanCode, Subscription, SubscriptionStatus, UsageCounter, PaymentProvider, Payment, PaymentEvent,
)
from core.models.enums import PaymentStatus
from core.models.user import UserBot
from services.analysis_cache import get_worker_cache_service
from services.billing.idempotency import claim_once, release_claim
from services.billing.utils import parse_payload

from services.billing.utils import (utcnow, AccessDecision, DenyReason,
                                    _parse_limit, UNLIMITED, period_key, GrantResult)




async def get_active_subscription(
    session: AsyncSession, user_id: int, now: datetime | None = None
) -> Subscription | None:
    """Доступ определяется по expires_at, а не только по статусу."""
    now = now or utcnow()
    stmt = (
        select(Subscription)
        .options(joinedload(Subscription.plan))      # lazy="raise": грузим явно
        .where(
            Subscription.user_id == user_id,
            Subscription.status == SubscriptionStatus.ACTIVE,
            Subscription.expires_at > now,
        )
        .order_by(Subscription.expires_at.desc())
        .limit(1)
    )
    return (await session.execute(stmt)).scalars().first()


async def expire_overdue(session: AsyncSession, user_id: int, now: datetime | None = None) -> int:
    """Закрывает просроченные active-подписки, иначе они блокируют
    частичный уникальный индекс при выдаче новой."""
    now = now or utcnow()
    res = cast(CursorResult[Any], await session.execute(
        update(Subscription)
        .where(
            Subscription.user_id == user_id,
            Subscription.status == SubscriptionStatus.ACTIVE,
            Subscription.expires_at <= now,
        )
        .values(status=SubscriptionStatus.EXPIRED)
    ))
    return res.rowcount or 0


# async def has_feature(session: AsyncSession, user_id: int, feature: str) -> AccessDecision:
#     """Флаговые функции без квоты, например 'charts'."""
#     sub = await get_active_subscription(session, user_id)
#     if sub is None:
#         return AccessDecision(False, DenyReason.NO_SUBSCRIPTION)
#     if sub.plan.features.get(feature) is True:
#         return AccessDecision(True)
#     return AccessDecision(False, DenyReason.FEATURE_NOT_IN_PLAN)


async def has_access(
    session: AsyncSession, user_id: int, metric: str, now: datetime | None = None
) -> AccessDecision:
    """Только проверка, без списания (для фильтров и показа кнопок)."""
    now = now or utcnow()
    sub = await get_active_subscription(session, user_id, now)
    if sub is None:
        return AccessDecision(False, DenyReason.NO_SUBSCRIPTION)

    limit = _parse_limit(sub.plan.features, metric)
    if limit is None:
        return AccessDecision(False, DenyReason.FEATURE_NOT_IN_PLAN)
    if limit == UNLIMITED:
        return AccessDecision(True)

    used = await session.scalar(
        select(UsageCounter.used).where(
            UsageCounter.user_id == user_id,
            UsageCounter.period_key == period_key(now),
            UsageCounter.metric == metric,
        )
    ) or 0
    if used >= limit:
        return AccessDecision(False, DenyReason.QUOTA_EXCEEDED, limit, used)
    return AccessDecision(True, None, limit, used)


async def _upsert_increment(
    session: AsyncSession, user_id: int, metric: str, period: str, limit: int | None
) -> int | None:
    """Один атомарный оператор: первая запись периода создаётся, последующие
    увеличивают счётчик только пока used < limit. Возвращает новое значение
    или None, если лимит исчерпан."""
    stmt = (
        pg_insert(UsageCounter)
        .values(user_id=user_id, period_key=period, metric=metric, used=1)
        .on_conflict_do_update(
            constraint="uq_usage_user_period_metric",
            set_={"used": UsageCounter.used + 1, "updated_at": func.now()},
            where=(UsageCounter.used < limit) if limit is not None else None,
        )
        .returning(UsageCounter.used)
    )

    return (await session.execute(stmt)).scalar_one_or_none()


async def consume_quota(
    session: AsyncSession, user_id: int, metric: str, now: datetime | None = None
) -> AccessDecision:
    """Проверяет доступ и списывает единицу квоты за один шаг.

    Транзакцию НЕ коммитит: вызывающий код коммитит сразу после вызова.
    До коммита строка счётчика заблокирована, и параллельные запросы того же
    пользователя ждут, поэтому не держите транзакцию открытой на время AI-вызова.
    """
    now = now or utcnow()
    sub = await get_active_subscription(session, user_id, now)
    if sub is None:
        return AccessDecision(False, DenyReason.NO_SUBSCRIPTION)

    limit = _parse_limit(sub.plan.features, metric)
    if limit is None:
        return AccessDecision(False, DenyReason.FEATURE_NOT_IN_PLAN)

    effective_limit = None if limit == UNLIMITED else limit
    used = await _upsert_increment(session, user_id, metric, period_key(now), effective_limit)
    if used is None:
        return AccessDecision(False, DenyReason.QUOTA_EXCEEDED, limit, limit)
    return AccessDecision(True, None, effective_limit, used)


async def refund_quota(
    session: AsyncSession, user_id: int, metric: str, now: datetime | None = None
) -> None:
    """Возврат единицы при окончательном сбое по нашей/провайдерской вине.
    Не уходит ниже нуля."""
    await session.execute(
        update(UsageCounter)
        .where(
            UsageCounter.user_id == user_id,
            UsageCounter.period_key == period_key(now or utcnow()),
            UsageCounter.metric == metric,
        )
        .values(used=func.greatest(UsageCounter.used - 1, 0), updated_at=func.now())
    )


async def grant_trial(
    session: AsyncSession, user_id: int, now: datetime | None = None
) -> GrantResult:
    """Пробный период один раз на пользователя.

    Параллельные вызовы сериализуются блокировкой строки пользователя, поэтому
    проверка истории и вставка не могут пройти одновременно. Частичный уникальный
    индекс остаётся второй линией защиты.
    """
    now = now or utcnow()

    # блокировка на время транзакции
    await session.execute(
        select(UserBot.id).where(UserBot.id == user_id).with_for_update()
    )

    await expire_overdue(session, user_id, now)

    if await get_active_subscription(session, user_id, now) is not None:
        return GrantResult.HAS_ACTIVE

    had_trial = await session.scalar(
        select(
            exists().where(
                Subscription.user_id == user_id,
                Subscription.plan_id == Plan.id,
                Plan.code == PlanCode.TRIAL,
            )
        )
    )
    if had_trial:
        return GrantResult.ALREADY_USED

    plan = await session.scalar(
        select(Plan).where(Plan.code == PlanCode.TRIAL, Plan.is_active.is_(True))
    )
    if plan is None:
        return GrantResult.PLAN_MISSING

    try:
        async with session.begin_nested():          # savepoint: IntegrityError не ломает всю транзакцию
            session.add(Subscription(
                user_id=user_id,
                plan_id=plan.id,
                status=SubscriptionStatus.ACTIVE,
                starts_at=now,
                expires_at=now + timedelta(days=plan.duration_days),
            ))
    except IntegrityError:
        return GrantResult.HAS_ACTIVE
    return GrantResult.GRANTED


async def apply_payment(
    session: AsyncSession,
    *,
    provider: PaymentProvider,
    external_id: str,
    user_id: int,
    plan: Plan,
    amount: Decimal,
    currency: str,
    raw: dict,
) -> bool:
    """Идемпотентно фиксирует успешный платёж и продлевает подписку.

    True  — платёж обработан сейчас.
    False — уже обрабатывался (повторный вебхук): ничего не делаем.
    Коммитит вызывающий код.
    """
    # Строка создаётся сразу как succeeded. Если платёж был заведён заранее как
    # pending (Stripe/YooKassa), он переводится в succeeded. Уже succeeded,
    # refunded или failed не трогаем, и RETURNING вернёт пусто.
    stmt = (
        pg_insert(Payment)
        .values(
            user_id=user_id, provider=provider, external_payment_id=external_id,
            amount=amount, currency=currency,
            status=PaymentStatus.SUCCEEDED, raw_payload=raw,
        )
        .on_conflict_do_update(
            constraint="uq_payments_provider_ext_id",
            set_={"status": PaymentStatus.SUCCEEDED, "raw_payload": raw},
            where=(Payment.status == PaymentStatus.PENDING),
        )
        .returning(Payment.id)
    )
    payment_id = (await session.execute(stmt)).scalar_one_or_none()
    if payment_id is None:
        return False

    sub = await _grant_period(session, user_id, plan)
    await session.execute(
        update(Payment).where(Payment.id == payment_id).values(subscription_id=sub.id)
    )
    return True


async def _grant_period(session: AsyncSession, user_id: int, plan: Plan) -> Subscription:
    now = utcnow()
    # блокировка пользователя: два платежа подряд не создадут две активные подписки
    await session.execute(select(UserBot.id).where(UserBot.id == user_id).with_for_update())
    await expire_overdue(session, user_id, now)

    current = await get_active_subscription(session, user_id, now)
    duration = timedelta(days=plan.duration_days)

    if current is not None and current.plan_id == plan.id:
        # продление: добавляем период к концу текущего, оплаченные дни не пропадают
        current.expires_at = current.expires_at + duration
        return current

    if current is not None:
        # другой тариф (например, был trial): закрываем его и начинаем платный сразу
        current.status = SubscriptionStatus.CANCELED
        current.canceled_at = now
        await session.flush()

    sub = Subscription(
        user_id=user_id, plan_id=plan.id, status=SubscriptionStatus.ACTIVE,
        starts_at=now, expires_at=now + duration,
    )
    session.add(sub)
    await session.flush()
    return sub


async def apply_refund(session: AsyncSession, provider: PaymentProvider, external_id: str) -> bool:
    """Помечает платёж возвращённым и закрывает связанную подписку."""
    payment = await session.scalar(
        select(Payment)
        .where(Payment.provider == provider, Payment.external_payment_id == external_id)
        .with_for_update()
    )
    if payment is None or payment.status == PaymentStatus.REFUNDED:
        return False
    payment.status = PaymentStatus.REFUNDED
    if payment.subscription_id:
        await session.execute(
            update(Subscription)
            .where(Subscription.id == payment.subscription_id,
                   Subscription.status == SubscriptionStatus.ACTIVE)
            .values(status=SubscriptionStatus.REFUNDED, canceled_at=utcnow())
        )
    return True


async def refund_unused_quota(user_id: int, metric: str, task_id: str) -> None:
    cache = get_worker_cache_service()
    key = f"refund:{task_id}"
    try:
        if not await claim_once(cache.client, key):
            return
    except RedisError as e:
        logger.error("Refund skipped, Redis down: {e}", e=e)
        return

    session = get_isolated_session()
    try:
        await refund_quota(session, user_id, metric)
        await session.commit()
    except SQLAlchemyError:
        logger.exception("Quota refund failed user_id={u} task={t}", u=user_id, t=task_id)
        try:
            await session.rollback()
            await release_claim(cache.client, key)
        except (SQLAlchemyError, RedisError) as e:
            logger.error("Cleanup after failed refund also failed: {e}", e=e)
    finally:
        await session.close()


async def store_event(session_maker, provider, external_id: str, payload: dict) -> None:
    async with session_maker() as s:
        await s.execute(
            pg_insert(PaymentEvent)
            .values(provider=provider, external_id=external_id, payload=payload)
            .on_conflict_do_nothing(constraint="uq_payment_events_ext")
        )
        await s.commit()


async def process_event(session: AsyncSession, event: PaymentEvent) -> None:
    plan_code, user_id = parse_payload(event.payload["invoice_payload"])
    plan = await session.scalar(select(Plan).where(Plan.code == PlanCode(plan_code)))
    if plan is None:
        raise ValueError(f"unknown plan {plan_code}")
    res = await apply_payment(
        session, provider=event.provider, external_id=event.external_id,
        user_id=user_id, plan=plan,
        amount=Decimal(event.payload["total_amount"]), currency=event.payload["currency"],
        raw=event.payload,
    )
    logger.info(f"Payment of user{user_id}: {res}")
    event.processed_at = utcnow()



async def reconcile_events(session_maker, limit: int = 50) -> int:
    done = 0
    async with session_maker() as s:
        events = (await s.execute(
            select(PaymentEvent)
            .where(PaymentEvent.processed_at.is_(None),
                   PaymentEvent.received_at < utcnow() - timedelta(minutes=2),
                   PaymentEvent.attempts < 10)
            .with_for_update(skip_locked=True).limit(limit)
        )).scalars().all()
        for ev in events:
            ev.attempts += 1
            try:
                async with s.begin_nested():
                    await process_event(s, ev)
                done += 1
            except Exception as exc:  # noqa: PIE786 - фиксируем причину, продолжаем остальные
                ev.last_error = str(exc)[:500]
                logger.error("Payment event {id} failed: {e}", id=ev.id, e=exc)
        await s.commit()
    return done


async def alert_stuck_events(session_maker, bot, admin_id: int) -> int:
    async with session_maker() as s:
        stuck = (await s.execute(
            select(PaymentEvent).where(
                PaymentEvent.processed_at.is_(None),
                PaymentEvent.attempts >= 10,
                PaymentEvent.alerted_at.is_(None),     # новая колонка: не слать повторно
            )
        )).scalars().all()
        for ev in stuck:
            await bot.send_message(
                admin_id,
                f"⚠️ Payment needs manual action\n"
                f"provider={ev.provider.value} id={ev.external_id}\n"
                f"error={ev.last_error}",
            )
            ev.alerted_at = utcnow()
        await s.commit()
        return len(stuck)