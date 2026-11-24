from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

from aiogram.methods import SendMessage
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message, ReplyKeyboardMarkup

from src.bot.app import on_resume_queue
from src.bot.author_watch import WATCHED_AUTHORS_BUTTON
from src.bot.keyboard_refresh import KeyboardRefresh


class KeyboardRefreshTests(unittest.IsolatedAsyncioTestCase):
    async def test_refresh_uses_only_an_existing_reply_in_the_same_chat(self):
        analytics = SimpleNamespace(subscriptions=SimpleNamespace(active=Mock(return_value=True)))
        refresh = KeyboardRefresh(analytics, 99)
        message = Message.model_validate({'message_id': 1, 'date': 1,
            'chat': {'id': 42, 'type': 'private'}, 'from': {'id': 42, 'is_bot': False, 'first_name': 'Reader'}})
        send = AsyncMock()
        inline = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text='Скачать', callback_data='get')]])

        async def handle(event, data):
            await refresh(send, None, SendMessage(chat_id=42, text='Список', reply_markup=inline))
            await refresh(send, None, SendMessage(chat_id=43, text='Другой чат'))
            await refresh(send, None, SendMessage(chat_id=42, text='Обычный ответ'))
            await refresh(send, None, SendMessage(chat_id=42, text='Следующий ответ'))

        await refresh.incoming(handle, message, {})
        self.assertIs(send.await_args_list[0].args[1].reply_markup, inline)
        self.assertIsNone(send.await_args_list[1].args[1].reply_markup)
        keyboard = send.await_args_list[2].args[1].reply_markup
        self.assertIsInstance(keyboard, ReplyKeyboardMarkup)
        self.assertIn(WATCHED_AUTHORS_BUTTON, {button.text for row in keyboard.keyboard for button in row})
        self.assertIsNone(send.await_args_list[3].args[1].reply_markup)
        analytics.subscriptions.active.assert_called_once_with(42)

        admin = SimpleNamespace(from_user=SimpleNamespace(id=99), chat=SimpleNamespace(id=99), answer=AsyncMock())
        saved = SimpleNamespace(paused=True, resume=Mock())
        await on_resume_queue(admin, 99, SimpleNamespace(saved_jobs=saved), keyboard_refresh=refresh)
        saved.resume.assert_called_once_with()
        self.assertEqual(send.await_count, 4)

        async def reply(event, data):
            await refresh(send, None, SendMessage(chat_id=42, text='Обычный ответ после /resume'))

        await refresh.incoming(reply, message, {})
        self.assertIsInstance(send.await_args.args[1].reply_markup, ReplyKeyboardMarkup)
        self.assertEqual(send.await_count, 5)
