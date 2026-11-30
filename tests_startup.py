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

    async def test_yandex_homework_needs_no_openrouter_key(self):
        await self.run_homework(webhook=False, provider="yandex")

    async def run_homework(self, *, webhook, provider=None):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "agent.db"
            config = MagicMock(
                proxy_url="", bot_token="test-bot-token",
                openrouter_key="" if provider == "yandex" else "test-openrouter-key",
                yandex_key="test-yandex-key", yandex_folder="test-folder",
                admin_id=100, tz=ZoneInfo("UTC"), db_path=path,
            )
            bot = MagicMock()
            bot.get_webhook_info = AsyncMock(return_value=SimpleNamespace(
                url="https://example.invalid/telegram" if webhook else "",
            ))
            bot.get_me = AsyncMock(return_value=SimpleNamespace(username="test_bot"))
            bot.set_my_commands = AsyncMock(return_value=True)
            bot.session.close = AsyncMock()
            dispatcher = MagicMock()
            dispatcher.start_polling = AsyncMock()
            scheduler = MagicMock(running=False)
            flags = {"HOMEWORK_ENABLED": "true", "EDITORIAL_ENABLED": "false"}
            if provider:
                flags["HOMEWORK_LLM_PROVIDER"] = provider
            with (
                patch.dict(os.environ, flags, clear=True),
                patch.object(main, "cfg", config),
                patch.object(main, "setup_logging"),
                patch.object(main, "Bot", return_value=bot),
                patch.object(main, "Dispatcher", return_value=dispatcher),
                patch.object(main, "AsyncIOScheduler", return_value=scheduler),
                patch.object(main, "DB") as editorial_db,
                patch.object(main, "build_llm") as llm,
                patch.object(main, "HomeworkNLP", wraps=main.HomeworkNLP) as nlp,
                patch.object(main, "build_schedule") as editorial_schedule,
            ):
                if webhook:
                    with self.assertRaisesRegex(RuntimeError, "webhook"):
                        await main.main()
                    dispatcher.start_polling.assert_not_awaited()
                    bot.set_my_commands.assert_not_awaited()
                    scheduler.start.assert_not_called()
                    self.assertFalse(path.exists())
                else:
                    await main.main()
                    dispatcher.start_polling.assert_awaited_once()
                    menus = {call.kwargs["scope"].type: call.args[0]
                             for call in bot.set_my_commands.await_args_list}
                    self.assertEqual(
                        {scope: [cmd.command for cmd in menus[scope]]
                         for scope in ("all_group_chats", "all_chat_administrators")},
                        {"all_group_chats": ["task", "edu_tasks"],
                         "all_chat_administrators": ["task", "edu_tasks", "edu_bind"]},
                    )
                    self.assertTrue(all(cmd.description for menu in menus.values() for cmd in menu))
                    self.assertIn("edu_groups", [cmd.command for cmd in menus["chat"]])
                    self.assertNotIn("edu_groups", [cmd.command for cmd in menus["all_private_chats"]])
                    self.assertEqual(
                        [call.args[0].name for call in dispatcher.include_router.call_args_list],
                        ["personal_planner", "homework"],
                    )
                    self.assertEqual(
                        [call.kwargs["id"] for call in scheduler.add_job.call_args_list],
                        ["homework_remind", "personal_remind"],
                    )
                    scheduler.start.assert_called_once()
                    if provider == "yandex":
                        llm.assert_called_once_with("yandex", config.yandex_key)
                        self.assertEqual(nlp.call_args.args[1], "gpt://test-folder/yandexgpt-lite/latest")
                    else:
                        llm.assert_called_once_with("openrouter", config.openrouter_key)
                        self.assertEqual(nlp.call_args.args[1], "openrouter/free")
                    self.assertTrue(path.is_file())
                config.validate.assert_not_called()
                editorial_schedule.assert_not_called()
                editorial_db.assert_not_called()
                bot.session.close.assert_awaited_once()
