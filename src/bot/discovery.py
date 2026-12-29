import asyncio
from itertools import zip_longest
from dataclasses import dataclass, field
from html import escape
import logging
from secrets import token_urlsafe

from aiogram import F
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Message

from src.bot.ficbook_search import _run_catalog_preview, clear_form, register_ficbook_search, start_form
from src.bot.sessions import ExpiringDict
from src.bot.jobs import current_job
from src.sources.registry import site_display_name
from src.sources.discovery import WorkResult
from src.bot.subscriptions import has_subscription
from src.bot.presentation import NEXT_PAGE, PREVIOUS_PAGE, lookup_result, lookup_status, shorten_label
from src.bot.author_watch import WATCH_AUTHOR_BUTTON, subscribe_author
from src.core.download_queue import AO3ReadPausedError, BATCH_LIMIT, QueueFullError
from src.sources.ficbook_search import FicbookSearchError
from src.core.limits import ResourceLimitError, run_worker
from src.sources.catalog_filters import CATALOG_GROUPS
from src.sources.discovery import DiscoveryError, SEARCH_SOURCES, WorkList, load_author, search_works


PAGE_SIZE = 5
_views = ExpiringDict(max_entries=200)
_inputs = ExpiringDict()
logger = logging.getLogger(__name__)


@dataclass(slots=True)
class SearchInput:
    source: str = ''
    author: WorkList | None = None
    filters: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class ResultsView:
    user_id: int
    chat_id: int
    works: WorkList
    author: bool
    premium_only: bool
    choosing: bool = False


def _markup(rows):
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _page(view, token, page, premium):
    works = view.works
    start = page * PAGE_SIZE
    visible = works.works[start:start + PAGE_SIZE]
    count = str(len(works.works)) if works.complete else f'не менее {len(works.works)}'
    lines = [f'<b>{escape(works.title)}</b>', f'Найдено работ: {count}.', '']
    if not works.complete and not works.works:
        lines[1] = 'В проверенной части выдачи совпадений нет.'
    rows = []
    if visible and view.author:
        text = 'Скачать все работы' if works.complete and len(works.works) <= BATCH_LIMIT else 'Скачать первые 25 работ'
        rows.append([InlineKeyboardButton(text=text, callback_data=f'works:{token}:all:0')])
    for index, work in enumerate(visible, start):
        label = (site_display_name(work.url) + ' · ' if work.original else '') + work.title
        lines.append(f'{index + 1}. <a href="{escape(work.url, quote=True)}">{escape(label)}</a>')
        rows.append([InlineKeyboardButton(text=shorten_label(label), callback_data=f'works:{token}:get:{index}')])
    arrows = []
    if page:
        arrows.append(InlineKeyboardButton(text=PREVIOUS_PAGE, callback_data=f'works:{token}:page:{page - 1}'))
    if start + PAGE_SIZE < len(works.works):
        arrows.append(InlineKeyboardButton(text=NEXT_PAGE, callback_data=f'works:{token}:page:{page + 1}'))
    if arrows:
        rows.append(arrows)
    if view.author and premium:
        rows.append([InlineKeyboardButton(text='🔎 Поиск по работам автора', callback_data=f'works:{token}:find:0')])
        if view.chat_id == view.user_id:
            rows.append([InlineKeyboardButton(text=WATCH_AUTHOR_BUTTON, callback_data=f'works:{token}:watch:0')])
    return '\n'.join(lines), _markup(rows) if rows else None


async def _show(message, user_id, works, *, author=False, premium=False, premium_only=False, status=None):
    token = token_urlsafe(8)
    view = ResultsView(user_id, message.chat.id, works, author, premium_only)
    text, markup = _page(view, token, 0, premium)
    await lookup_result(message, status, text, reply_markup=markup, link_preview_options=LinkPreviewOptions(is_disabled=True))
    _views[token] = view


_alternative_slots = asyncio.Semaphore(2)


