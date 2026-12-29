"""Follow setup, library management and scheduled checks."""

import asyncio
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from html import escape
import logging
import re
from secrets import token_urlsafe
from urllib.parse import parse_qsl, urlencode, urlsplit

from aiogram import F
from aiogram.filters import Command, or_f
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from src.bot.sessions import ExpiringDict
from src.bot.presentation import (NEXT_PAGE, PREVIOUS_PAGE, clear_lookup_status, format_choice,
                                  lookup_result, lookup_status, shorten_label)
from src.bot.subscriptions import has_subscription
from src.core.download_queue import AO3ReadPausedError, QueueFullError
from src.core.limits import ResourceLimitError, run_worker
from src.exporters.formats import ALLOWED_FORMATS
from src.sources.ficbook import FicbookError
from src.sources.registry import is_supported_source, is_supported_story_url, normalize_url, site_key
from src.sources.share_links import extract_download_url


FOLLOW_BUTTON = '🔔 Отслеживать работу'
FOLLOWING_BUTTON = '📚 Отслеживаемые работы'
MODES = {'separate': 'Каждую новую главу отдельно', 'batch': 'Все новые главы одним файлом',
         'complete': 'Полную работу после завершения'}
MOSCOW = timezone(timedelta(hours=3))
_drafts = ExpiringDict(max_entries=500)
_COMPLETE = {'complete', 'completed', 'finished', 'завершён', 'завершен', 'завершена', 'закончен', 'закончена'}
_PAGE_SIZE = 8
logger = logging.getLogger(__name__)


class FollowDeliveryPaused(Exception):
    """A queued follow update stopped before delivery."""


@dataclass(slots=True)
class Draft:
    token: str
    stage: str
    url: str = ''
    title: str = ''
    author: str = ''
    status: str = ''
    current: tuple[str, ...] = ()
    formats: tuple[str, ...] = ()
    cover_enabled: bool = True
    opening_page: str = 'default'
    initial: bool = False
    mode: str = 'batch'
    edit_id: int | None = None


def clear_follow_input(message):
    return _drafts.pop(message.from_user.id, None) if message.from_user else None


def _waiting_url(message):
    if not message.from_user or message.chat.type != 'private' or not message.text or message.text.startswith('/'):
        return False
    draft = _drafts.get(message.from_user.id)
    return draft is not None and draft.stage == 'url'


def follow_url(url):
    url = normalize_url(url)
    key, parts = site_key(url), urlsplit(url)
    if key == 'archiveofourown.org' and (match := re.match(r'/works/([1-9][0-9]*)(?:/|$)', parts.path)):
        return f'https://archiveofourown.org/works/{match[1]}'
    if key == 'www.wattpad.com' and (match := re.match(r'/story/([1-9][0-9]*)(?:-|/|$)', parts.path)):
        return f'https://www.wattpad.com/story/{match[1]}'
    return url


def chapter_keys(preview):
    unique = {}
    for chapter in preview.chapters:
        source = chapter.source_id or f'index:{chapter.index}'
        if source.startswith(('https://', 'http://')):
            parts = urlsplit(source)
            keys = [(name, value) for name, value in parse_qsl(parts.query) if name in {'chapter', 'c'}]
            fragment = parts.fragment if re.fullmatch(r'chapter-[0-9]+', parts.fragment) else ''
            source = parts.path.rstrip('/')
            if keys:
                source += '?' + urlencode(keys)
            if fragment:
                source += '#' + fragment
        key = sha256(source.encode()).hexdigest()[:32]
        unique.setdefault(key, chapter.index)
    return unique


def plan_updates(subscription, preview):
    """Each item contains the current chapter indexes and their durable identities."""
    current = chapter_keys(preview)
    if not current:
        return []
    mode = subscription['options']['mode']
    confirmed_complete = preview.status.strip().casefold() in _COMPLETE
    if subscription['options'].get('initial_pending'):
        return [(None, tuple(current), mode == 'complete' and confirmed_complete)]
    if mode == 'complete':
        complete = not subscription['completed'] and confirmed_complete
        return [(None, tuple(current), True)] if complete else []
    seen = set(subscription['seen'])
    remaining = [(key, index) for key, index in current.items() if key not in seen]
    if mode == 'separate':
        return [({index}, (key,), False) for key, index in remaining]
    return [({index for _, index in remaining}, tuple(key for key, _ in remaining), False)] if remaining else []


