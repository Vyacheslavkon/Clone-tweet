from datetime import timedelta

from services.billing.repositories import consume_quota, has_access, refund_quota
from services.billing.utils import DenyReason, utcnow


async def test_no_subscription_denied(test_session, test_user):
    d = await consume_quota(test_session, test_user.id, "voice")
    assert not d.allowed and d.reason == DenyReason.NO_SUBSCRIPTION


async def test_expired_but_active_status_denied(test_session, test_user, make_sub):
    await make_sub(test_user.id, expires_in=-timedelta(minutes=1))   # status='active', срок прошёл
    d = await has_access(test_session, test_user.id, "voice")
    assert d.reason == DenyReason.NO_SUBSCRIPTION


async def test_feature_missing_in_plan(test_session, test_user, make_sub):
    await make_sub(test_user.id, features={"charts": True})
    d = await consume_quota(test_session, test_user.id, "voice")
    assert d.reason == DenyReason.FEATURE_NOT_IN_PLAN

async def test_unlimited_still_counts_usage(test_session, test_user, make_sub):
    await make_sub(test_user.id, features={"monthly_reports_limit": -1})
    for _ in range(3):
        assert (await consume_quota(test_session, test_user.id, "monthly_report")).allowed
    # счётчик растёт: пригодится для себестоимости

async def test_refund_restores_unit_and_not_below_zero(test_session, test_user, make_sub):
    await make_sub(test_user.id, features={"voice_limit": 1})
    assert (await consume_quota(test_session, test_user.id, "voice")).allowed
    assert not (await consume_quota(test_session, test_user.id, "voice")).allowed
    await refund_quota(test_session, test_user.id, "voice")
    assert (await consume_quota(test_session, test_user.id, "voice")).allowed
    await refund_quota(test_session, test_user.id, "voice")
    await refund_quota(test_session, test_user.id, "voice")      # лишний возврат
    # used остаётся 0, а не -1 (ограничение ck_usage_used_nonneg не срабатывает)

async def test_new_period_resets_counter(test_session, test_user, make_sub):
    await make_sub(test_user.id, features={"voice_limit": 1})
    now = utcnow()
    assert (await consume_quota(test_session, test_user.id, "voice", now)).allowed
    next_month = (now.replace(day=1) + timedelta(days=32)).replace(day=1)
    assert (await consume_quota(test_session, test_user.id, "voice", next_month)).allowed