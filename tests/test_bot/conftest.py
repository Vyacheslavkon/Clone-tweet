import sys
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
import openai
import pytest
from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.redis import RedisStorage
from aiogram.types import CallbackQuery, Chat, Message, TelegramObject, Update, User, ErrorEvent, PreCheckoutQuery, \
    SuccessfulPayment
from aiogram.utils.i18n import I18n, I18nMiddleware
from loguru import logger
from sqlalchemy import select

from core.models.enums import PlanCode, SubscriptionStatus, PaymentProvider, RefundStatus, PaymentStatus
from financial_bot.handlers.adding_data import router_data
from financial_bot.handlers.ai_consultant import ai_router
from financial_bot.handlers.common import router
from financial_bot.handlers.history import history_rout
from financial_bot.handlers.reports import report_rout
from financial_bot.handlers.settings import settings_router
from financial_bot.handlers.transactions import router_tr
from financial_bot.handlers.billing import billing_router
from financial_bot.handlers.admin import admin_router
from financial_bot.middlewares import SessionMiddleware, UserMiddleware, BlockedUserMiddleware
from financial_bot.repositories import (
    add_data_for_user,
    add_transaction,
    create_user,
)
from financial_bot.schemas import AddData, CreateUser, Plan
from services.analysis_cache import FinancialCacheService
from services.billing.repositories import apply_payment, create_refund_request
from services.celery_app import app as celery_app
from services.client import AIService, Backend, ai_service
from services.metrics import Metrics
from services.schemas import (
    MonthlyAnalysisResponse,
    ReceiptAnalysisSchema,
    ReceiptItemSchema,
    ReceiptListAnalysisSchema,
    WeeklyAnalysisResponse,
)
from core.models.billing import Plan, Subscription, Payment, RefundRequest

current_file_path = Path(__file__).resolve()
base_dir = current_file_path.parent.parent.parent
locales_path = base_dir / "financial_bot" / "locales"

REQ = httpx.Request("POST", "https://example.test/v1")


@pytest.fixture
def shared_session_maker(test_session):
    @asynccontextmanager
    async def _maker():
        yield test_session
    return _maker



@pytest.fixture(autouse=True, scope="session")
def _configure_test_logging():

    logger.remove()

    logger.add(
        sys.stderr,
        level="INFO",
        enqueue=False,
        backtrace=False,
        diagnose=False,
    )

    yield

    logger.remove()


@pytest.fixture
def mock_bot():
    bot = AsyncMock(spec=Bot)
    bot.id = 12345678

    bot.get_me = AsyncMock(
        return_value=User(
            id=12345678, is_bot=True, first_name="TestBot", username="test_bot"
        )
    )
    return bot


@pytest.fixture
async def test_user(test_session):
    data = {"tg_id": 12345, "language_code": "ru", "first_name": "TestUser"}

    new_user = CreateUser(**data)

    user_db_obj = await create_user(test_session, new_user)
    await test_session.flush()
    await test_session.refresh(user_db_obj)

    return user_db_obj


@pytest.fixture
async def user_for_pipeline(test_session_for_pipeline):

    user_data = CreateUser(tg_id=12345, language_code="ru", first_name="TestUser")
    db_user = await create_user(test_session_for_pipeline, user_data)
    await test_session_for_pipeline.flush()

    return db_user


@pytest.fixture
async def fake_analysis():
    fake_item = ReceiptItemSchema(name="Кофе", price=250.0)
    fake_tx = ReceiptAnalysisSchema(
        amount=250.0,
        category="food",
        type="expense",
        description="кофейня",
        items=[fake_item],
    )

    return ReceiptListAnalysisSchema(
        is_shopping_related=True, transactions=[fake_tx], error_message=None
    )


@pytest.fixture
async def test_data(test_session, test_user):
    add_data = {
        "savings_goal": 10000,
        "monthly_budget": 30000,
        "budget_remind_percent": 20,
    }

    new_obg = AddData(**add_data)

    await add_data_for_user(test_session, new_obg, test_user.tg_id)
    await test_session.flush()
    return new_obg


@pytest.fixture
async def test_transaction(test_session, test_user):

    data = {
        "user_id": test_user.id,
        "amount": 300,
        "type": "expense",
        "category": "food",
        "description": "coffee",
    }

    await add_transaction(test_session, data)


