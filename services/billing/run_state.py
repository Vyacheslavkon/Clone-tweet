from dataclasses import dataclass

from services.billing.repositories import refund_unused_quota
from services.exceptions import UserFault

@dataclass
class RunState:
    """Что произошло во время одного запуска задачи. Создаёт таск, наполняет пайплайн."""
    user_id: int | None = None
    metric: str | None = None
    task_id: str | None = None
    ai_called: bool = False      # AI ответил: деньги за вызов потрачены
    delivered: bool = False      # пользователь получил итоговое сообщение


def should_refund(exc: BaseException, state: RunState) -> bool:
    if isinstance(exc, UserFault):
        return False
    if not state.ai_called:
        return True                    # сломалось до ответа AI: файл, БД, STT, сеть
    return not state.delivered         # AI ответил, но результата пользователь не получил


async def refund_run(state: RunState) -> None:
    """Ничего не бросает: возврат вторичен (см. refund_unused_quota)."""
    if state.user_id is None or state.metric is None or state.task_id is None:
        return
    await refund_unused_quota(state.user_id, state.metric, state.task_id)