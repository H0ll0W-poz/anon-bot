"""Server-owned rewarded postcard views; SDK results never credit the wallet."""

import asyncio
import hmac
import html
import logging
import os
import re
from datetime import timedelta, timezone
from pathlib import Path

import asyncpg
from aiohttp import web
from aiohttp.web_log import AccessLogger


DEFAULT_BLOCK_ID = "64680"
VIEWS_PER_POSTCARD = 3
VIEWS_PER_DAY = 6
VIEW_TIMEOUT = timedelta(seconds=90)
# Distinguish rapid duplicate deliveries from a later legitimate view. Because the
# documented callback has no per-impression ID, delaying cannot prove uniqueness.
REPLAY_COOLDOWN = timedelta(seconds=120)
PRIVATE_HEADERS = {"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"}
ID_PATTERN = re.compile(r"[1-9][0-9]{0,15}\Z")
SECRET_PATTERN = re.compile(r"[A-Fa-f0-9]{64}\Z")
LATEST = """
    SELECT id, expires_at, next_attempt_at, confirmed_at
    FROM moodly_ads.attempts WHERE telegram_id = $1 ORDER BY id DESC LIMIT 1
"""


def configured_block_id():
    block_id = os.getenv("ADSGRAM_BLOCK_ID", DEFAULT_BLOCK_ID)
    return block_id if ID_PATTERN.fullmatch(block_id) else None


def configured_secret():
    if os.getenv("ADSGRAM_ENABLED") != "true" or not configured_block_id():
        return None
    secret = os.getenv("ADSGRAM_CALLBACK_SECRET", "")
    return secret if SECRET_PATTERN.fullmatch(secret) else None


def ads_allowed(user_id):
    if not configured_secret():
        return False
    if os.getenv("ADSGRAM_ALLOW_UNCORRELATED_PUBLIC") == "true":
        return True
    return str(user_id) in {
        item.strip() for item in os.getenv("ADSGRAM_TEST_USER_IDS", "").split(",")
    }


class MoodlyAccessLogger(AccessLogger):
    def log(self, request, response, time):
        # The provider credential is in the callback URL and must not enter logs.
        if not request.path.startswith("/adsgram/reward"):
            super().log(request, response, time)


