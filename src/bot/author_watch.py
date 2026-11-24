import asyncio
from collections import defaultdict
from datetime import datetime
from html import escape
import logging
import re

from aiogram import F
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, or_f
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Message

from src.bot.following import MOSCOW, clear_follow_input, next_follow_check
from src.bot.presentation import NEXT_PAGE, PREVIOUS_PAGE, shorten_label
from src.bot.reader_profiles import clear_profile_input
from src.bot.subscriptions import has_subscription
from src.bot.telegram_delivery import TelegramDeliveryError, telegram_delivery
from src.core.download_queue import QueueFullError
from src.core.limits import ResourceLimitError, run_worker
from src.sources.discovery import DiscoveryError, WorkResult, load_author


logger = logging.getLogger(__name__)
PAGE_SIZE = 8
WATCH_AUTHOR_BUTTON = '🔔 Отслеживать автора'
WATCHED_AUTHORS_BUTTON = '📚 Отслеживаемые авторы'


def subscribe_author(library, user_id, catalog):
    if any(row[2] == catalog.url for row in library.authors(user_id)):
        return 'Ты уже следишь за этим автором. Список — /authors.'
    if not catalog.complete:
        return 'Для отслеживания нужен полный каталог автора. Сейчас Ficbook доступен только частично или достигнут лимит выдачи.'
    if library.add_author(user_id, catalog.url, catalog.title, catalog.works):
        return 'Теперь буду сообщать о новых работах этого автора. Список — /authors.'
    return 'Можно отслеживать до 25 авторов. Управление списком — /authors.'


