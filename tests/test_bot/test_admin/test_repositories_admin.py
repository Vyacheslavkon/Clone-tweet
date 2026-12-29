from datetime import timedelta

import pytest
from sqlalchemy import select

from core.models import AdminAudit
from core.models.billing import PaymentEvent
from core.models.enums import PlanCode, PaymentProvider, RefundStatus
from financial_bot.handlers.utils import REFUND_FILTERS
from services.admin.repositories import find_users, get_user_card, set_user_blocked, list_stuck_events, retry_event, \
    list_refunds, list_open_refunds
from services.admin.utils import format_card, RetryResult
from services.billing.repositories import consume_quota, log_admin_action, get_active_subscription, reject_refund, \
    reopen_refund, approve_refund
from services.billing.utils import DecisionResult
from tests.test_bot.conftest import make_requests, request
from tests.test_bot.test_billing.conftest import status

ADMIN = 777

def _payload(user_id: int, plan: str = "pro") -> dict:
    return {"invoice_payload": f"plan:{plan}:user:{user_id}", "total_amount": 100, "currency": "XTR"}


async def _event(session, ext, payload, attempts=10):
    ev = PaymentEvent(provider=PaymentProvider.TELEGRAM_STARS, external_id=ext,
                      payload=payload, attempts=attempts)
    session.add(ev)
    await session.flush()
    return ev

async def test_find_users_variants(test_session, test_user):
    test_user.username = "Slava_T"
    await test_session.flush()
    ids = lambda users: [u.id for u in users]
    assert ids(await find_users(test_session, str(test_user.tg_id))) == [test_user.id]
    assert ids(await find_users(test_session, f"#{test_user.id}")) == [test_user.id]
    assert ids(await find_users(test_session, "@slava_t")) == [test_user.id]
    assert await find_users(test_session, "   ") == []
    assert await find_users(test_session, "nobody") == []
    assert await find_users(test_session, "9" * 30) == []
    assert await find_users(test_session, "#" + "9" * 30) == []


async def test_card_without_subscription(test_session, test_user):
    card = await get_user_card(test_session, test_user.id)
    assert card.subscription is None and card.quotas == []
    assert card.trial_used is False and card.payments == []


async def test_card_shows_quota_usage(test_session, test_user, make_sub):
    await make_sub(test_user.id)
    for _ in range(2):
        assert (await consume_quota(test_session, test_user.id, "voice")).allowed
    card = await get_user_card(test_session, test_user.id)
    voice = next(q for q in card.quotas if q.metric == "voice")
    assert (voice.used, voice.limit) == (2, 100)


async def test_card_trial_used_after_expired_trial(test_session, test_user, make_sub):
    await make_sub(test_user.id, code=PlanCode.TRIAL, expires_in=timedelta(minutes=-1))
    card = await get_user_card(test_session, test_user.id)
    assert card.trial_used is True and card.subscription is None


async def test_card_escapes_user_input(test_session, test_user):
    test_user.first_name = "<b>x</b>"
    await test_session.flush()
    text = format_card(await get_user_card(test_session, test_user.id))
    assert "<b>x</b>" not in text and "&lt;b&gt;x&lt;/b&gt;" in text


async def test_card_for_unknown_user_is_none(test_session):
    assert await get_user_card(test_session, 2_000_000_000) is None


async def test_block_unblock_is_idempotent_and_audited(test_session, test_user):
    assert await set_user_blocked(test_session, 1, test_user.id, True, "abuse") is True
    assert await set_user_blocked(test_session, 1, test_user.id, True, "again") is False
    await test_session.refresh(test_user)
    assert test_user.is_blocked and test_user.blocked_reason == "abuse"
    assert await set_user_blocked(test_session, 1, test_user.id, False) is True
    actions = list((await test_session.scalars(
        select(AdminAudit.action).where(AdminAudit.target_user_id == test_user.id)
        .order_by(AdminAudit.id))).all())
    assert actions == ["user_block", "user_unblock"]


async def test_audit_survives_user_deletion(test_session, test_user):
    await log_admin_action(test_session, 1, "user_view", test_user)
    tg_id = test_user.tg_id
    await test_session.delete(test_user)
    await test_session.flush()
    row = await test_session.scalar(select(AdminAudit).where(AdminAudit.target_tg_id == tg_id))
    assert row is not None and row.target_user_id is None


