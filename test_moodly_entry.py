import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp import web
from aiohttp.test_utils import make_mocked_request

# The app's import creates an aiogram Bot object; this credential is a test fixture.
with patch.dict(os.environ, {"BOT_TOKEN": "123456:local-test-only", "WEBHOOK_SECRET": "local-test-only"}):
    import bot as moodly


class MoodlyEntryTest(unittest.IsolatedAsyncioTestCase):
    async def test_public_entry_links_to_the_bot_not_reward_state(self):
        with patch.object(moodly, "bot_username", "moodly_test_bot"):
            result = await moodly.postcard_editor(make_mocked_request("GET", "/postcards"))
        self.assertEqual(result.status, 200)
        self.assertIn('href="https://t.me/moodly_test_bot?start=make_card"', result.text)
        self.assertIn('Создать открытку в Telegram', result.text)
        self.assertNotIn('sad.adsgram.ai', result.text)
        self.assertNotIn('/postcards/rewards/state', result.text)
        self.assertIn('href="/postcards/rewards"', result.text)

    async def test_reward_screen_and_bot_button_are_visible_when_ads_are_off(self):
        with patch.object(moodly, "bot_username", "moodly_test_bot"), patch.dict(
            os.environ, {"RENDER_EXTERNAL_URL": "https://moodly.example", "ADSGRAM_ENABLED": "false"}
        ):
            button = moodly.ad_reward_button()
            page = await moodly.rewards.page(make_mocked_request("GET", "/postcards/rewards"))
        self.assertEqual(button.web_app.url, "https://moodly.example/postcards/rewards?from=bot")
        self.assertIn('id="watch" type="button" disabled aria-describedby="status"', page.text)
        self.assertNotIn('watch.hidden', page.text)

    async def test_existing_draft_still_opens_editor(self):
        result = await moodly.postcard_editor(make_mocked_request("GET", "/postcards?draft=existing"))
        self.assertIsInstance(result, web.FileResponse)

    async def test_deep_link_registers_new_user_and_opens_preview_draft(self):
        message = SimpleNamespace(from_user=SimpleNamespace(id=42, username="sample"),
                                  chat=SimpleNamespace(type="private"), answer=AsyncMock())
        state = SimpleNamespace(clear=AsyncMock(), set_data=AsyncMock())
        register = AsyncMock(return_value={"is_new": True})
        with patch.object(moodly, "register_moodly_user", register), patch.dict(
            os.environ, {"RENDER_EXTERNAL_URL": "https://moodly.example"}
        ):
            await moodly.start_handler(message, SimpleNamespace(args="make_card"), state)
        register.assert_awaited_once_with(42, "sample")
        draft = state.set_data.await_args.args[0]
        self.assertIsNone(draft["recipient_id"])
        self.assertEqual(message.answer.await_count, 2)
        self.assertIs(message.answer.await_args_list[0].kwargs["reply_markup"], moodly.main_menu)
        key = message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
        self.assertEqual(key.web_app.url, f"https://moodly.example/postcards?draft={draft['postcard_draft']}")