class Rewards:
    def __init__(self, *, pool, authenticate, bot_username):
        self.pool = pool
        self.authenticate = authenticate
        self.bot_username = bot_username

    def viewer(self, request):
        try:
            return self.authenticate(request.headers.get("X-Telegram-Init-Data", ""))
        except (ValueError, KeyError, TypeError, OverflowError):
            return None

    @staticmethod
    def response(data, status=200):
        return web.json_response(data, status=status, headers=PRIVATE_HEADERS)

    async def page(self, request):
        username = self.bot_username() or ""
        safe_username = username if re.fullmatch(r"[A-Za-z0-9_]{5,32}", username) else ""
        chat_url = html.escape(f"https://t.me/{safe_username}" if safe_username else "", quote=True)
        page = Path(__file__).with_name("adsgram-rewards.html").read_text(encoding="utf-8")
        return web.Response(
            text=page.replace("{{BOT_CHAT_URL}}", chat_url),
            content_type="text/html", headers=PRIVATE_HEADERS,
        )

    @staticmethod
    async def locked_wallet(connection, user_id):
        return await connection.fetchrow("""
            SELECT postcards_balance AS balance
            FROM public.users
            WHERE telegram_id = $1 AND (banned_until IS NULL OR banned_until <= clock_timestamp())
            FOR UPDATE
        """, user_id)

    @staticmethod
    async def counted(connection, user_id, now):
        return await connection.fetchval("""
            SELECT count(*) FROM moodly_ads.attempts
            WHERE telegram_id = $1 AND reward_day = $2 AND confirmed_at IS NOT NULL
        """, user_id, now.astimezone(timezone.utc).date())

    async def summary(self, connection, user_id, wallet, now, latest):
        views = await self.counted(connection, user_id, now)
        waiting = bool(latest and not latest["confirmed_at"] and latest["expires_at"] > now)
        retry_after = int(max(0, (latest["next_attempt_at"] - now).total_seconds() + .999)) if latest else 0
        return {
            "enabled": True,
            "block_id": configured_block_id(),
            "views_today": views,
            "views_per_postcard": VIEWS_PER_POSTCARD,
            "views_limit": VIEWS_PER_DAY,
            "postcards_today": views // VIEWS_PER_POSTCARD,
            "postcards_balance": wallet["balance"],
            "waiting": waiting,
            "retry_after": retry_after,
        }

    async def state(self, request):
        user_id = self.viewer(request)
        if user_id is None:
            return self.response({"enabled": False, "reason": "telegram"})
        if not ads_allowed(user_id):
            return self.response({"enabled": False})
        try:
            async with asyncio.timeout(5), self.pool().acquire() as connection:
                # Read balance and attempt state in one consistent snapshot; no
                # lock is needed for display-only polls while an award commits.
                async with connection.transaction(isolation="repeatable_read", readonly=True):
                    wallet = await connection.fetchrow("""
                        SELECT postcards_balance AS balance FROM public.users
                        WHERE telegram_id = $1 AND (banned_until IS NULL OR banned_until <= clock_timestamp())
                    """, user_id)
                    if wallet is None:
                        return self.response({"enabled": False, "reason": "wallet"})
                    now = await connection.fetchval("SELECT clock_timestamp()")
                    latest = await connection.fetchrow(LATEST, user_id)
                    return self.response(await self.summary(connection, user_id, wallet, now, latest))
        except (TimeoutError, asyncpg.PostgresError, asyncpg.InterfaceError, OSError):
            logging.warning("Не удалось загрузить статус рекламных наград")
            return self.response({"enabled": False, "reason": "unavailable"}, 503)

    async def start(self, request):
        user_id = self.viewer(request)
        if user_id is None:
            return self.response({"enabled": False, "reason": "telegram"}, 401)
        if not ads_allowed(user_id):
            return self.response({"enabled": False}, 404)
        try:
            async with asyncio.timeout(5), self.pool().acquire() as connection:
                async with connection.transaction():
                    wallet = await self.locked_wallet(connection, user_id)
                    if wallet is None:
                        return self.response({"enabled": False, "reason": "wallet"}, 403)
                    now = await connection.fetchval("SELECT clock_timestamp()")
                    latest = await connection.fetchrow(LATEST, user_id)
                    state = await self.summary(connection, user_id, wallet, now, latest)
                    if state["views_today"] >= VIEWS_PER_DAY or state["retry_after"]:
                        return self.response(state, 409)
                    await connection.execute("""
                        INSERT INTO moodly_ads.attempts
                            (telegram_id, started_at, expires_at, next_attempt_at)
                        VALUES ($1, $2, $3, $4)
                    """, user_id, now, now + VIEW_TIMEOUT, now + REPLAY_COOLDOWN)
                    state["waiting"] = True
                    state["retry_after"] = int(REPLAY_COOLDOWN.total_seconds())
                    return self.response(state, 201)
        except (TimeoutError, asyncpg.PostgresError, asyncpg.InterfaceError, OSError):
            logging.warning("Не удалось открыть сессию рекламной награды")
            return self.response({"enabled": False, "reason": "unavailable"}, 503)

    async def callback(self, request):
        expected = configured_secret()
        supplied = request.match_info.get("secret", "")
        if not expected or not SECRET_PATTERN.fullmatch(supplied) or not hmac.compare_digest(supplied, expected):
            return web.Response(status=404, headers=PRIVATE_HEADERS)
        ids = request.query.getall("userid", [])
        if len(ids) != 1 or not ID_PATTERN.fullmatch(ids[0]):
            return web.Response(status=400, headers=PRIVATE_HEADERS)
        user_id = int(ids[0])
        if not ads_allowed(user_id):
            return web.Response(text="ok", headers=PRIVATE_HEADERS)
        try:
            async with asyncio.timeout(5), self.pool().acquire() as connection:
                async with connection.transaction():
                    # Same per-user lock as start(), spending and wallet balance
                    # updates. Verification, count, ledger and award commit together.
                    wallet = await self.locked_wallet(connection, user_id)
                    if wallet is None:
                        return web.Response(text="ok", headers=PRIVATE_HEADERS)
                    now = await connection.fetchval("SELECT clock_timestamp()")
                    latest = await connection.fetchrow(LATEST, user_id)
                    if not latest or latest["confirmed_at"] or latest["expires_at"] <= now:
                        return web.Response(text="ok", headers=PRIVATE_HEADERS)
                    count = await self.counted(connection, user_id, now)
                    if count >= VIEWS_PER_DAY:
                        return web.Response(text="ok", headers=PRIVATE_HEADERS)
                    award = (count + 1) % VIEWS_PER_POSTCARD == 0
                    await connection.execute("""
                        UPDATE moodly_ads.attempts
                        SET confirmed_at = $2, reward_day = $3, postcard_awarded = $4
                        WHERE id = $1
                    """, latest["id"], now, now.astimezone(timezone.utc).date(), award)
                    if award:
                        await connection.execute("""
                            UPDATE public.users SET postcards_balance = postcards_balance + 1
                            WHERE telegram_id = $1
                        """, user_id)
                    return web.Response(text="ok", headers=PRIVATE_HEADERS)
        except (TimeoutError, asyncpg.PostgresError, asyncpg.InterfaceError, OSError):
            logging.warning("Не удалось зачесть рекламный просмотр")
            return web.Response(status=503, headers=PRIVATE_HEADERS)

    def register(self, app):
        app.router.add_get("/postcards/rewards", self.page)
        app.router.add_get("/postcards/rewards/state", self.state, allow_head=False)
        app.router.add_post("/postcards/rewards/start", self.start)
        app.router.add_get("/adsgram/reward/{secret}", self.callback, allow_head=False)