async def test_list_only_stuck(test_session, test_user):
    await _event(test_session, "e1", _payload(test_user.id), attempts=10)
    await _event(test_session, "e2", _payload(test_user.id), attempts=3)
    assert [e.external_id for e in await list_stuck_events(test_session)] == ["e1"]


async def test_retry_applies_after_fix(test_session, test_user, pro_plan):
    ev = await _event(test_session, "e1", _payload(test_user.id))
    assert await retry_event(test_session, ADMIN, ev.id) == RetryResult.APPLIED
    assert await get_active_subscription(test_session, test_user.id) is not None
    assert await retry_event(test_session, ADMIN, ev.id) == RetryResult.ALREADY_PROCESSED


async def test_retry_failure_is_recorded(test_session, test_user, pro_plan):
    ev = await _event(test_session, "e1", _payload(test_user.id, plan="nope"))
    assert await retry_event(test_session, ADMIN, ev.id) == RetryResult.FAILED
    await test_session.refresh(ev)
    assert ev.attempts == 11 and ev.last_error and ev.processed_at is None
    assert await get_active_subscription(test_session, test_user.id) is None


async def test_list_refunds_filters_by_status(test_session, test_user, paid):
    ids = await make_requests(test_session, test_user, paid)
    rejected = await list_refunds(test_session, REFUND_FILTERS["rejected"])
    assert {r.id for r in rejected} == set(ids[RefundStatus.REJECTED])
    open_ = await list_open_refunds(test_session)
    assert [r.id for r in open_] == ids[RefundStatus.PENDING]


async def test_list_refunds_order_and_limit(test_session, test_user, paid):
    ids = await make_requests(test_session, test_user, paid)
    newest = await list_refunds(test_session, REFUND_FILTERS["rejected"], newest_first=True)
    assert [r.id for r in newest] == sorted(ids[RefundStatus.REJECTED], reverse=True)
    assert len(await list_refunds(test_session, REFUND_FILTERS["all"], limit=2)) == 2


async def test_list_refunds_empty(test_session):
    assert await list_refunds(test_session, REFUND_FILTERS["rejected"]) == []


async def test_reopen_rejected_returns_to_pending_with_audit(test_session, test_user, paid):
    rid = await request(test_session, test_user, paid)
    await reject_refund(test_session, ADMIN, rid, "no")
    assert await reopen_refund(test_session, ADMIN, rid, "admin mistake") == DecisionResult.DONE
    assert await status(test_session, rid) == RefundStatus.PENDING
    audit = await test_session.scalar(select(AdminAudit).where(AdminAudit.action == "refund_reopened"))
    assert audit.details["reason"] == "admin mistake" and audit.details["previous_note"] == "no"


@pytest.mark.parametrize("reason", ["", "   "])
async def test_reopen_requires_reason(test_session, test_user, paid, reason):
    rid = await request(test_session, test_user, paid)
    await reject_refund(test_session, ADMIN, rid, "no")
    assert await reopen_refund(test_session, ADMIN, rid, reason) == DecisionResult.WRONG_STATE
    assert await status(test_session, rid) == RefundStatus.REJECTED


async def test_reopen_only_from_rejected(test_session, test_user, paid, gateway):
    rid = await request(test_session, test_user, paid)
    assert await reopen_refund(test_session, ADMIN, rid, "x") == DecisionResult.WRONG_STATE   # PENDING
    await approve_refund(test_session, ADMIN, rid, gateway)
    assert await reopen_refund(test_session, ADMIN, rid, "x") == DecisionResult.WRONG_STATE   # APPROVED
    assert await reopen_refund(test_session, ADMIN, 999_999, "x") == DecisionResult.NOT_FOUND


async def test_reopened_request_can_be_approved(test_session, test_user, paid, gateway):
    rid = await request(test_session, test_user, paid)
    await reject_refund(test_session, ADMIN, rid, "no")
    await reopen_refund(test_session, ADMIN, rid, "support appeal")
    assert await approve_refund(test_session, ADMIN, rid, gateway) == DecisionResult.DONE
    gateway.assert_awaited_once()