class MyI18nMiddleware(I18nMiddleware):
    async def get_locale(self, event: TelegramObject, data: Dict[str, Any]) -> str:

        return self.i18n.default_locale


@pytest.fixture(scope="session")
def test_i18n():

    return I18n(path="financial_bot/locales", default_locale="en", domain="messages")


async def raise_errors(event: ErrorEvent):
    raise event.exception


@pytest.fixture(scope="session")
def dp_with_routers(test_i18n):  # requires test_i18n тоже scope="session"
    dp = Dispatcher()

    # i18n_middleware = MyI18nMiddleware(i18n=test_i18n)
    # dp.update.outer_middleware(i18n_middleware)
    # dp.update.middleware(SessionMiddleware())
    for observer in (dp.message, dp.callback_query, dp.pre_checkout_query):
        observer.outer_middleware(SessionMiddleware())
        observer.outer_middleware(UserMiddleware())
        observer.outer_middleware(BlockedUserMiddleware())
        observer.outer_middleware(MyI18nMiddleware(i18n=test_i18n))


    for r in [
        billing_router,
        router,
        router_tr,
        router_data,
        report_rout,
        history_rout,
        settings_router,
        admin_router,
        ai_router,
    ]:
        if r is None:
            raise ValueError("One of the routers is not imported or is None")
        dp.include_router(r)

    router.errors.handlers.clear()  # убрать боевой global_error_handler
    router.errors.register(raise_errors)

    return dp


@pytest.fixture
async def test_dp(dp_with_routers, test_session, test_redis, cache_service, shared_session_maker):
    dp = dp_with_routers
    dp.fsm.storage = RedisStorage(redis=test_redis)

    dp["cache_service"] = cache_service
    dp["session_pool"] = test_session
    dp["admin_id"] = 12345678
    dp["session_maker"] = shared_session_maker
    dp["metrics"] = Metrics(test_redis, prefix=f"t{uuid4().hex}") # new Metrics

    yield dp

    dp.workflow_data.clear()


@pytest.fixture
def create_mock_update(mock_bot):
    def _create_message(text: str, user_id: int, update_id: int):

        message = Message(
            message_id=1,
            date=datetime.now(),
            chat=Chat(id=user_id, type="private"),
            from_user=User(
                id=user_id, is_bot=False, first_name="TestUser", language_code="ru"
            ),
            text=text,
            bot=mock_bot,
        )
        return Update(update_id=update_id, message=message)

    def _create_callback(data: str, user_id: int, update_id: int):
        message = Message(
            message_id=2,
            date=datetime.now(),
            chat=Chat(id=user_id, type="private"),
            text="Кнопки",
            bot=mock_bot,
        )
        callback_query = CallbackQuery(
            id="123",
            from_user=User(
                id=user_id, is_bot=False, first_name="TestUser", language_code="ru"
            ),
            data=data,
            chat_instance="abc",
            message=message,
            bot=mock_bot,
        )
        return Update(update_id=update_id, callback_query=callback_query)

    return _create_message, _create_callback


@pytest.fixture
def create_payment_updates(mock_bot):
    def _user(uid: int) -> User:
        return User(id=uid, is_bot=False, first_name="TestUser", language_code="en")

    def pre_checkout(payload: str, user_id: int, update_id: int, amount: int = 100, currency: str = "XTR"):
        q = PreCheckoutQuery(id=f"pcq-{update_id}", from_user=_user(user_id), currency=currency,
                             total_amount=amount, invoice_payload=payload, bot=mock_bot)
        return Update(update_id=update_id, pre_checkout_query=q)

    def paid(payload: str, user_id: int, update_id: int, charge_id: str, amount: int = 100, currency: str = "XTR"):
        msg = Message(
            message_id=update_id, date=datetime.now(), chat=Chat(id=user_id, type="private"),
            from_user=_user(user_id), bot=mock_bot,
            successful_payment=SuccessfulPayment(
                currency=currency, total_amount=amount, invoice_payload=payload,
                telegram_payment_charge_id=charge_id, provider_payment_charge_id=charge_id),
        )
        return Update(update_id=update_id, message=msg)

    return pre_checkout, paid



@pytest.fixture
async def budget(test_session, test_user):

    new_obg = AddData(monthly_budget="2000")

    await add_data_for_user(test_session, new_obg, test_user.tg_id)

    return new_obg


