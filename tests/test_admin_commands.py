from __future__ import annotations

import unittest
from types import SimpleNamespace

from src.bot.app import _is_admin, _is_admin_callback, _set_bot_commands


class FakeBot:
    def __init__(self) -> None:
        self.calls: list[tuple[list[object], object | None]] = []

    async def set_my_commands(self, commands: list[object], scope: object | None = None) -> None:
        self.calls.append((commands, scope))


class AdminCommandTests(unittest.IsolatedAsyncioTestCase):
    def test_admin_identity_also_requires_the_private_chat(self):
        for chat_id, allowed in [(123, True), (-444, False), (456, False)]:
            user = SimpleNamespace(id=123)
            message = SimpleNamespace(from_user=user, chat=SimpleNamespace(id=chat_id))
            callback = SimpleNamespace(from_user=user, message=message)
            self.assertEqual(_is_admin(message, 123), allowed)
            self.assertEqual(_is_admin_callback(callback, 123), allowed)

    async def test_restricted_commands_are_only_in_admin_scope(self) -> None:
        bot = FakeBot()

        await _set_bot_commands(bot, 123)  # type: ignore[arg-type]

        public = {command.command for command in bot.calls[0][0]}
        admin = {command.command for command in bot.calls[1][0]}
        self.assertNotIn("broadcast", public)
        self.assertNotIn("queue", public)
        self.assertIn("broadcast", admin)
        self.assertIn("queue", admin)
        subscription_commands = {'subhelp', 'substats', 'grant', 'revoke', 'starcheck', 'starrefund'}
        self.assertTrue(subscription_commands <= admin)
        self.assertFalse(subscription_commands & public)
        self.assertEqual(bot.calls[1][1].chat_id, 123)


if __name__ == "__main__":
    unittest.main()
