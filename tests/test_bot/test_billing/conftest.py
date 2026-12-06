import asyncio
import os
import uuid
import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from core.models.billing import Plan, PlanCode, Subscription, SubscriptionStatus
from core.models.user import UserBot
from datetime import timedelta, datetime, timezone
from services.billing.utils import utcnow
from services.billing.repositories import consume_quota

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
if TEST_DATABASE_URL is None:
    raise ValueError("TEST_DATABASE_URL is not set in environment variables")

async def _consume_once(factory, user_id: int):
    async with factory() as s:
        decision = await consume_quota(s, user_id, "voice")
        await s.commit()
        return decision


@pytest.fixture
async def real_factory():
    engine = create_async_engine(TEST_DATABASE_URL, pool_size=20, max_overflow=0)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _get_or_create_plan(factory, code: PlanCode, features: dict, days: int = 7) -> int:
    async with factory() as s:
        plan = await s.scalar(select(Plan).where(Plan.code == code))
        if plan is None:
            plan = Plan(code=code, name=code.value, duration_days=days, features=features)
            s.add(plan)
            await s.commit()
        else:
            plan.features = features
            await s.commit()
        return plan.id


@pytest.fixture
async def committed_user(real_factory):
    """Пользователь с реальным коммитом и очисткой после теста."""
    async with real_factory() as s:
        user = UserBot(tg_id=uuid.uuid4().int % 10**12, first_name="race")
        s.add(user)
        await s.commit()
        user_id = user.id
    yield user_id
    async with real_factory() as s:
        await s.execute(delete(UserBot).where(UserBot.id == user_id))   # каскадом чистит подписки и счётчики
        await s.commit()


@pytest.fixture
async def pro_subscription(real_factory, committed_user):
    plan_id = await _get_or_create_plan(
        real_factory, PlanCode.PRO, {"voice_monthly": 5, "ai_analysis_monthly": -1, "charts": True}, days=30
    )

    async with real_factory() as s:
        s.add(Subscription(
            user_id=committed_user, plan_id=plan_id, status=SubscriptionStatus.ACTIVE,
            starts_at=utcnow(), expires_at=utcnow() + timedelta(days=30),
        ))
        await s.commit()
    return committed_user


@pytest.fixture
async def make_sub(test_session):
    async def _create_sub(
        user_id: int,
        expires_in: timedelta = timedelta(days=30),
        status: str = "active",
        features: dict | list | None = None,
    ):
        # 1. Создаём тариф с уникальным кодом/именем, чтобы не ловить конфликты
        plan = Plan(  # <-- замени на название твоей модели тарифа
            #code=f"plan_{uuid.uuid4().hex[:8]}",
            code=PlanCode.PRO,
            name="Test Plan",
            features=features if features is not None else {"voice": 100},
            currency="XTR",
            duration_days=40,
        )
        test_session.add(plan)
        await test_session.flush()  # получаем plan.id без коммита всей транзакции

        # 2. Создаём подписку с расчётом даты окончания
        now = datetime.now(timezone.utc)
        sub = Subscription(  # <-- замени на название твоей модели подписки
            user_id=user_id,
            plan_id=plan.id,
            status=status,
            starts_at=now - timedelta(days=1),
            expires_at=now + expires_in,  # если expires_in отрицательный, дата окажется в прошлом
        )
        test_session.add(sub)
        await test_session.flush()
        return sub

    return _create_sub