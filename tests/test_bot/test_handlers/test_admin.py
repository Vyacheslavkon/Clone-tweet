from sqlalchemy import select, func

from core.models import AdminAudit
from tests.test_bot.utils import sent_texts

ADMIN_TG_ID = 12345678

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