from __future__ import annotations
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, cast

from loguru import logger
from redis import RedisError
from sqlalchemy.engine import CursorResult
from sqlalchemy import exists, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from core.db_worker import get_isolated_session
from core.models import AdminAudit
from core.models.billing import (
    Plan, PlanCode, Subscription, SubscriptionStatus, UsageCounter, PaymentProvider, Payment, PaymentEvent,
    RefundRequest,
)
from core.models.enums import PaymentStatus, RefundStatus
from core.models.user import UserBot

from services.analysis_cache import get_worker_cache_service
from services.billing.idempotency import claim_once, release_claim
from services.billing.utils import parse_payload, REFUND_WINDOW_DAYS, REFUND_MAX_USED_RATIO, QUOTA_METRICS, \
    PROCESSING_TIMEOUT, Eligibility, RefundFn, RefundGatewayError, CreateResult, DecisionResult, CreateOutcome

from services.billing.utils import (utcnow, AccessDecision, DenyReason,
                                    parse_limit, UNLIMITED, period_key, GrantResult)
from services.metrics import Metrics


async def get_active_subscription(
    session: AsyncSession, user_id: int, now: datetime | None = None
) -> Subscription | None:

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



async def has_access(
    session: AsyncSession, user_id: int, metric: str, now: datetime | None = None
) -> AccessDecision:
    """Только проверка, без списания (для фильтров и показа кнопок)."""
    now = now or utcnow()
    sub = await get_active_subscription(session, user_id, now)
    if sub is None:
        return AccessDecision(False, DenyReason.NO_SUBSCRIPTION)

    limit = parse_limit(sub.plan.features, metric)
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

    limit = parse_limit(sub.plan.features, metric)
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


async def had_trial(session: AsyncSession, user_id: int) -> bool:
    return bool(await session.scalar(select(exists().where(
        Subscription.user_id == user_id,
        Subscription.plan_id == Plan.id,
        Plan.code == PlanCode.TRIAL,
    ))))


