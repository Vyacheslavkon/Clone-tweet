import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from dotenv import load_dotenv
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from financial_bot.handlers.common import global_error_handler
#from core.models.models import UserBot
from core.models.user import UserBot
from tests.test_bot.utils import called_bot, keyboard_check, keyboards

main_menu, _ = keyboards()

BASE_DIR = Path(__file__).resolve().parent.parent

load_dotenv(dotenv_path=BASE_DIR / ".env.test")

admin_id = os.getenv("TEST_ADMIN")


async def test_cmd_start_existing_user(
    create_mock_update,
    mock_bot,
    test_i18n,
    test_user,
    test_dp,
    test_session: AsyncSession,
):

    user_exist = test_user.tg_id
    create_message, _ = create_mock_update

    message = create_message(text="/start", user_id=user_exist, update_id=10)
    await test_dp.feed_update(mock_bot, message)
    result = await test_session.execute(
        select(UserBot).where(UserBot.tg_id == user_exist)
    )
    user = result.scalar_one_or_none()

    assert user is not None, "The user was not created in the database!"

    template = test_i18n.gettext("Glad to see you {name}!")
    expected_text = template.format(name=user.first_name)
    called_bot(mock_bot, expected_text)

    keyboard_check(main_menu, mock_bot, test_i18n)


async def test_cmd_start_new_user(
    mock_bot, test_session, test_i18n, test_dp, create_mock_update
):

    user_not_exist = 123456
    create_message, _ = create_mock_update

    message = create_message(text="/start", user_id=user_not_exist, update_id=10)
    await test_dp.feed_update(mock_bot, message)

    result = await test_session.execute(
        select(UserBot).where(UserBot.tg_id == user_not_exist)
    )
    user = result.scalar_one_or_none()

    assert user is not None, "The user was not created in the database!"

    template = test_i18n.gettext("Hello, {name}! Glad to meet you!")
    expected_text = template.format(name=user.first_name)
    called_bot(mock_bot, expected_text)

    keyboard_check(main_menu, mock_bot, test_i18n)


async def test_global_error_handler_with_message(mock_bot, test_user, monkeypatch):
    monkeypatch.setattr("financial_bot.handlers.common.ADMIN_ID", admin_id)

    with patch(
        "financial_bot.handlers.common._", side_effect=lambda text, **kwargs: text
    ):
        mock_update = MagicMock()
        mock_message = MagicMock()
        mock_update.message = mock_message
        mock_update.callback_query = None
        mock_message.answer = AsyncMock()
        mock_exception = ValueError("Test error <with_html_unsafe_tags>")

        mock_event = MagicMock()
        mock_event.exception = mock_exception
        mock_event.update = mock_update
        mock_event.update.bot = mock_bot

        mock_user = MagicMock()
        mock_user.full_name = "Ivan Ivanov"
        mock_user.id = 12345
        mock_event.update.event.from_user = mock_user

        if mock_event.update.message:
            mock_event.update.message.bot = mock_bot

        await global_error_handler(mock_event)

        mock_bot.send_message.assert_called_once()
        call_kwargs = mock_bot.send_message.call_args.kwargs

        assert call_kwargs["chat_id"] == admin_id
        assert "Critical error!" in call_kwargs["text"]
        assert "Ivan Ivanov" in call_kwargs["text"]
        assert "12345" in call_kwargs["text"]

        mock_message.answer.assert_called_once_with(
            "⚠️ An error occurred. I've already reported it to the developer."
        )
