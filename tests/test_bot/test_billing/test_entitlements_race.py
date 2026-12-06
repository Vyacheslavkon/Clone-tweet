import asyncio
from sqlalchemy import select
from datetime import timedelta

from core.models.billing import UsageCounter
from services.billing.utils import (
    DenyReason, GrantResult, period_key, utcnow,
)
from services.billing.repositories import grant_trial
from tests.test_bot.test_billing.conftest import  _get_or_create_plan, _consume_once
from core.models.billing import PlanCode



async def test_parallel_consume_never_exceeds_limit(real_factory, pro_subscription):
    """Лимит 5, 15 параллельных запросов: ровно 5 успехов и счётчик 5."""
    results = await asyncio.gather(
        *[_consume_once(real_factory, pro_subscription) for _ in range(15)]
    )

    allowed = [r for r in results if r.allowed]
    denied = [r for r in results if not r.allowed]
    assert len(allowed) == 5
    assert len(denied) == 10
    assert all(r.reason == DenyReason.QUOTA_EXCEEDED for r in denied)

    async with real_factory() as s:
        used = await s.scalar(select(UsageCounter.used).where(
            UsageCounter.user_id == pro_subscription,
            UsageCounter.period_key == period_key(utcnow()),
            UsageCounter.metric == "voice",
        ))
    assert used == 5


async def test_parallel_first_insert_creates_single_row(real_factory, pro_subscription):
    """Гонка за самую первую запись периода не создаёт дублей."""
    await asyncio.gather(*[_consume_once(real_factory, pro_subscription) for _ in range(5)])

    async with real_factory() as s:
        rows = (await s.execute(select(UsageCounter).where(
            UsageCounter.user_id == pro_subscription, UsageCounter.metric == "voice"
        ))).scalars().all()
    assert len(rows) == 1 and rows[0].used == 5


async def test_parallel_trial_grant_only_once(real_factory, committed_user):

    await _get_or_create_plan(real_factory, PlanCode.TRIAL, {"voice_monthly": 3}, days=7)

    async def grant():
        async with real_factory() as s:
            result = await grant_trial(s, committed_user)
            await s.commit()
            return result

    results = await asyncio.gather(*[grant() for _ in range(6)])

    assert results.count(GrantResult.GRANTED) == 1
    assert set(results) - {GrantResult.GRANTED} <= {GrantResult.HAS_ACTIVE, GrantResult.ALREADY_USED}


async def test_trial_cannot_be_granted_twice_after_expiry(real_factory, committed_user):

    await _get_or_create_plan(real_factory, PlanCode.TRIAL, {"voice_monthly": 3}, days=7)

    async with real_factory() as s:
        assert await grant_trial(s, committed_user) == GrantResult.GRANTED
        await s.commit()

    later = utcnow() + timedelta(days=8)               # пробный истёк
    async with real_factory() as s:
        assert await grant_trial(s, committed_user, now=later) == GrantResult.ALREADY_USED