@pytest.fixture
def mock_ai_service(mocker):
    mock_method = AsyncMock()

    mocker.patch.object(ai_service, "process_voice_message", mock_method)

    return mock_method


@pytest.fixture
def mock_proc_receipt():
    with patch(
        "financial_bot.tasks.ai.async_process_receipt", new_callable=AsyncMock
    ) as mock:
        yield mock

@pytest.fixture
def mock_refund_run():
    with patch("financial_bot.tasks.ai.refund_run", new_callable=AsyncMock
    ) as refund:
        yield refund

@pytest.fixture(autouse=True)
def patch_pipeline_dependencies(mocker, test_session_for_pipeline, mock_bot):

    original_close = test_session_for_pipeline.close
    original_rollback = test_session_for_pipeline.rollback

    test_session_for_pipeline.close = AsyncMock()
    test_session_for_pipeline.rollback = AsyncMock()

    mocker.patch(
        "services.pipelines.get_isolated_session",
        return_value=test_session_for_pipeline,
    )

    mocker.patch("financial_bot.highload_bot.get_shared_bot", return_value=mock_bot)

    yield test_session_for_pipeline

    test_session_for_pipeline.close = original_close
    test_session_for_pipeline.rollback = original_rollback


@pytest.fixture
async def data_transaction_ai(test_session_for_pipeline):

    return ReceiptListAnalysisSchema(
        is_shopping_related=True,
        error_message=None,
        transactions=[
            ReceiptAnalysisSchema(
                type="expense",
                category="food",
                amount=250.0,
                description="food",
                items=[
                    ReceiptItemSchema(name="Молоко", price=150.0),
                    ReceiptItemSchema(name="Хлеб", price=100.0),
                ],
            )
        ],
    )


@pytest.fixture
async def data_for_merge_by_cat():
    return ReceiptListAnalysisSchema(
        is_shopping_related=True,
        error_message=None,
        transactions=[
            ReceiptAnalysisSchema(
                type="expense",
                category="food",
                amount=150.0,
                description="Супермаркет",
                items=[ReceiptItemSchema(name="Молоко", price=150.0)],
            ),
            ReceiptAnalysisSchema(
                type="expense",
                category="food",
                amount=50.0,
                description="Рынок",
                items=[ReceiptItemSchema(name="Хлеб", price=50.0)],
            ),
            ReceiptAnalysisSchema(
                type="expense",
                category="transport",
                amount=300.0,
                description="Такси",
                items=[],
            ),
        ],
    )


@pytest.fixture
def mock_redis_client():
    client = AsyncMock()
    pipeline_mock = AsyncMock()

    client.pipeline = MagicMock(return_value=pipeline_mock)
    pipeline_mock.__aenter__.return_value = pipeline_mock
    pipeline_mock.__aexit__.return_value = None

    pipeline_mock.delete = MagicMock()

    return client


@pytest.fixture
def cache_service(mock_redis_client):

    return FinancialCacheService(redis_client=mock_redis_client)


@pytest.fixture
def celery_eager(request):

    propagates = getattr(request, "param", True)

    original = (
        celery_app.conf.task_always_eager,
        celery_app.conf.task_eager_propagates,
    )
    celery_app.conf.task_always_eager = True
    celery_app.conf.task_eager_propagates = propagates
    yield
    celery_app.conf.task_always_eager, celery_app.conf.task_eager_propagates = original


@pytest.fixture
def mock_isolated_session():
    with patch("services.pipelines.get_isolated_session") as mock:
        yield mock


@pytest.fixture
def mock_voice_processing():
    with patch(
        "services.client.ai_service.process_voice_message", new_callable=AsyncMock
    ) as mock:
        yield mock


@pytest.fixture
def audio_file(tmp_path):
    path = tmp_path / "voice.ogg"
    path.write_bytes(b"fake_audio_bytes")
    return str(path)


@pytest.fixture
def mock_scheduled_reports_infra(mock_bot):

    with patch(
        "services.scheduled_reports.get_shared_bot", return_value=mock_bot
    ), patch(
        "aiogram.client.session.aiohttp.AiohttpSession.close", new_callable=AsyncMock
    ):
        yield


