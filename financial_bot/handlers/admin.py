from aiogram import Router, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from financial_bot.filters import IsAdmin
from financial_bot.keyboards.inline import card_kb, return_user_for_admin, block_user
from services.admin.repositories import get_user_card, log_admin_action, find_users, set_user_blocked
from services.admin.utils import format_card

admin_router = Router(name="admin")
admin_router.message.filter(IsAdmin(), F.chat.type == "private")
admin_router.callback_query.filter(IsAdmin())


async def _render(session: AsyncSession, user_id: int, admin_tg_id: int):
    card = await get_user_card(session, user_id)
    if card is None:
        return None
    await log_admin_action(session, admin_tg_id, "user_view", card.user)
    await session.commit()
    return format_card(card), card_kb(card.user)


def _uid(callback: CallbackQuery) -> int | None:
    try:
        return int((callback.data or "").split(":")[2])
    except (IndexError, ValueError):
        return None


@admin_router.message(Command("user"))
async def cmd_user(message: Message, command: CommandObject, session: AsyncSession, admin_id: int):
    users = await find_users(session, command.args or "")
    if not users:
        await message.answer("Not found. Use /user tg_id, #id or @username")
        return
    if len(users) > 1:

        await message.answer("Several matches:", reply_markup=return_user_for_admin(users))
        return
    view = await _render(session, users[0].id, admin_id)
    if view:
        await message.answer(view[0], reply_markup=view[1])


@admin_router.callback_query(F.data.startswith("adm:card:"))
async def cb_card(callback: CallbackQuery, session: AsyncSession, admin_id: int):
    uid = _uid(callback)
    view = await _render(session, uid, admin_id) if uid else None
    if view is None or not isinstance(callback.message, Message):
        await callback.answer("Not found", show_alert=True)
        return
    try:
        await callback.message.edit_text(view[0], reply_markup=view[1])
    except TelegramBadRequest:                       # "message is not modified" при Refresh
        pass
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:block:"))
async def cb_block_ask(callback: CallbackQuery):
    uid = _uid(callback)
    if uid is None or not isinstance(callback.message, Message):
        await callback.answer()
        return

    await callback.message.edit_text(f"Block user #{uid}? All their updates will be ignored.",
                                     reply_markup=block_user(uid))
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:blockok:"))
async def cb_block_do(callback: CallbackQuery, session: AsyncSession, admin_id: int):
    uid = _uid(callback)
    if uid is None:
        await callback.answer()
        return
    changed = await set_user_blocked(session, admin_id, uid, True, "manual")
    await session.commit()
    await callback.answer("Blocked" if changed else "Already blocked")
    view = await _render(session, uid, admin_id)
    if view and isinstance(callback.message, Message):
        await callback.message.edit_text(view[0], reply_markup=view[1])


@admin_router.callback_query(F.data.startswith("adm:unblock:"))
async def cb_unblock(callback: CallbackQuery, session: AsyncSession, admin_id: int):
    uid = _uid(callback)
    if uid is None:
        await callback.answer()
        return
    changed = await set_user_blocked(session, admin_id, uid, False)
    await session.commit()
    await callback.answer("Unblocked" if changed else "Not blocked")
    view = await _render(session, uid, admin_id)
    if view and isinstance(callback.message, Message):
        await callback.message.edit_text(view[0], reply_markup=view[1])