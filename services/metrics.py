import time
from collections import Counter
from dataclasses import dataclass

from loguru import logger
from redis.asyncio import Redis
from redis.exceptions import RedisError

from services.analysis_cache import get_worker_cache_service

METRICS_TTL = 8 * 24 * 3600


@dataclass(frozen=True)
class Sample:
    name: str
    labels: dict[str, str]
    value: int


def _clean(v: object) -> str:
    return str(v).replace("|", "_").replace("=", "_")[:40]


def _field(name: str, labels: dict) -> str:
    return "|".join([name, *(f"{k}={_clean(v)}" for k, v in sorted(labels.items()))])


def _parse(field: str, value: int) -> Sample:
    name, *rest = field.split("|")
    return Sample(name, dict(p.split("=", 1) for p in rest if "=" in p), value)


def total(samples: list[Sample], name: str, **where: str) -> int:
    return sum(s.value for s in samples
               if s.name == name and all(s.labels.get(k) == v for k, v in where.items()))


class Metrics:
    """Hourly counters stored in a single hash, keyed by the hour. Do not include user IDs in the keys:
    the number of combinations must be limited."""

    def __init__(self, redis: Redis, prefix: str = "metrics") -> None:
        self._r = redis
        self._prefix = prefix

    def _key(self, ts: float) -> str:
        return f"{self._prefix}:{time.strftime('%Y%m%d%H', time.gmtime(ts))}"

    async def incr(self, name: str, amount: int = 1, **labels: object) -> None:
        """Telemetry should not break the main workflow, so we swallow Redis errors."""
        key = self._key(time.time())
        try:
            async with self._r.pipeline(transaction=False) as pipe:
                pipe.hincrby(key, _field(name, labels), amount) # noqa
                pipe.expire(key, METRICS_TTL) # noqa
                await pipe.execute()
        except RedisError as exc:
            logger.debug("metric {n} dropped: {e}", n=name, e=exc)


    async def snapshot(self, buckets: int = 2) -> list[Sample]:
        """
Current and previous hourly buckets. Redis throws an error:
        for /health, "no data" and "no traffic" are different things."""
        now, totals = time.time(), Counter()
        for i in range(buckets):
            for f, v in (await self._r.hgetall(self._key(now - i * 3600))).items():
                totals[f.decode() if isinstance(f, bytes) else f] += int(v)
        return [_parse(f, v) for f, v in totals.items()]



async def metrics_hook(name: str, **labels: str) -> None:
    await Metrics(get_worker_cache_service().client).incr(name, **labels)