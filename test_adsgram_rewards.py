import json
import os
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from adsgram_rewards import Rewards


class Ledger:
    """Fake asyncpg connection. Verify through the registered HTTP paths."""

    def __init__(self):
        self.now = datetime(2026, 12, 10, 10, tzinfo=timezone.utc)
        self.attempts = []
        self.balance = 0

    @asynccontextmanager
    async def acquire(self):
        yield self

    @asynccontextmanager
    async def transaction(self, **kwargs):
        yield

    async def fetchrow(self, query, user):
        if "FROM public.users" in query:
            return {"balance": self.balance} if user == 17 else None
        if "ORDER BY id" in query:
            return self.attempts[-1] if self.attempts else None
        raise AssertionError(query)

    async def fetchval(self, query, *args):
        if "clock_timestamp" in query:
            return self.now
        if "count(*)" in query:
            return sum(attempt.get("reward_day") == args[1] for attempt in self.attempts)
        raise AssertionError(query)

    async def execute(self, query, *args):
        if "INSERT INTO moodly_ads.attempts" in query:
            self.attempts.append({"id": len(self.attempts) + 1, "expires_at": args[2],
                                  "next_attempt_at": args[3], "confirmed_at": None})
        elif "UPDATE moodly_ads.attempts" in query:
            assert self.attempts[-1]["id"] == args[0]
            self.attempts[-1].update(confirmed_at=args[1], reward_day=args[2],
                                     postcard_awarded=args[3])
        elif "UPDATE public.users" in query:
            self.balance += 1
        else:
            raise AssertionError(query)


class RewardsTest(unittest.IsolatedAsyncioTestCase):
    secret = "1" * 64

    def setUp(self):
        self.db = Ledger()
        self.app = web.Application()
        Rewards(pool=lambda: self.db, authenticate=int, bot_username=lambda: "test_bot").register(self.app)
        self.env = patch.dict(os.environ, {"ADSGRAM_ENABLED": "true", "ADSGRAM_CALLBACK_SECRET": self.secret,
                                          "ADSGRAM_TEST_USER_IDS": "17"}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)

    async def call(self, method, url, user=None):
        headers = {} if user is None else {"X-Telegram-Init-Data": str(user)}
        request = make_mocked_request(method, url, headers=headers, app=self.app)
        match = await self.app.router.resolve(request)
        request._match_info = match
        if match.http_exception is not None:
            return match.http_exception
        return await match.handler(request)

    async def test_replacement_block_id_is_exposed_only_to_an_allowed_user(self):
        with patch.dict(os.environ, {"ADSGRAM_BLOCK_ID": "73111"}):
            allowed = await self.call("GET", "/postcards/rewards/state", 17)
            disallowed = await self.call("GET", "/postcards/rewards/state", 18)
            self.assertEqual(json.loads(allowed.text)["block_id"], "73111")
            self.assertNotIn("block_id", json.loads(disallowed.text))
        with patch.dict(os.environ, {"ADSGRAM_BLOCK_ID": "int-73111"}):
            response = await self.call("GET", "/postcards/rewards/state", 17)
            self.assertFalse(json.loads(response.text)["enabled"])

    async def start(self, user=17):
        return await self.call("POST", "/postcards/rewards/start", user)

    async def confirm(self, user=17, secret=None):
        return await self.call("GET", f"/adsgram/reward/{secret or self.secret}?userid={user}")

    async def test_disabled_has_no_attempts_and_safe_landing(self):
        os.environ["ADSGRAM_ENABLED"] = "false"
        self.assertEqual((await self.start()).status, 404)
        self.assertEqual((await self.confirm()).status, 404)
        response = await self.call("GET", "/postcards/rewards")
        self.assertEqual(response.status, 200)
        self.assertNotIn(self.secret, response.text)
        self.assertEqual(self.db.attempts, [])

    async def test_telegram_and_provider_credentials_are_required(self):
        self.assertEqual((await self.start(None)).status, 401)
        self.assertEqual((await self.start(29)).status, 404)
        self.assertEqual((await self.confirm()).status, 200)
        self.assertEqual((await self.start()).status, 201)
        self.assertEqual((await self.confirm(secret="2" * 64)).status, 404)
        response = await self.call("GET", f"/adsgram/reward/{self.secret}?userid=17&userid=29")
        self.assertEqual(response.status, 400)
        self.assertIsNone(self.db.attempts[-1]["confirmed_at"])

    async def test_every_third_view_awards_one_and_daily_cap_is_shared(self):
        import json
        for i in range(1, 7):
            self.assertEqual((await self.start()).status, 201)
            self.assertEqual((await self.start()).status, 409)
            self.assertEqual((await self.confirm()).status, 200)
            self.assertEqual((await self.confirm()).status, 200)
            response = await self.call("GET", "/postcards/rewards/state", 17)
            state = json.loads(response.text)
            self.assertEqual((state["views_today"], state["postcards_today"]), (i, i // 3))
            self.assertEqual(self.db.balance, i // 3)
            self.db.now += timedelta(minutes=2)
        self.assertEqual((await self.start()).status, 409)
        self.assertEqual(len([a for a in self.db.attempts if a["postcard_awarded"]]), 2)
        self.db.now += timedelta(days=1)
        self.assertEqual((await self.start()).status, 201)

    async def test_expired_attempt_is_not_credited(self):
        self.assertEqual((await self.start()).status, 201)
        self.db.now += timedelta(seconds=91)
        self.assertEqual((await self.confirm()).status, 200)
        self.assertIsNone(self.db.attempts[-1]["confirmed_at"])
        self.assertEqual(self.db.balance, 0)
        self.assertEqual((await self.start()).status, 409)
        self.db.now += timedelta(seconds=30)
        self.assertEqual((await self.start()).status, 201)
