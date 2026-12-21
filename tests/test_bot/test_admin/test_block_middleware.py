from types import SimpleNamespace
from unittest.mock import AsyncMock

from financial_bot.middlewares import BlockedUserMiddleware


def _lazy(user):
    return SimpleNamespace(get=AsyncMock(return_value=user))

async def _run(user, from_id=5, admin_id=99):
    called = []
    async def handler(event, data): called.append(1); return "ok"
    event = SimpleNamespace(from_user=SimpleNamespace(id=from_id))
    await BlockedUserMiddleware()(handler, event, {"user": _lazy(user), "admin_id": admin_id})
    return bool(called)

async def test_blocked_user_is_dropped():
    assert await _run(SimpleNamespace(id=1, is_blocked=True)) is False

async def test_not_blocked_user_passes():
    assert await _run(SimpleNamespace(id=1, is_blocked=False)) is True

async def test_unknown_user_passes():                  # /start нового пользователя
    assert await _run(None) is True

async def test_admin_is_never_blocked():
    assert await _run(SimpleNamespace(id=1, is_blocked=True), from_id=99, admin_id=99) is True