async def get_trial_offer(session: AsyncSession, user_id: int) -> Plan | None:
    """Вызывать только после отказа NO_SUBSCRIPTION."""
    if await had_trial(session, user_id):
        return None
    return await session.scalar(
        select(Plan).where(Plan.code == PlanCode.TRIAL, Plan.is_active.is_(True)))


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

    if await  had_trial(session, user_id):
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

    stmt = (
        pg_insert(Payment)
        .values(
            user_id=user_id, provider=provider, external_payment_id=external_id,
            amount=amount, currency=currency,
            status=PaymentStatus.SUCCEEDED, raw_payload=raw,
        )
        .on_conflict_do_update(
            constraint="uq_payments_provider_external_id",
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

    await session.execute(select(UserBot.id).where(UserBot.id == user_id).with_for_update())
    await expire_overdue(session, user_id, now)

    current = await get_active_subscription(session, user_id, now)
    duration = timedelta(days=plan.duration_days)

    if current is not None and current.plan_id == plan.id:

        current.expires_at = current.expires_at + duration
        return current

    if current is not None:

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
    metrics = Metrics(cache.client)
    key = f"refund:{task_id}"
    try:
        if not await claim_once(cache.client, key):
            await metrics.incr("quota_refund", metric=metric, outcome="duplicate")
            return
    except RedisError as e:
        logger.error("Refund skipped, Redis down: {e}", e=e)
        return

    session = get_isolated_session()
    try:
        await refund_quota(session, user_id, metric)
        await session.commit()
        await metrics.incr("quota_refund", metric=metric, outcome="ok")
    except SQLAlchemyError:
        logger.exception("Quota refund failed user_id={u} task={t}", u=user_id, t=task_id)
        await metrics.incr("quota_refund", metric=metric, outcome="db_error")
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


# async def refund_eligibility(session, payment: Payment) -> tuple[bool, str]:
#     if payment.status != PaymentStatus.SUCCEEDED:
#         return False, "not_succeeded"
#     if utcnow() - payment.created_at > timedelta(days=REFUND_WINDOW_DAYS):
#         return False, "window_expired"
#     used = await session.scalar(
#         select(func.coalesce(func.sum(UsageCounter.used), 0))
#         .where(UsageCounter.user_id == payment.user_id, UsageCounter.updated_at >= payment.created_at)
#     )
#     sub = await session.get(Subscription, payment.subscription_id)
#     plan = await session.get(Plan, sub.plan_id)
#     total = sum(v for k, v in plan.features.items() if k.endswith("_limit") and isinstance(v, int) and v > 0)
#     if total and used / total > REFUND_MAX_USED_RATIO:
#         return False, "too_much_used"
#     return True, "ok"

async def refund_eligibility(
    session: AsyncSession, payment: Payment, now: datetime | None = None
) -> Eligibility:
    """Политика: можно ли вернуть. Админ видит результат, но решает сам."""
    now = now or utcnow()
    if payment.provider != PaymentProvider.TELEGRAM_STARS:
        return Eligibility(False, "unsupported_provider")
    if payment.status != PaymentStatus.SUCCEEDED:
        return Eligibility(False, "not_succeeded")
    if now - payment.created_at > timedelta(days=REFUND_WINDOW_DAYS):
        return Eligibility(False, "window_expired")

    sub = await session.get(Subscription, payment.subscription_id) if payment.subscription_id else None
    if sub is None:
        return Eligibility(False, "no_subscription")
    plan = await session.get(Plan, sub.plan_id)

    limits = [lim for m in QUOTA_METRICS
              if (lim := parse_limit(plan.features, m)) is not None and lim > 0]
    total = sum(limits)
    if total:
        # Приближение: счётчики хранятся по периодам и не знают о моменте платежа,
        # поэтому считаем всё, что обновлялось после платежа.
        used = await session.scalar(
            select(func.coalesce(func.sum(UsageCounter.used), 0)).where(
                UsageCounter.user_id == payment.user_id,
                UsageCounter.updated_at >= payment.created_at,
            )
        ) or 0
        if used / total > REFUND_MAX_USED_RATIO:
            return Eligibility(False, "too_much_used")
    return Eligibility(True, "ok")


async def get_sale_plans(session: AsyncSession) -> list[Plan]:
    return list((await session.execute(
        select(Plan).where(Plan.code.in_((PlanCode.PRO,)), Plan.is_active.is_(True), Plan.currency == "XTR")
    )).scalars().all())


async def latest_refundable_payment(session: AsyncSession, user_id: int) -> Payment | None:
    """The most recent successful Stars payment for which no request has been submitted yet."""
    return await session.scalar(
        select(Payment).where(
            Payment.user_id == user_id,
            Payment.provider == PaymentProvider.TELEGRAM_STARS,
            Payment.status == PaymentStatus.SUCCEEDED,
            ~select(RefundRequest.id).where(RefundRequest.payment_id == Payment.id).exists(),
        ).order_by(Payment.created_at.desc()).limit(1)
    )


async def create_refund_request(
    session: AsyncSession, user_id: int, payment_id: int,
    comment: str | None = None, now: datetime | None = None,
) -> CreateOutcome:
    """Не коммитит. Чужой платёж неотличим от несуществующего."""
    payment = await session.get(Payment, payment_id)
    if payment is None or payment.user_id != user_id:
        return CreateOutcome(CreateResult.PAYMENT_NOT_FOUND)
    if await session.scalar(
        select(RefundRequest.id).where(RefundRequest.payment_id == payment_id).limit(1)
    ):
        return CreateOutcome(CreateResult.ALREADY_REQUESTED)

    elig = await refund_eligibility(session, payment, now)
    if not elig.ok:
        return CreateOutcome(CreateResult.NOT_ELIGIBLE, reason=elig.reason)

    req = RefundRequest(
        payment_id=payment_id, user_id=user_id, status=RefundStatus.PENDING,
        eligibility_ok=elig.ok, eligibility_reason=elig.reason,
        user_comment=comment[:500] if comment else None,
    )
    try:
        async with session.begin_nested():       # гонка двух нажатий ловится уникальным индексом
            session.add(req)
    except IntegrityError:
        return CreateOutcome(CreateResult.ALREADY_REQUESTED)
    return CreateOutcome(CreateResult.CREATED, req)


async def log_admin_action(session: AsyncSession, admin_tg_id: int, action: str,
                           target: UserBot | None = None, **details) -> AdminAudit:
    """Не коммитит: запись попадает в ту же транзакцию, что и само действие."""
    entry = AdminAudit(admin_tg_id=admin_tg_id, action=action,
                       target_user_id=target.id if target else None,
                       target_tg_id=target.tg_id if target else None, details=details)
    session.add(entry)
    await session.flush()
    return entry


async def approve_refund(
    session: AsyncSession, admin_tg_id: int, request_id: int,
    refund_fn: RefundFn, now: datetime | None = None,
) -> DecisionResult:
    """Коммитит сам, в три шага (см. описание порядка). Безопасно повторять.

    Если вернулось исключение БД на шаге 3, заявка осталась PROCESSING:
    вызывающий делает rollback() и предлагает повторить через PROCESSING_TIMEOUT.
    """
    now = now or utcnow()

    # step 1
    req = await session.scalar(
        select(RefundRequest).where(RefundRequest.id == request_id).with_for_update())
    if req is None:
        return DecisionResult.NOT_FOUND
    if req.status == RefundStatus.PROCESSING:
        if req.decided_at is not None and now - req.decided_at < PROCESSING_TIMEOUT:
            await session.rollback()
            return DecisionResult.BUSY
    elif req.status != RefundStatus.PENDING:
        await session.rollback()
        return DecisionResult.WRONG_STATE

    payment = await session.get(Payment, req.payment_id)
    user = await session.get(UserBot, req.user_id)
    charge_id = payment.external_payment_id
    tg_id = user.tg_id

    req.status = RefundStatus.PROCESSING
    req.decided_by_tg_id = admin_tg_id
    req.decided_at = now
    await log_admin_action(session, admin_tg_id, "refund_start", user,
                           request_id=req.id, payment_id=payment.id, charge_id=charge_id)
    await session.commit()

    # шаг 2: вне транзакции
    try:
        await refund_fn(tg_id, charge_id)
    except RefundGatewayError as exc:
        if not exc.already_refunded:
            req.status = RefundStatus.PENDING
            req.decision_note = f"gateway: {str(exc)[:200]}"
            await log_admin_action(session, admin_tg_id, "refund_gateway_failed", user,
                                   request_id=req.id, error=str(exc)[:200])
            await session.commit()
            return DecisionResult.GATEWAY_FAILED
        logger.warning("Refund {id}: provider says already refunded, finalizing", id=req.id)

    # шаг 3
    await apply_refund(session, payment.provider, charge_id)      # False = уже применён: это нормально
    req.status = RefundStatus.APPROVED
    req.decided_at = utcnow()
    req.decision_note = None
    await log_admin_action(session, admin_tg_id, "refund_approved", user,
                           request_id=req.id, payment_id=payment.id, charge_id=charge_id)
    await session.commit()
    return DecisionResult.DONE


async def reject_refund(
    session: AsyncSession, admin_tg_id: int, request_id: int, note: str | None = None,
) -> DecisionResult:
    req = await session.scalar(
        select(RefundRequest).where(RefundRequest.id == request_id).with_for_update())
    if req is None:
        return DecisionResult.NOT_FOUND
    if req.status != RefundStatus.PENDING:
        await session.rollback()
        return DecisionResult.WRONG_STATE
    user = await session.get(UserBot, req.user_id)
    req.status = RefundStatus.REJECTED
    req.decided_by_tg_id = admin_tg_id
    req.decided_at = utcnow()
    req.decision_note = note[:255] if note else None
    await log_admin_action(session, admin_tg_id, "refund_rejected", user, request_id=req.id)
    await session.commit()
    return DecisionResult.DONE



async def reopen_refund(session: AsyncSession, admin_tg_id: int, request_id: int, reason: str) -> DecisionResult:
    """REJECTED -> PENDING. The decision is not erased: the previous data is moved to the log."""
    reason = reason.strip()
    if not reason:
        return DecisionResult.WRONG_STATE
    req = await session.scalar(
        select(RefundRequest).where(RefundRequest.id == request_id).with_for_update())
    if req is None:
        return DecisionResult.NOT_FOUND
    if req.status != RefundStatus.REJECTED:
        await session.commit()
        return DecisionResult.WRONG_STATE
    user = await session.get(UserBot, req.user_id)
    await log_admin_action(session, admin_tg_id, "refund_reopened", user,
                           request_id=req.id, previous_note=req.decision_note,
                           previous_admin=req.decided_by_tg_id, reason=reason[:200])
    req.status = RefundStatus.PENDING
    req.decision_note = f"reopened: {reason[:200]}"
    req.decided_at = None
    await session.commit()
    return DecisionResult.DONE