def _page(library, user_id, page, subscribed):
    authors = library.authors(user_id)
    page = min(page, max(0, (len(authors) - 1) // PAGE_SIZE))
    start = page * PAGE_SIZE
    lines = ['<b>Отслеживаемые авторы Ficbook</b>']
    rows = []
    for index, (key, _, url, name) in enumerate(authors[start:start + PAGE_SIZE], start + 1):
        lines.append(f'{index}. <a href="{escape(url, quote=True)}">{escape(shorten_label(name, 100))}</a>')
        rows.append([InlineKeyboardButton(text=shorten_label(f'Перестать следить · {name}'),
                                          callback_data=f'authors:remove:{page}:{key}')])
    if not authors:
        lines.append('Добавить автора можно из списка его работ. Пришли ссылку на профиль Ficbook.')
    if not subscribed:
        lines.append('Уведомления приостановлены до продления подписки.')
    arrows = []
    if page:
        arrows.append(InlineKeyboardButton(text=PREVIOUS_PAGE, callback_data=f'authors:list:{page - 1}'))
    if start + PAGE_SIZE < len(authors):
        arrows.append(InlineKeyboardButton(text=NEXT_PAGE, callback_data=f'authors:list:{page + 1}'))
    if arrows:
        rows.append(arrows)
    return '\n'.join(lines), InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def register_author_watch(router, download):
    private = F.chat.type == 'private'

    @router.message(private, or_f(Command('followauthor'), F.text == WATCH_AUTHOR_BUTTON))
    async def begin_author_watch(message, analytics_store):
        if not await has_subscription(analytics_store, message.from_user.id):
            await message.answer('Отслеживание авторов доступно по подписке. Подробнее в /subscribe.')
            return
        clear_follow_input(message)
        clear_profile_input(message)
        await message.answer('Пришли ссылку на профиль автора Ficbook. В списке работ нажми «Отслеживать автора».')

    @router.message(private, or_f(Command('authors'), F.text == WATCHED_AUTHORS_BUTTON))
    async def authors(message, analytics_store, download_queues):
        user_id = message.from_user.id
        text, markup = _page(download_queues.saved_jobs.library, user_id, 0,
                             await has_subscription(analytics_store, user_id))
        await message.answer(text, reply_markup=markup, link_preview_options=LinkPreviewOptions(is_disabled=True))

    @router.callback_query(F.data.startswith('authors:'), F.message.chat.type == 'private')
    async def edit_authors(callback, analytics_store, download_queues):
        if not isinstance(callback.message, Message) or callback.message.chat.id != callback.from_user.id:
            await callback.answer('Недоступно.', show_alert=True)
            return
        parts = callback.data.split(':')
        if len(parts) not in {3, 4} or any(not re.fullmatch(r'[0-9]{1,18}', item) for item in parts[2:]):
            await callback.answer('Кнопка устарела.')
            return
        library = download_queues.saved_jobs.library
        user_id = callback.from_user.id
        if parts[1] == 'remove' and len(parts) == 4:
            library.remove_author(user_id, int(parts[3]))
        text, markup = _page(library, user_id, int(parts[2]), await has_subscription(analytics_store, user_id))
        await callback.answer()
        try:
            await callback.message.edit_text(text, reply_markup=markup, link_preview_options=LinkPreviewOptions(is_disabled=True))
        except TelegramBadRequest as error:
            if 'message is not modified' not in error.message.lower():
                raise

    @router.callback_query(F.data.startswith('authorwork:'), F.message.chat.type == 'private')
    async def download_author_work(callback, analytics_store, ficbook_client, admin_chat_id, alert_bot,
                                   download_queues, premium_queue_user_ids):
        index = callback.data.partition(':')[2]
        if (not isinstance(callback.message, Message) or callback.message.chat.id != callback.from_user.id
                or not re.fullmatch(r'[0-9]{1,18}', index)):
            await callback.answer('Недоступно.', show_alert=True)
            return
        row = download_queues.saved_jobs.library.author_work(callback.from_user.id, int(index))
        if row is None:
            await callback.answer('Уведомление устарело.', show_alert=True)
            return
        await callback.answer()
        message = callback.message.model_copy(update={'from_user': callback.from_user}).as_(callback.bot)
        await download(message, ficbook_client, admin_chat_id, alert_bot, analytics_store,
                       download_queues, premium_queue_user_ids, work=WorkResult(row[1], row[0]))


async def check_authors(bot, saved, queues, analytics):
    if saved.paused:
        return
    library = saved.library
    subscribed = {}
    groups = defaultdict(list)
    for key, user_id, url, _ in library.authors():
        if user_id not in subscribed:
            subscribed[user_id] = await has_subscription(analytics, user_id)
        if subscribed[user_id]:
            groups[url].append(key)
    for url, keys in groups.items():
        if saved.paused:
            return
        try:
            catalog = await queues.run_preview(lambda: run_worker(load_author, url))
        except (DiscoveryError, ResourceLimitError, QueueFullError) as error:
            logger.info('Ficbook author check postponed: %s', type(error).__name__)
            continue
        if catalog.complete:
            for key in keys:
                library.update_author(key, catalog.works)
    for user_id, active in subscribed.items():
        if saved.paused:
            return
        if not active or not await has_subscription(analytics, user_id):
            continue
        for key, url, title, author in library.author_notices(user_id):
            text = (f'📚 Новая работа у автора <b>{escape(shorten_label(author, 150))}</b>\n'
                    f'<a href="{escape(url, quote=True)}">{escape(shorten_label(title, 240))}</a>')
            markup = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text='Скачать', callback_data=f'authorwork:{key}'),
            ]])
            try:
                await telegram_delivery.call(bot.id, user_id, lambda: bot.send_message(
                    user_id, text, reply_markup=markup, link_preview_options=LinkPreviewOptions(is_disabled=True)))
            except (TelegramForbiddenError, TelegramBadRequest):
                break
            except (TelegramAPIError, TelegramDeliveryError):
                logger.info('Ficbook author notification postponed')
                break
            library.finish_author_notice(user_id, key)


async def author_watch_loop(bot, saved, queues, analytics):
    while True:
        now = datetime.now(MOSCOW)
        await asyncio.sleep((next_follow_check(now) - now).total_seconds())
        try:
            await check_authors(bot, saved, queues, analytics)
        except Exception:
            logger.exception('Ficbook author checks failed')