async def offer_hub(message, url, *, standalone=False):
    from src.sources.registry import normalize_url
    from src.sources import ranobehub, ranobeme
    query = normalize_url(url).partition('--')[2].replace('-', ' ').replace('_', ' ').strip()
    if not query or not message.from_user or message.chat.id != message.from_user.id:
        return
    try:
        async def lookup(source):
            try:
                async with asyncio.timeout(20):
                    return await run_worker(source.search, query)
            except Exception as error:
                logger.warning('alternative_lookup_failed site=%s cause=%s', source.BASE, type(error).__name__)
                return WorkList('', '', (), False)

        job = current_job.get()
        if job and getattr(job, 'alternative_offered', False):
            return
        if job:
            job.alternative_offered = True
        async with _alternative_slots:
            hub, me = await asyncio.gather(lookup(ranobehub), lookup(ranobeme))
        works = tuple(WorkResult(item.title, item.url, job.token if job and not standalone else '')
                      for pair in zip_longest(hub.works, me.works) for item in pair if item)
        if works:
            title = (f'Не удалось получить книгу с RanobeLIB. Возможные совпадения по запросу «{query[:100]}». '
                     'Перевод и номера глав могут отличаться. Выбери книгу для скачивания целиком. '
                     + ('' if standalone else 'После успешной отправки сниму исходную заявку с очереди.'))
            await _show(message, message.from_user.id, WorkList(title, url, works, hub.complete and me.complete))
    except Exception as error:
        # Optional lookup and Telegram delivery must not discard a queued RanobeLIB job.
        logging.getLogger(__name__).warning('hub_alternative_failed cause=%s', type(error).__name__)


async def show_author(message, url, analytics_store, queues):
    user_id = message.from_user.id
    try:
        works = await queues.run_preview(lambda: run_worker(load_author, url), user_id=user_id)
        await _show(message, user_id, works, author=True, premium=await has_subscription(analytics_store, user_id))
    except (DiscoveryError, ResourceLimitError, QueueFullError) as error:
        await message.answer(escape(str(error)))


def _search_input(message):
    return bool(message.from_user and message.text and not message.text.startswith('/')
                and (message.chat.id, message.from_user.id) in _inputs)


def clear_search(message):
    form = clear_form(message)
    return _inputs.pop((message.chat.id, message.from_user.id), None) or form


async def start_search(message, analytics_store):
    if not message.from_user:
        return
    try:
        subscribed = await has_subscription(analytics_store, message.from_user.id)
    except Exception:
        logger.exception('Could not check subscription before opening search')
        await message.answer('Сейчас не удалось проверить подписку. Попробуй открыть поиск чуть позже.')
        return
    if not subscribed:
        await message.answer('Поиск доступен по подписке. Подробнее в /subscribe.')
        return
    clear_search(message)
    await message.answer('На какой площадке ищем?', reply_markup=_markup([
        [InlineKeyboardButton(text=source.name, callback_data=f'storysearch:{key}')]
        for key, source in SEARCH_SOURCES.items()
    ]))


