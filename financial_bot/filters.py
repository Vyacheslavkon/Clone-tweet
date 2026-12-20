from aiogram.filters import BaseFilter, Filter
from aiogram.filters.callback_data import CallbackData
from aiogram.types import Message, CallbackQuery
from aiogram.utils.i18n import gettext as _
from sqlalchemy.ext.asyncio import AsyncSession

from financial_bot.middlewares import LazyUser
from financial_bot.repositories import get_user_by_id
from services.billing.repositories import has_access


class IsProUserFilter(Filter):
    async def __call__(self, message: Message, session: AsyncSession) -> bool:

        if not message.from_user:
            return False

        user = await get_user_by_id(session, message.from_user.id)
        return user is not None and user.subscription_type == "pro"


class DeleteTransactionCallback(CallbackData, prefix="del_tx"):
    batch_id: str


class I18nTextFilter(BaseFilter):
    def __init__(self, *keys: str):

        self.keys = keys

    async def __call__(self, message: Message) -> bool:
        if not message.text:
            return False

        translated_values = {_(key) for key in self.keys}
        return message.text in translated_values


class HasAccessFilter(Filter):
    def __init__(self, metric: str) -> None:
        self.metric = metric

    async def __call__(
        self, event: Message | CallbackQuery, session: AsyncSession, user: LazyUser
    ) -> bool | dict:
        db_user = await user.get()
        if db_user is None:
            return False
        decision = await has_access(session, db_user.id, self.metric)
        return {"access_decision": decision} if decision.allowed else False


class IsAdmin(Filter):
    async def __call__(self, event: Message | CallbackQuery, admin_id: int) -> bool:
        return event.from_user is not None and event.from_user.id == admin_id