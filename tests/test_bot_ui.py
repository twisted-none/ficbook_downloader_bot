from __future__ import annotations

import unittest
from types import SimpleNamespace

from src.bot.subscriptions import SUBSCRIPTION_ADMIN_BUTTON
from src.bot.author_watch import WATCH_AUTHOR_BUTTON, WATCHED_AUTHORS_BUTTON
from src.bot.presentation import shorten_label
from src.core.text import is_printable_text
from src.bot.ui import (
    WELCOME_TEXT, active_download_status, duration_text, main_keyboard, main_keyboard_for_message,
    queue_status, sending_status,
)


class BotUiTests(unittest.TestCase):
    def test_text_supports_apostrophes_rtl_and_complete_emoji_sequences(self):
        self.assertTrue(is_printable_text("O'Neil · שלום · 👩🏽‍💻 · 🇬🇧"))
        for emoji in ['👩🏽‍💻', '🇬🇧', '❤️', 'א\u05b8']:
            for position in range(1, len(emoji)):
                prefix = 'a' * (63 - position)
                self.assertEqual(shorten_label(prefix + emoji + 'שלום'), prefix + '…')

    def test_admin_commands_are_only_on_admin_keyboard(self) -> None:
        user_buttons = {button.text for row in main_keyboard().keyboard for button in row}
        admin_buttons = {button.text for row in main_keyboard(is_admin=True).keyboard for button in row}

        self.assertNotIn("/broadcast", user_buttons)
        self.assertNotIn("/queue", user_buttons)
        self.assertIn("/broadcast", admin_buttons)
        self.assertIn("/queue", admin_buttons)
        self.assertIn(SUBSCRIPTION_ADMIN_BUTTON, admin_buttons)
        self.assertNotIn(SUBSCRIPTION_ADMIN_BUTTON, user_buttons)
        self.assertIn('/substats', admin_buttons)
        self.assertNotIn('/substats', user_buttons)
        group_message = SimpleNamespace(from_user=SimpleNamespace(id=123), chat=SimpleNamespace(id=-42))
        group_keyboard = main_keyboard_for_message(group_message, 123)
        group_buttons = {button.text for row in group_keyboard.keyboard for button in row}
        self.assertNotIn(SUBSCRIPTION_ADMIN_BUTTON, group_buttons)
        self.assertNotIn('/substats', group_buttons)

    def test_premium_admin_buttons_follow_the_entire_subscriber_keyboard(self):
        subscriber_rows = main_keyboard(has_search=True).keyboard
        admin_rows = main_keyboard(is_admin=True, has_search=True).keyboard
        self.assertEqual(admin_rows[:len(subscriber_rows)], subscriber_rows)
        self.assertIn([WATCH_AUTHOR_BUTTON, WATCHED_AUTHORS_BUTTON],
                      [[button.text for button in row] for row in subscriber_rows])

    def test_welcome_mentions_ao3_and_free_litnet_books(self) -> None:
        self.assertIn("Ficbook, Fikbooks, AO3, Wattpad, Hogwartsnet", WELCOME_TEXT)
        self.assertIn("RanobeLIB", WELCOME_TEXT)
        self.assertIn("бесплатные книги Litnet", WELCOME_TEXT)
        self.assertIn("Платные книги Litnet бот не скачивает", WELCOME_TEXT)
        self.assertIn("https://t.me/ficbook_downloader_bot_updates", WELCOME_TEXT)

    def test_queue_status_shows_position_without_total(self) -> None:
        text = queue_status(("fb2", "epub"), 3, 429 * 60)

        self.assertIn("Место в очереди: 3.", text)
        self.assertNotIn("3/", text)
        self.assertIn("Примерное ожидание: 7 часов 9 минут.", text)
        self.assertIn("\n\nФорматы: FB2, EPUB.", text)

    def test_queue_status_explains_ficbook_outage(self) -> None:
        text = queue_status(("fb2",), 3, 240, ficbook_unavailable=True)

        self.assertIn("Место в очереди: 3.", text)
        self.assertIn("до восстановления Ficbook", text)
        self.assertIn("Фанфик скачается, как только сайт снова заработает", text)

    def test_duration_uses_russian_plural_forms(self) -> None:
        cases = {
            60: "1 минута",
            120: "2 минуты",
            300: "5 минут",
            660: "11 минут",
            1260: "21 минута",
            3600: "1 час",
            7320: "2 часа 2 минуты",
        }
        for seconds, expected in cases.items():
            with self.subTest(seconds=seconds):
                self.assertEqual(duration_text(seconds), expected)

    def test_active_and_sending_status_use_five_circles(self) -> None:
        active = active_download_status(("pdf",), 40)
        sending = sending_status(("pdf",))

        self.assertEqual(active.count("🟢"), 2)
        self.assertIn("Ваш фанфик скачивается...", active)
        self.assertEqual(sending.count("🟢"), 5)
        self.assertIn("100%", sending)
        self.assertIn("Отправляем...", sending)


if __name__ == "__main__":
    unittest.main()
