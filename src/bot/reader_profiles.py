from asyncio import to_thread
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from html import escape
import logging
from secrets import token_urlsafe
import re

from aiogram import F
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from src.bot.presentation import format_choice, lookup_result
from src.bot.sessions import ExpiringDict
from src.bot.subscriptions import has_subscription
from src.core.text import is_printable_text
from src.exporters.formats import ALLOWED_FORMATS
from src.storage.analytics import UserDownloadSettings


OPENING = {'default': 'По умолчанию', 'annotation': 'Аннотация', 'contents': 'Оглавление'}
logger = logging.getLogger(__name__)


@dataclass(slots=True)
class Draft:
    token: str
    panel: Message
    formats: tuple[str, ...] = ()
    cover_enabled: bool = True
    opening_page: str = 'default'
    naming: bool = False
    profile_id: int | None = None


@dataclass(slots=True)
class Offer:
    user_id: int
    message: Message
    settings: UserDownloadSettings
    launch: Callable[[Message, UserDownloadSettings, Message], Awaitable[None]]
    prompt_id: int | None = None


_drafts = ExpiringDict(max_entries=1000)
_offers = ExpiringDict(ttl_seconds=600, max_entries=1000)


def clear_profile_input(message):
    return _drafts.pop(message.from_user.id, None) if message.from_user and message.chat.type == 'private' else None


def _markup(*rows):
    return InlineKeyboardMarkup(inline_keyboard=list(rows))


def _button(text, action):
    return InlineKeyboardButton(text=text, callback_data=f'reader:{action}')


def profile_list(library, user_id):
    profiles = library.reader_profiles(user_id)
    text = '<b>Профили читалок</b>\nСохрани форматы, обложку и первую страницу для разных устройств.'
    if not profiles:
        text += '\nУ тебя пока нет профилей.'
    rows = [[_button(name, f'view:{key}')] for key, name, _ in profiles]
    if len(profiles) < 10:
        rows.append([_button('Создать профиль', 'new')])
    rows.append([_button('К настройкам', 'back')])
    return text, _markup(*rows)


def _profile(library, user_id, profile_id):
    return next((row for row in library.reader_profiles(user_id) if row[0] == profile_id), None)


def _detail(profile):
    key, name, options = profile
    formats = ', '.join(value.upper() for value in options['formats'])
    cover = 'С обложкой' if options['cover_enabled'] else 'Без обложки'
    opening = OPENING[options['opening_page']]
    return (f'<b>{escape(name)}</b>\nФорматы — {formats}\n{cover}\nПервая страница — {opening}',
            _markup([_button('Переименовать', f'rename:{key}')], [_button('Удалить', f'delete:{key}')],
                    [_button('К профилям', 'list')]))


def _draft_view(draft):
    def change(label, value):
        return _button(label, f'draft:{draft.token}:{value}')
    formats = [change(format_choice(fmt, fmt in draft.formats), fmt) for fmt in ALLOWED_FORMATS]
    cover = '✅ С обложкой' if draft.cover_enabled else 'Без обложки'
    return ('<b>Новый профиль</b>\nВыбери форматы, обложку и первую страницу.',
            _markup(formats[:3], formats[3:], [change(cover, 'cover')],
                    [change(f'Первая страница · {OPENING[draft.opening_page]}', 'opening')],
                    [change('Далее', 'name'), _button('К профилям', 'list')]))


def _waiting_name(message):
    if not message.from_user or message.chat.type != 'private' or not message.text or message.text.startswith('/'):
        return False
    draft = _drafts.get(message.from_user.id)
    return draft is not None and draft.naming


async def offer_profile(message, url, settings, analytics, queues, initial_status, launch):
    saved = getattr(queues, 'saved_jobs', None)
    if saved is None or not message.from_user or message.chat.type != 'private':
        return False
    user_id = message.from_user.id
    profiles = saved.library.reader_profiles(user_id)
    if not profiles:
        return False
    try:
        if not await has_subscription(analytics, user_id):
            return False
    except Exception:
        logger.warning('Could not load profile eligibility for download', exc_info=True)
        return False
    token = token_urlsafe(8)
    rows = [[_button(name, f'use:{token}:{key}')] for key, name, _ in profiles]
    rows.append([_button('Обычные настройки', f'use:{token}:0'), _button('Отмена', f'use:{token}:cancel')])
    prompt = await lookup_result(message, initial_status,
                                 f'Выбери профиль для этой загрузки.\n{escape(url[:360])}', reply_markup=_markup(*rows))
    _offers[token] = Offer(user_id, message, settings, launch, prompt.message_id)
    return True


