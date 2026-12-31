import asyncio
import time
from dataclasses import dataclass
from datetime import timedelta
from html import escape

from redis.asyncio import Redis
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import MAX_EVENT_ATTEMPTS
from core.models.billing import PaymentEvent, RefundRequest, RefundStatus
from services.billing.utils import utcnow
from services.metrics import total, Metrics

PROCESSING_TIMEOUT = timedelta(minutes=2)
QUEUE_WARN = 50
STALE_EVENT_MINUTES = 5
ICON = {"ok": "✅", "warn": "⚠️", "fail": "🔴"}
_ORDER = {"ok": 0, "warn": 1, "fail": 2}


@dataclass(frozen=True)
class Line:
    level: str          # ok | warn | fail
    title: str
    detail: str


async def _run(title: str, fn, timeout: float = 3.0) -> list[Line]:
    """
A failed check is an expected outcome, not an exception: /health is designed to work precisely when something is broken."""
    try:
        return await asyncio.wait_for(fn(), timeout)
    except Exception as exc:  # noqa: PIE786 boundary: convert a validation failure into a report string
        return [Line("fail", title, f"check failed: {type(exc).__name__}")]


async def check_db_and_billing(session: AsyncSession) -> list[Line]:
    t0 = time.perf_counter()
    await session.execute(text("SELECT 1"))
    ms = (time.perf_counter() - t0) * 1000
    lines = [Line("warn" if ms > 200 else "ok", "Database", f"{ms:.0f} ms")]

    now = utcnow()
    stuck = await session.scalar(select(func.count()).select_from(PaymentEvent).where(
        PaymentEvent.processed_at.is_(None), PaymentEvent.attempts >= MAX_EVENT_ATTEMPTS)) or 0
    stale = await session.scalar(select(func.count()).select_from(PaymentEvent).where(
        PaymentEvent.processed_at.is_(None), PaymentEvent.attempts < MAX_EVENT_ATTEMPTS,
        PaymentEvent.received_at < now - timedelta(minutes=STALE_EVENT_MINUTES))) or 0
    lines.append(Line("fail" if stuck else "warn" if stale else "ok", "Payment events",
                      f"stuck: {stuck}, waiting >{STALE_EVENT_MINUTES} min: {stale}"))

    pending, oldest = (await session.execute(
        select(func.count(), func.min(RefundRequest.created_at)).where(
            RefundRequest.status == RefundStatus.PENDING))).one()
    hung = await session.scalar(select(func.count()).select_from(RefundRequest).where(
        RefundRequest.status == RefundStatus.PROCESSING,
        RefundRequest.decided_at < now - PROCESSING_TIMEOUT)) or 0
    age = f", oldest {(now - oldest).total_seconds() / 3600:.1f} h" if oldest else ""
    lines.append(Line("fail" if hung else "warn" if pending else "ok", "Refunds",
                      f"pending: {pending}{age}, hung processing: {hung}"))
    return lines



async def check_redis(redis: Redis) -> list[Line]:
    t0 = time.perf_counter()
    await redis.ping()
    return [Line("ok", "Redis", f"{(time.perf_counter() - t0) * 1000:.0f} ms")]


async def check_queue(broker: Redis, celery_app) -> list[Line]:

    waiting = await broker.llen("celery")
    in_flight = await broker.hlen("unacked")        # are executed or preloaded by workers
    workers = await asyncio.to_thread(lambda: celery_app.control.inspect(timeout=1.0).ping() or {})
    lines = [Line("warn" if waiting > QUEUE_WARN else "ok", "Queue",
                  f"waiting: {waiting}, in flight: {in_flight}"),
             Line("ok" if workers else "fail", "Workers", f"online: {len(workers)}")]
    return lines


async def check_webhook(bot) -> list[Line]:
    info = await bot.get_webhook_info()
    if not info.url:
        return [Line("ok", "Telegram", "polling mode")]
    level, extra = "ok", ""
    if info.last_error_date and utcnow() - info.last_error_date < timedelta(hours=1):
        level, extra = "warn", f", last error: {(info.last_error_message or '')[:80]}"
    if info.pending_update_count > 20:
        level = "warn"
    return [Line(level, "Webhook", f"pending: {info.pending_update_count}{extra}")]


async def check_ai(metrics: Metrics) -> list[Line]:
    s = await metrics.snapshot(buckets=2)
    ok_p = total(s, "ai_call", position="primary", outcome="ok")
    ok_f = total(s, "ai_call", position="fallback", outcome="ok")
    fail_p = total(s, "ai_call", position="primary", outcome="fail")
    errors = total(s, "ai_call", outcome="error")
    served = ok_p + ok_f
    if served == 0 and fail_p == 0:
        return [Line("ok", "AI", "no traffic in the last ~2 h")]
    share = f"{ok_f * 100 // served}%" if served else "n/a"
    level = "fail" if served == 0 else "warn" if (ok_f or fail_p) else "ok"
    return [Line(level, "AI providers",
                 f"primary ok: {ok_p}, fallback ok: {ok_f} ({share} on fallback), "
                 f"primary failures: {fail_p}, request errors: {errors}")]



async def collect_health(*, session, cache_redis, broker, metrics, bot, celery_app) -> list[Line]:
    groups = await asyncio.gather(
        _run("Database", lambda: check_db_and_billing(session)),    # одна сессия, поэтому проверки последовательные
        _run("Redis", lambda: check_redis(cache_redis)),
        _run("Queue", lambda: check_queue(broker, celery_app), timeout=4.0),
        _run("Telegram", lambda: check_webhook(bot)),
        _run("AI", lambda: check_ai(metrics)),
    )
    return [line for g in groups for line in g]



def format_health(lines: list[Line]) -> str:
    worst = max(lines, key=lambda l: _ORDER[l.level]).level
    head = {"ok": "All systems normal", "warn": "Attention needed", "fail": "Problems detected"}[worst]
    body = [f"{ICON[l.level]} <b>{escape(l.title)}</b>: {escape(l.detail)}" for l in lines]
    return "\n".join([f"{ICON[worst]} <b>{head}</b>", "", *body])