def register_discovery_handlers(router, download, download_batch):
    register_ficbook_search(router, _show)

    @router.callback_query(F.data.startswith('storysearch:'))
    async def select_source(callback, analytics_store):
        if not isinstance(callback.message, Message) or callback.message.chat.id != callback.from_user.id:
            await callback.answer()
            return
        if not await has_subscription(analytics_store, callback.from_user.id):
            await callback.answer('Поиск доступен по подписке.', show_alert=True)
            return
        key = callback.data.removeprefix('storysearch:')
        source = SEARCH_SOURCES.get(key)
        if source is None:
            await callback.answer('Площадка недоступна.', show_alert=True)
            return
        clear_search(callback.message.model_copy(update={'from_user': callback.from_user}))
        if key == 'ficbook' or key in CATALOG_GROUPS:
            await callback.answer()
            await start_form(callback.message, callback.from_user.id, source=key)
            return
        _inputs[(callback.message.chat.id, callback.from_user.id)] = SearchInput(source=key)
        prompt = 'Введи название работы. /cancel — отменить.'
        if source.filters:
            fields = '\n'.join(f'{label}=' + ('да' if not field else 'значение') for label, field in source.filters)
            prompt += f'\n\nМожно добавить фильтры отдельными строками:\n{fields}'
        await callback.answer()
        await callback.message.answer(prompt)

    @router.message(_search_input)
    async def search(message, analytics_store, download_queues):
        session = clear_search(message)
        if session is None:
            return
        user_id = message.from_user.id
        if not await has_subscription(analytics_store, user_id):
            await message.answer('Поиск доступен по подписке. Подробнее в /subscribe.')
            return
        title, *filter_lines = (message.text.strip().splitlines() or [''])
        source = SEARCH_SOURCES.get(session.source)
        labels = {label.casefold(): label for label, _ in source.filters} if source else {}
        for line in filter_lines:
            key, equal, value = line.partition('=')
            label = labels.get(key.strip().casefold())
            if not equal or not label or not 1 <= len(value.strip()) <= 120:
                _inputs[(message.chat.id, user_id)] = session
                await message.answer('Проверь строки фильтров и отправь запрос ещё раз.')
                return
            session.filters[label] = value.strip()
        title = title.strip()
        if not 1 <= len(title) <= 160:
            _inputs[(message.chat.id, user_id)] = session
            await message.answer('Введи название длиной от 1 до 160 символов.')
            return
        status = None
        try:
            if session.author:
                origin = session.author
                works = WorkList(f'{origin.title} · {title}', origin.url, tuple(
                    work for work in origin.works if title.casefold() in work.title.casefold()), origin.complete)
            else:
                status = await lookup_status(message, 'Ищу работы на площадке…')
                works = await _run_catalog_preview(
                    download_queues, session.source,
                    lambda: run_worker(search_works, source, title, session.filters), user_id=user_id)
            await _show(message, user_id, works, premium_only=True, status=status)
        except (DiscoveryError, FicbookSearchError, ResourceLimitError, QueueFullError, AO3ReadPausedError) as error:
            await lookup_result(message, status, escape(str(error)))

    @router.callback_query(F.data.startswith('works:'))
    async def choose(callback, analytics_store, ficbook_client, admin_chat_id, alert_bot,
                     download_queues, premium_queue_user_ids):
        action = callback.data.split(':')
        if len(action) != 4 or not action[3].isascii() or not action[3].isdigit():
            await callback.answer()
            return
        _, token, operation, number = action
        index = int(number)
        view = _views.get(token)
        if (view is None or not isinstance(callback.message, Message) or view.chat_id != callback.message.chat.id
                or view.user_id != callback.from_user.id):
            await callback.answer('Этот список недоступен. Открой его заново.', show_alert=True)
            return
        premium = await has_subscription(analytics_store, view.user_id)
        if (view.premium_only or operation in {'find', 'watch'}) and not premium:
            await callback.answer('Поиск доступен по подписке.', show_alert=True)
            return
        if operation == 'watch' and view.author and view.chat_id == view.user_id:
            saved = getattr(download_queues, 'saved_jobs', None)
            text = (subscribe_author(saved.library, view.user_id, view.works) if saved is not None else
                    'Отслеживание авторов временно недоступно.')
            await callback.answer(text, show_alert=True)
            return
        if operation == 'page' and index * PAGE_SIZE < len(view.works.works):
            text, markup = _page(view, token, index, premium)
            await callback.answer()
            await callback.message.edit_text(text, reply_markup=markup,
                                             link_preview_options=LinkPreviewOptions(is_disabled=True))
        elif operation == 'find' and view.author:
            clear_form(callback.message.model_copy(update={'from_user': callback.from_user}))
            _inputs[(view.chat_id, view.user_id)] = SearchInput(author=view.works)
            await callback.answer()
            await callback.message.answer('Введи название работы этого автора. /cancel — отменить.')
        elif (operation == 'all' and view.author and view.works.works
              or operation == 'get' and index < len(view.works.works)):
            await callback.answer()
            message = callback.message.model_copy(update={'from_user': callback.from_user}).as_(callback.bot)
            args = (message, ficbook_client, admin_chat_id, alert_bot, analytics_store,
                    download_queues, premium_queue_user_ids)
            if operation == 'all':
                await download_batch(*args, work_list=view.works)
            elif view.works.works[index].original:
                if view.choosing:
                    return
                view.choosing = True
                try:
                    if await download(*args, work=view.works.works[index]):
                        _views.pop(token, None)
                finally:
                    view.choosing = False
            else:
                await download(*args, work=view.works.works[index])
        else:
            await callback.answer('Кнопка устарела.', show_alert=True)