def _option(text, action, value=''):
    return InlineKeyboardButton(text=text, callback_data=f'follow:{action}:{value}')


def _markup(rows):
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _wizard(draft):
    label = f'<b>{escape(shorten_label(draft.title, 180))}</b>\n{escape(shorten_label(draft.author, 150))}\n\n'
    action = lambda name: f'{draft.token}:{name}'
    if draft.stage == 'formats':
        choices = [_option(format_choice(fmt, fmt in draft.formats), 'draft', action(fmt))
                   for fmt in ALLOWED_FORMATS]
        text, rows = 'В каких форматах присылать работу?', [choices[:3], choices[3:],
                     [_option('Далее', 'draft', action('formats'))]]
    elif draft.stage == 'initial':
        text, rows = 'Скачать доступные главы сейчас?', [[_option('Да', 'draft', action('yes')),
                                                         _option('Нет', 'draft', action('no'))]]
    else:
        text = 'Как присылать обновления?'
        rows = [[_option(label, 'draft', action(mode))] for mode, label in MODES.items()]
    return label + text, _markup(rows)


def _list_page(library, user_id, page, *, subscribed=True):
    follows = library.follows(user_id)
    page = min(max(0, page), max(0, (len(follows) - 1) // _PAGE_SIZE))
    start = page * _PAGE_SIZE
    rows = [[_option(shorten_label(row['title'], 55) + (' · пауза' if row['paused'] else ''), 'view', row['id'])]
            for row in follows[start:start + _PAGE_SIZE]]
    arrows = []
    if page:
        arrows.append(_option(PREVIOUS_PAGE, 'list', page - 1))
    if start + _PAGE_SIZE < len(follows):
        arrows.append(_option(NEXT_PAGE, 'list', page + 1))
    if arrows:
        rows.append(arrows)
    if subscribed:
        rows.append([_option(FOLLOW_BUTTON, 'new')])
    text = '<b>Отслеживаемые работы</b>\nВыбери работу.' if follows else (
        '<b>Отслеживаемые работы</b>\nТы пока не отслеживаешь работы.')
    if not subscribed:
        text += '\n\nПроверки приостановлены до продления подписки. Подробнее в /subscribe.'
    text += '\nАвторы Ficbook — /authors.'
    return text, _markup(rows) if rows else None


def _detail(row):
    state = 'На паузе' if row['paused'] else 'Полная работа доставлена' if row['completed'] else row['status']
    if not state and row['options']['mode'] == 'complete':
        state = 'Жду подтверждения завершения на сайте'
    text = (f'<b>{escape(shorten_label(row["title"], 180))}</b>\n{escape(state or "Отслеживается")}\n'
            f'{escape(MODES[row["options"]["mode"]])}\n'
            + ', '.join(value.upper() for value in row['options']['formats']))
    return text, _markup([
        [_option('Настроить форматы и режим', 'edit', row['id'])],
        [_option('Возобновить' if row['paused'] else 'Пауза', 'pause', row['id']),
         _option('Убрать', 'remove', row['id'])],
        [_option('← Отслеживаемые работы', 'list', 0)],
    ])


async def _probe(queues, client, url, *, user_id=None):
    async def fetch():
        return await run_worker(client.preview, url)
    site = site_key(url)
    if site == 'archiveofourown.org':
        return await queues.run_preview(lambda: queues.run_ao3_read(fetch), user_id=user_id)
    if site == 'ranobelib.me':
        return await queues.run_preview(lambda: queues.run_ranobelib_read(fetch), user_id=user_id)
    return await queues.run_preview(fetch, user_id=user_id)


def register_follow_handlers(router):
    private = F.chat.type == 'private'

    async def begin(message, user_id, analytics_store):
        if not await has_subscription(analytics_store, user_id):
            await message.answer('Отслеживание работ доступно по подписке. Подробнее в /subscribe.')
            return
        _drafts[user_id] = Draft(token_urlsafe(7), 'url')
        await message.answer('Пришли ссылку на произведение, за которым хочешь следить. /cancel — отменить.')

    @router.message(private, or_f(Command('follow'), F.text.in_({FOLLOW_BUTTON, '🔔 Follow Story'})))
    async def start(message, analytics_store):
        await begin(message, message.from_user.id, analytics_store)

    @router.message(private, or_f(Command('following'), F.text.in_({FOLLOWING_BUTTON, '📚 Following'})))
    async def following(message, download_queues, analytics_store):
        user_id = message.from_user.id
        text, markup = _list_page(download_queues.saved_jobs.library, user_id, 0,
                                  subscribed=await has_subscription(analytics_store, user_id))
        await message.answer(text, reply_markup=markup)

    @router.message(_waiting_url)
    async def read_url(message, analytics_store, download_queues, ficbook_client):
        user_id = message.from_user.id
        draft = _drafts.get(user_id)
        if not draft or draft.stage != 'url':
            return
        draft.stage = 'loading'
        status = None
        try:
            if not await has_subscription(analytics_store, user_id):
                clear_follow_input(message)
                await message.answer('Отслеживание работ доступно по подписке.')
                return
            url = extract_download_url(message.text)
            if not url or not is_supported_story_url(url):
                raise ValueError('Пришли ссылку на отдельное произведение.')
            url = follow_url(url)
            if any(row['url'] == url for row in download_queues.saved_jobs.library.follows(user_id)):
                raise ValueError('Ты уже отслеживаешь эту работу. Открой /following, чтобы изменить настройки.')
            status = await lookup_status(message, 'Загружаю сведения о работе и список глав…')
            preview = await _probe(download_queues, ficbook_client, url, user_id=user_id)
            settings = await asyncio.to_thread(analytics_store.get_user_download_settings, user_id)
            if not preview.chapters:
                raise ValueError('Пока не удалось получить список глав этой работы.')
            if _drafts.get(user_id) is not draft:
                await clear_lookup_status(status)
                return
            if site_key(url) == 'www.wattpad.com' and site_key(preview.source_url) == 'www.wattpad.com':
                url = follow_url(preview.source_url)
                if any(row['url'] == url for row in download_queues.saved_jobs.library.follows(user_id)):
                    raise ValueError('Ты уже отслеживаешь эту работу. Открой /following, чтобы изменить настройки.')
            draft.url, draft.title, draft.author = url, preview.title, preview.author
            draft.current, draft.status = tuple(chapter_keys(preview)), preview.status
            draft.formats, draft.cover_enabled, draft.opening_page = settings.formats, settings.cover_enabled, settings.opening_page
            draft.stage = 'formats'
            text, markup = _wizard(draft)
            await lookup_result(message, status, text, reply_markup=markup)
        except (FicbookError, QueueFullError, ResourceLimitError, AO3ReadPausedError, ValueError) as error:
            if _drafts.get(user_id) is draft:
                draft.stage = 'url'
                await lookup_result(message, status, escape(getattr(error, 'user_message', None) or str(error)))
            else:
                await clear_lookup_status(status)

    @router.callback_query(F.data.startswith('follow:'))
    async def select(callback, analytics_store, download_queues, enqueue_follow=None):
        if not isinstance(callback.message, Message) or callback.message.chat.id != callback.from_user.id:
            await callback.answer()
            return
        parts = callback.data.split(':', 2)
        if len(parts) != 3:
            await callback.answer()
            return
        _, action, value = parts
        user_id = callback.from_user.id
        library = download_queues.saved_jobs.library
        if action == 'new':
            await callback.answer()
            await begin(callback.message, user_id, analytics_store)
            return
        if action == 'draft':
            result = await _draft_action(value, user_id, analytics_store, library, enqueue_follow, callback)
            if result is None:
                return
        else:
            if not re.fullmatch(r'[0-9]{1,18}', value):
                await callback.answer()
                return
            index = int(value)
            result = await _manage(action, index, user_id, analytics_store, library, callback)
            if result is None:
                return
        await callback.answer()
        await callback.message.edit_text(result[0], reply_markup=result[1])


async def _manage(action, index, user_id, analytics, library, callback):
    if action == 'list':
        return _list_page(library, user_id, index, subscribed=await has_subscription(analytics, user_id))
    row = library.follow(index, user_id)
    if row is None:
        await callback.answer('Эта работа уже удалена.', show_alert=True)
        return None
    if action == 'view':
        return _detail(row)
    if action == 'remove':
        library.remove_follow(index, user_id)
        return _list_page(library, user_id, 0, subscribed=await has_subscription(analytics, user_id))
    if action == 'pause':
        library.edit_follow(index, user_id, paused=not row['paused'])
        return _detail(library.follow(index, user_id))
    if action == 'edit' and await has_subscription(analytics, user_id):
        options = row['options']
        draft = Draft(token_urlsafe(7), 'formats', url=row['url'], title=row['title'], edit_id=index,
                      formats=tuple(options['formats']), cover_enabled=options['cover_enabled'],
                      opening_page=options['opening_page'], mode=options['mode'])
        _drafts[user_id] = draft
        return _wizard(draft)
    await callback.answer('Настройка доступна по подписке.', show_alert=True)
    return None


async def _draft_action(value, user_id, analytics, library, enqueue, callback):
    token, _, action = value.partition(':')
    draft = _drafts.get(user_id)
    if not draft or draft.token != token or not await has_subscription(analytics, user_id) or _drafts.get(user_id) is not draft:
        await callback.answer('Настройка истекла или подписка недоступна.', show_alert=True)
        return None
    if draft.stage == 'formats':
        if action in ALLOWED_FORMATS:
            draft.formats = tuple(fmt for fmt in ALLOWED_FORMATS
                                  if (fmt in draft.formats) != (fmt == action))
        elif action == 'formats' and draft.formats:
            draft.stage = 'mode' if draft.edit_id is not None else 'initial'
        elif action == 'formats':
            await callback.answer('Выбери хотя бы один формат.', show_alert=True)
            return None
    elif draft.stage == 'initial' and action in {'yes', 'no'}:
        draft.initial, draft.stage = action == 'yes', 'mode'
    elif draft.stage == 'mode' and action in MODES:
        _drafts.pop(user_id, None)
        options = dict(formats=draft.formats, cover_enabled=draft.cover_enabled,
                       opening_page=draft.opening_page, mode=action)
        if draft.edit_id is not None:
            row = library.follow(draft.edit_id, user_id)
            if not row:
                return _list_page(library, user_id, 0)
            options.update(initial_pending=row['options'].get('initial_pending', False))
            library.edit_follow(draft.edit_id, user_id, options=options,
                                completed=False if action != 'complete' else None)
            return _detail(library.follow(draft.edit_id, user_id))
        if len(library.follows(user_id)) >= 100:
            await callback.answer('Можно отслеживать до 100 работ.', show_alert=True)
            return None
        options['initial_pending'] = draft.initial
        follow_id = library.add_follow(user_id, draft.url, shorten_label(draft.title, 180), options, draft.current, draft.status)
        if follow_id is not None and draft.initial and enqueue is not None:
            row = library.follow(follow_id, user_id)
            enqueued = enqueue(row, None, draft.current, action == 'complete' and draft.status.casefold() in _COMPLETE)
            if not enqueued:
                return ('Работа добавлена в список отслеживаемых. Бот попробует поставить начальную загрузку в очередь при следующей проверке.',
                        _markup([[_option(FOLLOWING_BUTTON, 'list', 0)]]))
        row = library.follow(follow_id, user_id) if follow_id is not None else None
        return _detail(row) if row else _list_page(library, user_id, 0)
    return _wizard(draft)


def next_follow_check(now):
    now = now.astimezone(MOSCOW)
    for hour in (9, 21):
        check = now.replace(hour=hour, minute=0, second=0, microsecond=0)
        if check > now:
            return check
    return (now + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)


async def check_follows(saved, queues, client, analytics, enqueue):
    if saved.paused:
        return
    active = {}
    pending = {job.payload['follow']['id'] for job in saved.entries.values() if job.payload.get('follow')}
    groups = defaultdict(list)
    for row in saved.library.follows():
        if not is_supported_source(row['url']):
            continue
        user_id = row['user_id']
        if user_id not in active:
            active[user_id] = await has_subscription(analytics, user_id)
        if active[user_id] and row['id'] not in pending:
            groups[row['url']].append(row)
    for url, rows in groups.items():
        if saved.paused:
            return
        try:
            preview = await _probe(queues, client, url)
        except (FicbookError, ResourceLimitError, QueueFullError, AO3ReadPausedError) as error:
            logger.info('Follow check delayed site=%s reason=%s', site_key(url), type(error).__name__)
            continue
        for old in rows:
            row = saved.library.follow(old['id'], old['user_id'])
            if row is None or row['paused'] or row['completed']:
                continue
            saved.library.edit_follow(row['id'], row['user_id'], status=preview.status)
            for indexes, keys, completed in plan_updates(row, preview):
                if not enqueue(row, indexes, keys, completed):
                    break


async def follow_loop(saved, queues, client, analytics, enqueue, restore):
    while True:
        now = datetime.now(MOSCOW)
        await asyncio.sleep((next_follow_check(now) - now).total_seconds())
        try:
            restore()
            await check_follows(saved, queues, client, analytics, enqueue)
        except Exception:
            logger.exception('Following check failed')
