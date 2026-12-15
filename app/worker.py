import asyncio
import logging
import time

from aiogram import Bot
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from redis.asyncio import Redis
from sqlalchemy import or_, select, update

from . import metrics
from .config import settings
from .db import Alert, Session, User, utcnow
from .i18n import tr
from .middlewares import KILL_KEY
from .parsing import fmt_gwei, fmt_usd
from .prices import PriceError, PriceService

log = logging.getLogger(__name__)
last_success = 0.0


def should_pause_alert(
    is_premium: bool, kind: str, alert_index: int, free_limit: int, premium_limit: int
) -> bool:
    """Return whether an active alert exceeds the user's current entitlement."""
    if kind == "gas" and not is_premium:
        return True
    limit = premium_limit if is_premium else free_limit
    return alert_index > limit


async def _send(bot: Bot, chat_id: int, text: str) -> bool | None:
    """True sent, False user blocked the bot, None transient failure."""
    for _ in range(2):
        try:
            await bot.send_message(chat_id, text)
            return True
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after)
        except TelegramForbiddenError:
            return False
        except Exception:
            log.exception("send failed to %s", chat_id)
            break
    metrics.SEND_ERRORS.inc()
    return None


def _alert_message(kind: str, symbol: str | None, value: float, target: float, alert_id: int, op: str, language: str | None) -> str:
    if kind == "gas":
        return tr(language, "gas_alert", value=fmt_gwei(value), target=target, id=alert_id)
    relation = tr(language, "above" if op == ">" else "below")
    return tr(
        language, "price_alert", symbol=symbol or "CRYPTO", value=fmt_usd(value),
        relation=relation, target=fmt_usd(target), id=alert_id,
    )


def notification_category_filters():
    """Keep configured alert rows dormant while their notification category is disabled."""
    return (
        or_(Alert.kind != "price", User.notify_price_alerts.is_(True)),
        or_(Alert.kind != "gas", User.notify_gas_alerts.is_(True)),
    )

async def check_once(bot: Bot, prices: PriceService, lease_lost: asyncio.Event | None = None) -> None:
    global last_success
    async with Session() as s:
        now = utcnow()
        rows = (await s.execute(
            select(Alert, User.language, User.premium_until, User.id)
            .join(User, User.id == Alert.user_id)
            .where(
                Alert.active.is_(True),
                User.suspended.is_(False),
                or_(Alert.snoozed_until.is_(None), Alert.snoozed_until <= now),
                *notification_category_filters(),
            )
            .order_by(Alert.user_id, Alert.created_at, Alert.id)
        )).all()
        # Preserve alert configurations after Premium expiry, but pause gas alerts and
        # price alerts beyond the Free-plan allowance. Renewal automatically unpauses them.
        price_counts: dict[int, int] = {}
        premium_counts: dict[int, int] = {}
        eligible_rows = []
        for alert, language, premium_until, user_id in rows:
            premium = user_id == settings.owner_id or (premium_until is not None and premium_until > now)
            if premium:
                premium_counts[user_id] = premium_counts.get(user_id, 0) + 1
                alert_index = premium_counts[user_id]
            else:
                if alert.kind == "price":
                    price_counts[user_id] = price_counts.get(user_id, 0) + 1
                alert_index = price_counts.get(user_id, 0)
            should_pause = should_pause_alert(
                premium, alert.kind, alert_index,
                settings.free_alert_limit, settings.premium_alert_limit,
            )
            if alert.entitlement_paused != should_pause:
                alert.entitlement_paused = should_pause
            if not should_pause:
                eligible_rows.append((alert, language))
        await s.commit()
    rows = eligible_rows
    alerts = [row[0] for row in rows]
    languages = {alert.user_id: language for alert, language in rows}
    if not alerts:
        last_success = time.time()
        metrics.LAST_CHECK.set(last_success)
        return

    px = await prices.prices([a.coin_id for a in alerts if a.kind == "price" and a.coin_id])
    gas = None
    if any(a.kind == "gas" for a in alerts):
        try:
            gas = await prices.gas_gwei()
        except PriceError:
            log.warning("gas unavailable this round")

    blocked_users = set()
    for a in alerts:
        if lease_lost is not None and lease_lost.is_set():
            log.warning("stopping alert sends after worker lease loss")
            break
        if a.user_id in blocked_users:
            continue
        value = gas if a.kind == "gas" else px.get(a.coin_id)
        if value is None:
            continue
        if not (value > a.target if a.op == ">" else value < a.target):
            continue
        text = _alert_message(a.kind, a.symbol, value, a.target, a.id, a.op, languages.get(a.user_id))
        ok = await _send(bot, a.user_id, text)
        if ok:
            # Persist each delivery immediately. A later batch failure must not
            # reactivate already-notified alerts and send the same notification again.
            async with Session() as s:
                await s.execute(
                    update(Alert).where(Alert.id == a.id, Alert.active.is_(True))
                    .values(active=False, triggered_at=utcnow())
                )
                await s.commit()
            metrics.ALERTS_FIRED.inc()
        elif ok is False:
            blocked_users.add(a.user_id)
            async with Session() as s:
                await s.execute(update(Alert).where(Alert.user_id == a.user_id).values(active=False))
                await s.execute(update(User).where(User.id == a.user_id).values(blocked=True))
                await s.commit()
        await asyncio.sleep(0.05)  # stay well under Telegram's ~30 msg/s

    last_success = time.time()
    metrics.LAST_CHECK.set(last_success)


# Single-instance host: a local lock prevents overlapping checks without
# burning quota-metered Redis commands every cycle. The kill switch still
# lives in Redis (admin toggles must persist), but is read at most once per
# KILL_CACHE_SECONDS instead of every check, and a Redis blip fails open
# (alerts keep running) rather than killing the worker.
_check_lock = asyncio.Lock()
KILL_CACHE_SECONDS = 900
_kill_cache: tuple[float, bool] = (float('-inf'), False)


async def _killed(redis: Redis) -> bool:
    global _kill_cache
    checked_at, killed = _kill_cache
    if time.monotonic() - checked_at < KILL_CACHE_SECONDS:
        return killed
    try:
        killed = bool(await redis.exists(KILL_KEY))
    except Exception:
        log.warning("kill-switch check failed; assuming not killed")
        killed = False
    _kill_cache = (time.monotonic(), killed)
    return killed


async def _run_check_with_lock(bot: Bot, prices: PriceService, redis: Redis) -> bool:
    """Run one alert check; skip if a previous check is still running."""
    if _check_lock.locked():
        log.debug("skipping alert check; previous check still running")
        return False
    async with _check_lock:
        await check_once(bot, prices)
    return True


async def alert_loop(bot: Bot, prices: PriceService, redis: Redis, stop: asyncio.Event) -> None:
    log.info("alert worker started, every %ss", settings.check_interval)
    while not stop.is_set():
        try:
            if not await _killed(redis):
                await _run_check_with_lock(bot, prices, redis)
        except PriceError as e:
            log.warning("price source error: %s", e)
        except Exception:
            log.exception("alert check crashed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=settings.check_interval)
        except asyncio.TimeoutError:
            pass
    log.info("alert worker stopped")
