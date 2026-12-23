from datetime import timedelta

from sqlalchemy import select

from core.models import AdminAudit
from core.models.enums import PlanCode
from services.admin.repositories import find_users, get_user_card, set_user_blocked
from services.admin.utils import format_card
from services.billing.repositories import consume_quota, log_admin_action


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