def register_reader_profiles(router, open_settings):
    @router.message(_waiting_name)
    async def save_name(message, analytics_store, download_queues):
        user_id = message.from_user.id
        draft = _drafts.get(user_id)
        if not await has_subscription(analytics_store, user_id) or _drafts.get(user_id) is not draft:
            await message.answer('Профили читалок доступны по подписке.')
            return
        name = message.text.strip()
        if not 1 <= len(name) <= 35 or not is_printable_text(name):
            await message.answer('Введи название длиной от 1 до 35 символов в одной строке.')
            return
        library = download_queues.saved_jobs.library
        options = dict(formats=draft.formats, cover_enabled=draft.cover_enabled, opening_page=draft.opening_page)
        if not library.save_reader_profile(user_id, name, options, draft.profile_id):
            await message.answer('Имя уже используется, профиль удалён или достигнут лимит в 10 профилей.')
            return
        _drafts.pop(user_id, None)
        text, markup = profile_list(library, user_id)
        await lookup_result(message, draft.panel, text, reply_markup=markup)

    @router.callback_query(F.data.startswith('reader:'), F.message.chat.type == 'private')
    async def profiles(callback, analytics_store, download_queues, admin_chat_id):
        if not isinstance(callback.message, Message) or callback.from_user.id != callback.message.chat.id:
            await callback.answer('Недоступно.', show_alert=True)
            return
        user_id = callback.from_user.id
        message = callback.message.model_copy(update={'from_user': callback.from_user}).as_(callback.bot)
        parts = callback.data.split(':')
        action = parts[1]
        saved = getattr(download_queues, 'saved_jobs', None)
        if saved is None:
            await callback.answer('Профили временно недоступны.', show_alert=True)
            return
        library = saved.library
        subscribed = await has_subscription(analytics_store, user_id)
        if action == 'use' and len(parts) == 4:
            await _apply_offer(callback, library, user_id, parts[2], parts[3], subscribed)
            return
        if not subscribed:
            await callback.answer('Профили читалок доступны по подписке.', show_alert=True)
            return
        if action == 'back':
            _drafts.pop(user_id, None)
            await callback.answer()
            await open_settings(message, analytics_store, admin_chat_id)
            return
        if action == 'list':
            _drafts.pop(user_id, None)
            result = profile_list(library, user_id)
        elif action == 'new':
            defaults = await to_thread(analytics_store.get_user_download_settings, user_id)
            draft = Draft(token_urlsafe(7), callback.message, defaults.formats, defaults.cover_enabled, defaults.opening_page)
            _drafts[user_id] = draft
            result = _draft_view(draft)
        elif action == 'draft' and len(parts) == 4:
            draft = _drafts.get(user_id)
            if not draft or draft.token != parts[2] or draft.panel.message_id != callback.message.message_id or draft.naming:
                await callback.answer('Настройка устарела.', show_alert=True)
                return
            value = parts[3]
            if value in ALLOWED_FORMATS:
                draft.formats = tuple(fmt for fmt in ALLOWED_FORMATS if (fmt in draft.formats) != (fmt == value))
            elif value == 'cover':
                draft.cover_enabled = not draft.cover_enabled
            elif value == 'opening':
                choices = tuple(OPENING)
                draft.opening_page = choices[(choices.index(draft.opening_page) + 1) % len(choices)]
            elif value == 'name':
                if not draft.formats:
                    await callback.answer('Выбери хотя бы один формат.', show_alert=True)
                    return
                draft.naming = True
            result = (('Введи название профиля. /cancel — отменить.', _markup([_button('К профилям', 'list')]))
                      if draft.naming else _draft_view(draft))
        elif len(parts) == 3 and action in {'view', 'rename', 'delete', 'confirm'} and re.fullmatch(r'[0-9]{1,18}', parts[2]):
            key = int(parts[2])
            profile = _profile(library, user_id, key)
            if profile is None:
                await callback.answer('Профиль уже удалён.', show_alert=True)
                return
            if action == 'rename':
                _drafts[user_id] = Draft('', callback.message, naming=True, profile_id=key)
                result = 'Введи новое название профиля. /cancel — отменить.', _markup([_button('К профилям', 'list')])
            elif action == 'delete':
                result = (f'Удалить профиль «{escape(profile[1])}»?',
                          _markup([_button('Удалить', f'confirm:{key}'), _button('К профилям', 'list')]))
            elif action == 'confirm':
                library.remove_reader_profile(user_id, key)
                result = profile_list(library, user_id)
            else:
                result = _detail(profile)
        else:
            await callback.answer('Кнопка устарела.')
            return
        await callback.answer()
        panel = await lookup_result(message, callback.message, result[0], reply_markup=result[1])
        draft = _drafts.get(user_id)
        if draft and draft.panel.message_id == callback.message.message_id and isinstance(panel, Message):
            draft.panel = panel


async def _apply_offer(callback, library, user_id, token, value, subscribed):
    offer = _offers.get(token)
    if not offer or offer.user_id != user_id or offer.prompt_id != callback.message.message_id:
        await callback.answer('Выбор профиля устарел. Отправь ссылку снова.', show_alert=True)
        return
    settings = offer.settings
    if value not in {'0', 'cancel'}:
        if not subscribed or not re.fullmatch(r'[0-9]{1,18}', value):
            await callback.answer('Выбери обычные настройки для этой загрузки.', show_alert=True)
            return
        profile = _profile(library, user_id, int(value))
        if profile is None:
            await callback.answer('Профиль уже удалён. Можно выбрать обычные настройки.', show_alert=True)
            return
        options = profile[2]
        settings = replace(settings, formats=tuple(options['formats']), cover_enabled=options['cover_enabled'],
                           opening_page=options['opening_page'])
    _offers.pop(token, None)
    await callback.answer()
    if value == 'cancel':
        await callback.message.edit_text('Загрузка отменена.')
        return
    await offer.launch(offer.message, settings, callback.message)
