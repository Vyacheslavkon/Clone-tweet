from redis.asyncio import Redis

REFUND_TTL = 7 * 24 * 3600

async def claim_once(redis: Redis, key: str, ttl: int = REFUND_TTL) -> bool:
    """True, если мы первые заняли ключ. SET NX атомарен."""
    return bool(await redis.set(f"once:{key}", "1", nx=True, ex=ttl))

async def release_claim(redis: Redis, key: str) -> None:
    await redis.delete(f"once:{key}")


# Использование в финальной ветке таска:
# if await claim_once(redis, f"refund:{task_id}"):
#     try:
#         async with session_maker() as s:
#             await refund_quota(s, user_id, metric)
#             await s.commit()
#     except Exception:  # noqa: PIE786 - вернуть метку, чтобы повтор мог попробовать снова
#         await release_claim(redis, f"refund:{task_id}")
#         raise
"""
Без release_claim при сбое БД ключ остался бы занятым, и возврата не было бы никогда. Redis 
недоступен: тогда claim_once бросит исключение, и решение за вами. Для квоты разумнее не
 возвращать (пользователь теряет одну единицу), чем возвращать дважды.

Более надёжный вариант без Redis: записать факт возврата в БД (колонка или таблица quota_refunds 
с уникальным task_id) в той же транзакции, что и UPDATE. Тогда два шага атомарны, и гонки нет. 
Для денег и квот я бы выбрал его, а Redis оставил для быстрых вещей. Учтите и то, что task_id 
нужно передавать из self.request.id, и что ретрай Celery сохраняет тот же task_id, так что ключ 
корректен.
"""