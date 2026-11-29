"""Check the main worker's mode selection without using external services."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import main


class StartupTests(unittest.IsolatedAsyncioTestCase):
    async def test_homework_only_does_not_initialize_editorial_agent(self):
        await self.run_homework(webhook=False)

    async def test_active_webhook_blocks_cutover(self):
        await self.run_homework(webhook=True)

    async def run_homework(self, *, webhook):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "agent.db"
            config = MagicMock(
                proxy_url="", bot_token="test-bot-token", openrouter_key="test-key",
                admin_id=100, tz=ZoneInfo("UTC"), db_path=path,
            )
            bot = MagicMock()
            bot.get_webhook_info = AsyncMock(return_value=SimpleNamespace(
                url="https://example.invalid/telegram" if webhook else "",
            ))
            bot.get_me = AsyncMock(return_value=SimpleNamespace(username="test_bot"))
            bot.session.close = AsyncMock()
            dispatcher = MagicMock()
            dispatcher.start_polling = AsyncMock()
            scheduler = MagicMock(running=False)
            flags = {"HOMEWORK_ENABLED": "true", "EDITORIAL_ENABLED": "false"}
            with (
                patch.dict(os.environ, flags, clear=True),
                patch.object(main, "cfg", config),
                patch.object(main, "setup_logging"),
                patch.object(main, "Bot", return_value=bot),
                patch.object(main, "Dispatcher", return_value=dispatcher),
                patch.object(main, "AsyncIOScheduler", return_value=scheduler),
                patch.object(main, "DB") as editorial_db,
                patch.object(main, "build_llm") as llm,
                patch.object(main, "build_schedule") as editorial_schedule,
            ):
                if webhook:
                    with self.assertRaisesRegex(RuntimeError, "webhook"):
                        await main.main()
                    dispatcher.start_polling.assert_not_awaited()
                    scheduler.start.assert_not_called()
                    self.assertFalse(path.exists())
                else:
                    await main.main()
                    dispatcher.start_polling.assert_awaited_once()
                    dispatcher.include_router.assert_called_once()
                    self.assertEqual(dispatcher.include_router.call_args.args[0].name, "homework")
                    self.assertEqual(scheduler.add_job.call_args.kwargs["id"], "homework_remind")
                    scheduler.start.assert_called_once()
                    llm.assert_called_once_with("openrouter", config.openrouter_key)
                    self.assertTrue(path.is_file())
                config.validate.assert_not_called()
                editorial_schedule.assert_not_called()
                editorial_db.assert_not_called()
                bot.session.close.assert_awaited_once()