@pytest.fixture
def mock_pipeline_infra(mock_bot):

    with patch("services.pipelines.get_shared_bot", return_value=mock_bot), patch(
        "aiogram.client.session.aiohttp.AiohttpSession.close", new_callable=AsyncMock
    ):
        yield


@pytest.fixture
def mock_save_receipt():
    with patch("services.pipelines.save_receipt_to_db", new_callable=AsyncMock) as mock:
        yield mock


@pytest.fixture
def mock_redis_cache():

    with patch("services.pipelines.get_worker_cache_service") as mock_get_service:
        mock_cache_service = AsyncMock()
        mock_get_service.return_value = mock_cache_service
        yield mock_cache_service.invalidate_user_cache


@pytest.fixture
def mock_analysis_ai_service():
    with patch(
        "services.pipelines.ai_service.analysis_financial", new_callable=AsyncMock
    ) as mock:
        yield mock


@pytest.fixture
def mock_cache_service_analysis():

    with patch("services.pipelines.get_worker_cache_service") as mock_get_service:
        mock_cache_service = AsyncMock()
        mock_get_service.return_value = mock_cache_service
        yield mock_cache_service


@pytest.fixture
def mock_get_user_financial_summary():
    with patch(
        "services.pipelines.get_user_financial_summary", new_callable=AsyncMock
    ) as mock:
        yield mock


@pytest.fixture
def mock_get_user_by_id():
    with patch("services.pipelines.get_user_by_id", new_callable=AsyncMock) as mock:
        yield mock


def make_weekly_analysis_response(**overrides):
    defaults = {
        "summary": "test summary",
        "weekly_balance_status": "Дисциплина на высоте! 🔥",
        "classified_items": [],
        "recommendations": [],
    }
    defaults.update(overrides)
    return WeeklyAnalysisResponse(**defaults)


def make_monthly_analysis_response(**overrides):
    defaults = {
        "summary": "test summary",
        "budget_status": "Perfectly within limits",
        "classified_items": [],
        "recommendations": [],
    }
    defaults.update(overrides)
    return MonthlyAnalysisResponse(**defaults)


ANALYSIS_SCHEMA_FACTORIES = {
    7: (WeeklyAnalysisResponse, 5, make_weekly_analysis_response),
    30: (MonthlyAnalysisResponse, 12, make_monthly_analysis_response),
}


def make_user(id_, tg_id, language_code="en", is_active=True):
    user = AsyncMock()
    user.id = id_
    user.tg_id = tg_id
    user.language_code = language_code
    user.is_active = is_active
    return user


@pytest.fixture
def mock_get_all_users():
    with patch(
        "services.scheduled_reports.get_all_users", new_callable=AsyncMock
    ) as mock:
        yield mock


@pytest.fixture
def mock_get_reports_for_all_active_users():
    with patch(
        "services.scheduled_reports.get_reports_for_all_active_users",
        new_callable=AsyncMock,
    ) as mock:
        yield mock


@pytest.fixture
def mock_get_plans_for_all_active_users():
    with patch(
        "services.scheduled_reports.get_plans_for_all_active_users",
        new_callable=AsyncMock,
    ) as mock:
        yield mock


@pytest.fixture
def mock_blocked_users_bulk():
    with patch(
        "services.scheduled_reports.blocked_users_bulk", new_callable=AsyncMock
    ) as mock:
        yield mock


@pytest.fixture(autouse=True)
def _no_real_sleep():

    with patch("services.scheduled_reports.asyncio.sleep", new_callable=AsyncMock):
        yield


summary_data = {
    "days_period": 30,
    "total_income": 1000.0,
    "total_amount": 800.0,
    "net_balance": 200.0,
    "total_count": 5,
    "user_config": {"currency": "USD"},
    "categories": [{"category": "food", "amount": 300.0, "count": 3}],
    "top_items": [
        {
            "date": "2026-09-01",
            "name": "Bread",
            "total_amount": 50.0,
            "category": "food",
        }
    ],
}


def backend(name: str) -> Backend:

    return Backend(
        name=name,
        client=AsyncMock(),
        model="m",
        client_x=AsyncMock(),
        stt_model="x",
        stt_mode="f",
    )


@pytest.fixture
def service():
    return AIService([backend("primary"), backend("fallback")], [backend("stt")])


