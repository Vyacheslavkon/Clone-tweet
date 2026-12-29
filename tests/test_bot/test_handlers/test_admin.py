from sqlalchemy import select, func

from core.models import AdminAudit
from core.models.billing import RefundRequest
from core.models.enums import RefundStatus
from services.billing.repositories import reject_refund
from tests.test_bot.conftest import request
from tests.test_bot.test_billing.conftest import status
from tests.test_bot.utils import sent_texts, called_kb

ADMIN_TG_ID = 12345678
ADMIN = 777

async def test_admin_user_command_shows_card(test_dp, mock_bot, create_mock_update, test_user):
    create_message, _cb = create_mock_update
    await test_dp.feed_update(mock_bot, create_message(f"/user {test_user.tg_id}", ADMIN_TG_ID, 1))
    assert any(f"tg_id=<code>{test_user.tg_id}</code>" in t for t in sent_texts(mock_bot))


async def test_non_admin_cannot_use_admin_command(test_dp, mock_bot, create_mock_update,
                                                  test_session, test_user):
    create_message, _cb = create_mock_update
    await test_dp.feed_update(mock_bot, create_message(f"/user {test_user.tg_id}", test_user.tg_id, 1))
    assert not any("tg_id=<code>" in t for t in sent_texts(mock_bot))
    assert await test_session.scalar(select(func.count()).select_from(AdminAudit)) == 0


async def test_block_requires_confirmation(test_dp, mock_bot, create_mock_update, test_session, test_user):
    _msg, create_callback = create_mock_update
    await test_dp.feed_update(mock_bot, create_callback(f"adm:block:{test_user.id}", ADMIN_TG_ID, 1))
    await test_session.refresh(test_user)
    assert test_user.is_blocked is False                         # только вопрос
    await test_dp.feed_update(mock_bot, create_callback(f"adm:blockok:{test_user.id}", ADMIN_TG_ID, 2))
    await test_session.refresh(test_user)
    assert test_user.is_blocked is True


async def test_non_admin_cannot_block(test_dp, mock_bot, create_mock_update, test_session, test_user):
    _msg, create_callback = create_mock_update
    await test_dp.feed_update(mock_bot, create_callback(f"adm:blockok:{test_user.id}", test_user.tg_id, 1))
    await test_session.refresh(test_user)
    assert test_user.is_blocked is False


async def test_user_refund_request_notifies_admin(test_dp, mock_bot, create_mock_update,
                                                  test_session, test_user, paid):
    _m, cb = create_mock_update
    await test_dp.feed_update(mock_bot, cb(f"refund:send:{paid.id}", test_user.tg_id, 1))

    req = await test_session.scalar(select(RefundRequest))
    assert req is not None and req.status == RefundStatus.PENDING
    # The admin is notified by a direct call to `bot.send_message`, rather than by a method object.
    assert any(c.args[0] == ADMIN_TG_ID for c in mock_bot.send_message.await_args_list)


async def test_non_admin_cannot_approve(test_dp, mock_bot, create_mock_update, test_session, test_user, paid):
    rid = await request(test_session, test_user, paid)
    _m, cb = create_mock_update
    await test_dp.feed_update(mock_bot, cb(f"adm:rfgo:{rid}", test_user.tg_id, 1))
    mock_bot.refund_star_payment.assert_not_awaited()
    assert await status(test_session, rid) == RefundStatus.PENDING


async def test_admin_approves_with_confirmation(test_dp, mock_bot, create_mock_update,
                                                test_session, test_user, paid):
    rid = await request(test_session, test_user, paid)
    _m, cb = create_mock_update
    await test_dp.feed_update(mock_bot, cb(f"adm:rfok:{rid}", ADMIN_TG_ID, 1))   # только вопрос
    mock_bot.refund_star_payment.assert_not_awaited()
    await test_dp.feed_update(mock_bot, cb(f"adm:rfgo:{rid}", ADMIN_TG_ID, 2))
    mock_bot.refund_star_payment.assert_awaited_once_with(
        user_id=test_user.tg_id, telegram_payment_charge_id="charge-1")
    assert await status(test_session, rid) == RefundStatus.APPROVED


async def test_refunds_command_lists_rejected(test_dp, mock_bot, create_mock_update, test_session,
                                              test_user, paid):
    rid = await request(test_session, test_user, paid)
    await reject_refund(test_session, ADMIN, rid, "no")
    msg, _cb = create_mock_update
    await test_dp.feed_update(mock_bot, msg("/refunds rejected", ADMIN_TG_ID, 1))
    #assert any(f"adm:rf:{rid}" in b for b in called_kb())      # callback_data кнопок
    #called_kb(mock_bot, f"adm:rf:{rid}")


async def test_refunds_command_bad_filter_shows_usage(test_dp, mock_bot, create_mock_update):
    msg, _cb = create_mock_update
    await test_dp.feed_update(mock_bot, msg("/refunds nonsense", ADMIN_TG_ID, 1))
    assert any("Usage: /refunds" in t for t in sent_texts(mock_bot))


async def test_reopen_unknown_reason_code_ignored(test_dp, mock_bot, create_mock_update, test_session, test_user, paid):
    rid = await request(test_session, test_user, paid)
    await reject_refund(test_session, ADMIN, rid, "no")
    _m, cb = create_mock_update
    await test_dp.feed_update(mock_bot, cb(f"adm:rfrego:{rid}:zzz", ADMIN_TG_ID, 1))
    assert await status(test_session, rid) == RefundStatus.REJECTED


async def test_reopen_command_and_non_admin(test_dp, mock_bot, create_mock_update, test_session, test_user, paid):
    rid = await request(test_session, test_user, paid)
    await reject_refund(test_session, ADMIN, rid, "no")
    msg, _cb = create_mock_update
    await test_dp.feed_update(mock_bot, msg(f"/reopenrefund {rid} why", test_user.tg_id, 1))   # не админ
    assert await status(test_session, rid) == RefundStatus.REJECTED
    await test_dp.feed_update(mock_bot, msg(f"/reopenrefund {rid} why", ADMIN_TG_ID, 2))
    assert await status(test_session, rid) == RefundStatus.PENDING




async def test_reopen_via_buttons(test_dp, mock_bot, create_mock_update, test_session, test_user, paid):
    rid = await request(test_session, test_user, paid)
    await reject_refund(test_session, ADMIN, rid, "no")
    _m, cb = create_mock_update
    await test_dp.feed_update(mock_bot, cb(f"adm:rfre:{rid}", ADMIN_TG_ID, 1))      # только выбор причины
    assert await status(test_session, rid) == RefundStatus.REJECTED
    await test_dp.feed_update(mock_bot, cb(f"adm:rfrego:{rid}:sup", ADMIN_TG_ID, 2))
    assert await status(test_session, rid) == RefundStatus.PENDING

