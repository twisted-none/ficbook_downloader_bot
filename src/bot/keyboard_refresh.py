from collections import OrderedDict
from contextvars import ContextVar
import logging

from aiogram.methods import SendDocument, SendMessage
from aiogram.types import Message, ReplyKeyboardMarkup

from src.bot.subscriptions import has_subscription
from src.bot.ui import main_keyboard_for_user


logger = logging.getLogger(__name__)


class KeyboardRefresh:
    """Attach the current menu to a regular reply in the user's private chat."""

    def __init__(self, analytics, admin_chat_id):
        self.analytics = analytics
        self.admin_chat_id = admin_chat_id
        self.user = ContextVar('keyboard_refresh_user', default=None)
        self.updated: OrderedDict[int, None] = OrderedDict()
        self.revision = 0

    def reset(self):
        self.revision += 1
        self.updated.clear()

    async def incoming(self, handler, event, data):
        message = event if isinstance(event, Message) else event.message
        sender = event.from_user
        user = sender.id if (sender and message and message.chat.type == 'private'
                             and message.chat.id == sender.id) else None
        token = self.user.set(user)
        try:
            return await handler(event, data)
        finally:
            self.user.reset(token)

    async def __call__(self, send, bot, method):
        user_id = self.user.get()
        if (user_id is None or not isinstance(method, (SendMessage, SendDocument))
                or method.chat_id != user_id or user_id in self.updated):
            return await send(bot, method)
        markup = method.reply_markup
        if markup is not None and not (
            isinstance(markup, ReplyKeyboardMarkup)
            and any(button.text == '⚙️ Настройки' for row in markup.keyboard for button in row)
        ):
            return await send(bot, method)
        revision = self.revision
        try:
            await has_subscription(self.analytics, user_id)
        except Exception:
            logger.warning('Could not check subscription for keyboard refresh')
            return await send(bot, method)
        updated = method.model_copy(update={'reply_markup': main_keyboard_for_user(user_id, self.admin_chat_id)})
        result = await send(bot, updated)
        if revision == self.revision:
            self.updated[user_id] = None
            if len(self.updated) > 20000:
                self.updated.popitem(last=False)
        return result