@pytest.fixture
def status_error():
    def _make_error(code: int):
        resp = httpx.Response(code, request=REQ)
        cls = {
            400: openai.BadRequestError,
            429: openai.RateLimitError,
            401: openai.AuthenticationError,
        }.get(code, openai.APIStatusError)
        return cls("err", response=resp, body=None)

    return _make_error


@pytest.fixture
def conn_error():
    return openai.APIConnectionError(request=REQ)


def pre_checkout_answer(mock_bot):
    for c in mock_bot.call_args_list:
        if c.args and c.args[0].__class__.__name__ == "AnswerPreCheckoutQuery":
            return c.args[0]
    raise AssertionError("AnswerPreCheckoutQuery was not sent")


@pytest.fixture
async def pro_plan(test_session):
    plan = await test_session.scalar(select(Plan).where(Plan.code == PlanCode.PRO))
    if plan is None:
        plan = Plan(code=PlanCode.PRO, name="Pro", duration_days=30)
        test_session.add(plan)
    plan.price_amount, plan.currency, plan.is_active = Decimal(100), "XTR", True
    plan.features = {"voice_limit": 20, "weekly_reports_limit": 5, "monthly_reports_limit": 2, "charts": True}
    await test_session.flush()
    return plan


@pytest.fixture
def patch_isolated_session(monkeypatch, real_factory):
    # real_factory() возвращает AsyncSession, у неё есть __aenter__/__aexit__
    monkeypatch.setattr("services.scheduled_reports.get_isolated_session", lambda: real_factory())


@pytest.fixture
def mock_notify_user_final_failure():
 with patch("financial_bot.tasks.ai.notify_user_final_failure", new_callable=AsyncMock
            ) as mock:
     yield mock


@pytest.fixture
async def make_sub(test_session):
    default_features = {
        "voice_limit": 100, "weekly_reports_limit": 5,
        "monthly_reports_limit": 2, "charts": True,
    }

    async def _create(
        user_id: int,
        *,
        code: PlanCode = PlanCode.PRO,
        features: dict | None = None,
        expires_in: timedelta = timedelta(days=40),
        status: SubscriptionStatus = SubscriptionStatus.ACTIVE,
    ) -> Subscription:
        feats = default_features if features is None else features

        plan = await test_session.scalar(select(Plan).where(Plan.code == code))
        if plan is None:
            plan = Plan(code=code, name=f"test {code.value}", duration_days=40,
                        currency="XTR", features=feats)
            test_session.add(plan)
        else:
            plan.features = feats          # новый dict, откатится вместе с тестом
        await test_session.flush()

        now = datetime.now(timezone.utc)
        sub = Subscription(
            user_id=user_id, plan_id=plan.id, status=status,
            starts_at=now - timedelta(days=1), expires_at=now + expires_in,
        )
        test_session.add(sub)
        await test_session.flush()
        return sub

    return _create


@pytest.fixture
async def paid(test_session, test_user, pro_plan):
    """Successful Stars payment with an active subscription ."""
    await apply_payment(
        test_session, provider=PaymentProvider.TELEGRAM_STARS, external_id="charge-1",
        user_id=test_user.id, plan=pro_plan, amount=Decimal(100), currency="XTR", raw={})
    return await test_session.scalar(select(Payment).where(Payment.external_payment_id == "charge-1"))


async def request(session, user, paid):
    out = await create_refund_request(session, user.id, paid.id)
    return out.request.id


async def make_requests(session, user, paid):
    """Заявки в разных статусах. Для одного платежа заявка одна, поэтому платежи создаём по числу заявок."""
    ids = {}
    for i, status in enumerate([RefundStatus.PENDING, RefundStatus.REJECTED,
                                RefundStatus.APPROVED, RefundStatus.REJECTED]):
        p = Payment(user_id=user.id, subscription_id=paid.subscription_id,
                    provider=PaymentProvider.TELEGRAM_STARS, external_payment_id=f"x{i}",
                    amount=Decimal(100), currency="XTR", status=PaymentStatus.SUCCEEDED)
        session.add(p)
        await session.flush()
        r = RefundRequest(payment_id=p.id, user_id=user.id, status=status,
                          eligibility_ok=True, eligibility_reason="ok")
        session.add(r)
        await session.flush()
        ids.setdefault(status, []).append(r.id)
    return ids


@pytest.fixture
def gateway():
    return AsyncMock()                      # refund_fn(tg_id, charge_id)

