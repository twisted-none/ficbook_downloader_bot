"""Telegram editor for Ficbook's advanced-search form."""

from dataclasses import asdict, dataclass, field, replace
from html import escape
from secrets import token_urlsafe

from aiogram import F
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from src.bot.sessions import ExpiringDict
from src.bot.subscriptions import has_subscription
from src.bot.presentation import NEXT_PAGE, PREVIOUS_PAGE, clear_lookup_status, lookup_status, shorten_label
from src.core.text import is_printable_text
from src.core.download_queue import AO3ReadPausedError, QueueFullError
from src.core.limits import ResourceLimitError, run_worker
from src.sources.catalog_filters import CATALOG_GROUPS, catalog_options, catalog_params
from src.sources.discovery import DiscoveryError, FicbookSearchChallenge, SEARCH_SOURCES, search_works
from src.sources.ficbook_search import GROUPS, FicbookSearch, FicbookSearchError, Option, Pairing, lookup, parse_value


_forms = ExpiringDict(max_entries=500)
_LOOKUP_KINDS = {'fandom', 'tag', 'author', 'pairing', 'suggest_multi', 'suggest_one'}
_SUGGESTION_LIMIT = 45
_LITERAL_TAG_SOURCES = {'ao3', 'ao3_tags', 'wattpad'}


@dataclass(slots=True)
class Form:
    source: str = 'ficbook'
    filters: FicbookSearch = field(default_factory=FicbookSearch)
    panel: Message | None = None
    token: str = ''
    group: int | None = None
    index: int | None = None
    busy: bool = False
    accept_title: bool = True
    query: str = ''
    page: int = 1
    options: tuple[Option, ...] = ()
    more: bool = False
    lookup_failed: bool = False
    draft: list[Option] = field(default_factory=list)
    pending_character: Option | None = None
    presets: list | None = None
    naming_preset: bool = False

    @property
    def accepts_literal(self):
        item = self.item
        return (item is not None and item.kind == 'suggest_multi' and self.source in _LITERAL_TAG_SOURCES
                and (item.key == 'tag' or item.key.startswith('work_search[')))

    @property
    def groups(self):
        return GROUPS if self.source == 'ficbook' else CATALOG_GROUPS[self.source]

    @property
    def title_field(self):
        name = SEARCH_SOURCES[self.source].title_field
        return next((item for _, group in self.groups for item in group if item.key == name), None)

    @property
    def item(self):
        return self.groups[self.group][1][self.index] if self.index is not None else None

    def open(self, group=None, index=None):
        self.group, self.index = group, index
        self.query, self.page, self.options, self.more = '', 1, (), False
        self.lookup_failed = False
        self.draft.clear()
        self.pending_character = None
        self.presets, self.naming_preset = None, False

    def toggle(self, option):
        item = self.item
        values = self.filters.get(item)
        match = next((value for value in values
                      if value == option or isinstance(value, Option) and isinstance(option, Option)
                      and value.value == option.value), None)
        if match is not None:
            if item.kind != 'radio':
                self.filters.entries[item.key] = tuple(value for value in values if value != match)
        elif item.kind in {'radio', 'author', 'suggest_one'}:
            self.filters.entries[item.key] = (option,)
        elif len(values) < item.limit:
            self.filters.entries[item.key] = (*values, option)
        else:
            raise FicbookSearchError(f'Максимум значений в этом фильтре — {item.limit}.')


def _key(message, user_id=None):
    return message.chat.id, user_id if user_id is not None else message.from_user.id


def clear_form(message):
    return _forms.pop(_key(message), None)


def _render(form):
    def button(label, action, index=0):
        return InlineKeyboardButton(text=shorten_label(label), callback_data=f'fbfind:{form.token}:{action}:{index}')

    rows = []
    if form.naming_preset:
        title = '<b>Сохранить фильтры</b>\nВведи название набора. До 40 символов.'
        rows.append([button('← Все фильтры', 'home')])
    elif form.presets is not None:
        title = '<b>Сохранённые фильтры</b>'
        if not form.presets:
            title += '\nНа этой площадке пока нет сохранённых наборов.'
        for preset_id, name, _ in form.presets:
            rows.append([button(name, 'loadpreset', preset_id), button('Удалить', 'delpreset', preset_id)])
        rows.append([button('← Все фильтры', 'home')])
    elif form.group is None:
        name = SEARCH_SOURCES[form.source].name
        title = f'<b>Расширенный поиск {escape(name)}</b>\n' + (
            'Выбери фильтры или введи слова из названия.' if form.accept_title and form.title_field
            else 'Выбери фильтры и нажми «Найти».')
        defaults = FicbookSearch()
        for index, (label, items) in enumerate(form.groups):
            changed = any(form.filters.get(item) != defaults.get(item) for item in items)
            rows.append([button(('✓ ' if changed else '') + label, 'group', index)])
        rows.append([button('Сбросить всё', 'reset'), button('Найти', 'run')])
        rows.append([button('Сохранить фильтры', 'savepreset'), button('Мои фильтры', 'presets')])
    else:
        label, items = form.groups[form.group]
        title = f'<b>{escape(label)}</b>'
        item = form.item
        if item is None:
            for index, value in enumerate(items):
                selected = ', '.join(option.label for option in form.filters.get(value))
                caption = f'{value.label} · {selected}' if selected and value.kind != 'flag' else value.label
                if value.kind == 'flag' and selected:
                    caption = '✓ ' + caption
                rows.append([button(caption, 'field', index)])
            rows.append([button('← Все фильтры', 'home'), button('Сбросить раздел', 'reset')])
        else:
            title += f'\n{escape(item.label)}'
            values = form.filters.get(item)
            if item.options:
                rows.extend([button(('✓ ' if any(option.value == key for option in values) else '') + label,
                                    'toggle', index)] for index, (key, label) in enumerate(item.options))
                if item.key in form.filters.entries:
                    rows.append([button('Сбросить фильтр', 'clear')])
            elif form.pending_character is not None:
                title += '\nВведи имя оригинального персонажа (до 30 символов).'
            elif item.kind in _LOOKUP_KINDS:
                if item.kind == 'pairing':
                    title += ('\nВведи имя персонажа. Можно указать модификатор перед именем, '
                              'например «dark! Гермиона».')
                else:
                    title += '\nВведи название или имя для поиска.'
                for index, option in enumerate(values):
                    rows.append([button(f'✕ {option.label}', 'remove', index)])
                if form.draft:
                    title += '\nПэйринг: ' + escape(Pairing(tuple(form.draft)).label[:700])
                    rows.append([button('Убрать последнего', 'undo'), button('Сохранить пэйринг', 'save')])
                if item.kind == 'tag':
                    rows.append([button('Популярные метки', 'suggest')])
                elif item.kind == 'pairing':
                    rows.append([button('Показать персонажей', 'suggest')])
                elif item.kind == 'suggest_one':
                    rows.append([button('Показать варианты', 'suggest')])
                elif item.kind == 'suggest_multi' and form.source in {'ranobelib', 'litnet', 'ao3_tags'} and not form.accepts_literal:
                    rows.append([button('Показать варианты', 'suggest')])
                if form.query and form.accepts_literal:
                    label = shorten_label(form.query, 35)
                    rows.append([button(f'Добавить «{label}»', 'literal')])
                if form.lookup_failed:
                    title += '\nПодсказки недоступны. Можно добавить введённое название.'
                elif form.query and not form.options:
                    title += '\nСовпадений нет.'
                for index, option in enumerate(form.options[:_SUGGESTION_LIMIT]):
                    label = f'{option.label} · {option.detail}' if option.detail else option.label
                    if any(isinstance(value, Option) and value.value == option.value for value in values):
                        label = '✓ ' + label
                    rows.append([button(label, 'pick', index)])
                arrows = []
                if form.page > 1:
                    arrows.append(button(PREVIOUS_PAGE, 'lookup', form.page - 1))
                if form.more:
                    arrows.append(button(NEXT_PAGE, 'lookup', form.page + 1))
                if arrows:
                    rows.append(arrows)
            else:
                prompts = {'text': 'Введи текст.', 'number': f'Введи число от 0 до {item.limit}.',
                           'decimal': f'Введи число от 0 до {item.limit}.',
                           'date': 'Введи дату в формате ГГГГ-ММ-ДД.'}
                title += f'\n{prompts[item.kind]}'
                if values:
                    title += f'\nУстановлено: {escape(values[0].label)}'
                    rows.append([button('Очистить', 'remove')])
            rows.append([button('← К разделу', 'up'), button('Все фильтры', 'home')])
    return title, InlineKeyboardMarkup(inline_keyboard=rows)


async def _display(form, message=None):
    form.token = token_urlsafe(7)
    title, markup = _render(form)
    if form.panel is None:
        form.panel = await message.answer(title, reply_markup=markup)
    else:
        await form.panel.edit_text(title, reply_markup=markup)


async def start_form(message, user_id, source='ficbook'):
    form = Form(source=source)
    _forms[_key(message, user_id)] = form
    await _display(form, message)


def _is_form_input(message):
    if not message.from_user or not message.text or message.text.startswith('/'):
        return False
    form = _forms.get(_key(message))
    return form is not None and (form.naming_preset or form.presets is None
                                 and form.group is None and form.accept_title and form.title_field is not None
                                 or form.item is not None and not form.item.options)


def _preset_library(queues):
    saved = getattr(queues, 'saved_jobs', None)
    if saved is None:
        raise FicbookSearchError('Сохранённые фильтры сейчас недоступны.')
    return saved.library


def _preset_filters(form):
    return {key: [asdict(value) for value in options] for key, options in form.filters.entries.items()}


def _load_preset(form, payload):
    fields = {item.key: item for _, group in form.groups for item in group}
    return FicbookSearch({
        key: tuple(Pairing(tuple(Option(**character) for character in value['characters']))
                   if fields[key].kind == 'pairing' else Option(**value) for value in values)
        for key, values in payload.items() if key in fields
    })


def _fandom_ids(form):
    return tuple(option.value for option in form.filters.entries.get('fandom_ids[]', ()))


def _modifier(query):
    modifier, separator, name = query.partition(' ')
    if separator and modifier.endswith('!') and 1 < len(modifier) <= 11 and '---' not in modifier:
        return modifier, name.strip()
    return '', query


async def _run_catalog_preview(queue, source, job, user_id):
    if source in {'ao3', 'ao3_tags'}:
        return await queue.run_preview(lambda: queue.run_ao3_read(job), user_id=user_id)
    if source == 'ranobelib':
        from src.sources.ficbook import RanobelibSiteUnavailableError
        from src.sources.ranobelib import RanobelibBlockedError, RanobelibRateLimitError

        async def read():
            try:
                return await job()
            except (RanobelibBlockedError, RanobelibRateLimitError) as error:
                raise RanobelibSiteUnavailableError(str(error)) from error

        try:
            return await queue.run_preview(lambda: queue.run_ranobelib_read(read), user_id=user_id)
        except RanobelibSiteUnavailableError as error:
            raise FicbookSearchError(str(error)) from error
    return await queue.run_preview(job, user_id=user_id)


async def _lookup(form, queue, user_id, query, page):
    kind = form.item.kind
    term = _modifier(query)[1] if kind == 'pairing' else query
    if kind == 'pairing' and not _fandom_ids(form):
        raise FicbookSearchError('Сначала выбери фэндом в разделе «Фэндомы».')
    if form.source == 'ficbook':
        options, more = await queue.run_preview(
            lambda: run_worker(lookup, kind, term, _fandom_ids(form), page=page), user_id=user_id)
    else:
        options, more = await _run_catalog_preview(
            queue, form.source, lambda: run_worker(
                catalog_options, form.source, form.item.key, term, form.filters.entries.copy(), page=page), user_id)
    form.options, form.more = options, more
    form.query, form.page = query, page
    form.lookup_failed = False


def _remove_pairings(form, removed=None):
    for key in ('pairings', 'pairings_exclude'):
        if removed is None or removed.detail == 'Вселенная' or not _fandom_ids(form):
            form.filters.entries.pop(key, None)
        elif key in form.filters.entries:
            form.filters.entries[key] = tuple(
                pairing for pairing in form.filters.entries[key]
                if all(char.value in {'-1', '-2'} or char.fandom_id and char.fandom_id != removed.value
                       for char in pairing.characters))


def _select_character(form, option):
    if len(form.draft) >= 5:
        raise FicbookSearchError('В одном пэйринге может быть до пяти персонажей.')
    if option.value in {'-1', '-2'}:
        form.pending_character = option
        return
    modifier, _ = _modifier(form.query)
    form.draft.append(replace(option, label=modifier + option.label))
    form.query, form.page, form.options, form.more = '', 1, (), False


def _clear_hogwarts_dependents(form, key):
    if key == 'partition':
        form.filters.entries.pop('fandoms', None)
    if key in {'partition', 'fandoms'}:
        for name in ('pers1', 'pers2', 'pers3'):
            form.filters.entries.pop(name, None)


def register_ficbook_search(router, show):
    @router.message(_is_form_input)
    async def set_filter(message, analytics_store, download_queues):
        key = _key(message)
        form = _forms.get(key)
        if form is None or form.busy:
            return
        form.busy = True
        status = None
        try:
            if not await has_subscription(analytics_store, key[1]):
                clear_form(message)
                await message.answer('Поиск доступен по подписке.')
                return
            value = message.text.strip()
            item = form.item
            if form.naming_preset:
                if not 1 <= len(value) <= 40 or not is_printable_text(value):
                    raise FicbookSearchError('Введи название длиной от 1 до 40 символов.')
                library = _preset_library(download_queues)
                existing = library.presets(key[1], form.source)
                if len(existing) >= 20 and value not in {name for _, name, _ in existing}:
                    raise FicbookSearchError('Можно сохранить до 20 наборов на площадку. Удали один из старых наборов.')
                library.save_preset(key[1], form.source, value, _preset_filters(form))
                form.open()
                await message.answer(f'Набор «{escape(value)}» сохранён.')
            elif form.pending_character is not None:
                if not 1 <= len(value) <= 30 or not is_printable_text(value) or '---' in value:
                    raise FicbookSearchError('Введи имя оригинального персонажа длиной до 30 символов.')
                modifier, _ = _modifier(form.query)
                form.draft.append(Option(form.pending_character.value, modifier + value))
                form.pending_character = None
                form.query, form.page, form.options, form.more = '', 1, (), False
            elif item is not None and item.kind in _LOOKUP_KINDS:
                if not 1 <= len(value) <= 100 or not is_printable_text(value):
                    raise FicbookSearchError('Введи от 1 до 100 символов для поиска.')
                status = await lookup_status(message, 'Загружаю подсказки…')
                form.lookup_failed = False
                if form.accepts_literal:
                    form.query, form.page, form.options, form.more = value, 1, (), False
                    try:
                        await _lookup(form, download_queues, key[1], value, 1)
                    except (AO3ReadPausedError, FicbookSearchError):
                        form.lookup_failed = True
                else:
                    await _lookup(form, download_queues, key[1], value, 1)
            else:
                item = item or form.title_field
                form.filters.entries[item.key] = (parse_value(item, value),)
                form.open(form.group)
            if _forms.get(key) is form:
                await _display(form)
        except (FicbookSearchError, AO3ReadPausedError, QueueFullError, ResourceLimitError) as error:
            await message.answer(escape(str(error)))
        finally:
            form.busy = False
            await clear_lookup_status(status)

    @router.callback_query(F.data.startswith('fbfind:'))
    async def edit_filter(callback, analytics_store, download_queues):
        if not isinstance(callback.message, Message):
            await callback.answer()
            return
        key = _key(callback.message, callback.from_user.id)
        form = _forms.get(key)
        parts = callback.data.split(':', 3)
        if len(parts) != 4:
            await callback.answer()
            return
        _, token, action, number = parts
        if (form is None or form.token != token or form.panel is None
                or form.panel.message_id != callback.message.message_id):
            await callback.answer('Меню устарело. Открой /search заново.', show_alert=True)
            return
        if form.busy:
            await callback.answer('Предыдущий запрос ещё выполняется.')
            return
        form.busy = True
        status = None
        try:
            if not await has_subscription(analytics_store, key[1]):
                await callback.answer('Поиск доступен по подписке.', show_alert=True)
                return
            if not number.isascii() or not number.isdecimal() or len(number) > 18:
                await callback.answer()
                return
            index = int(number)
            await callback.answer('Ищу работы…' if action == 'run' else None)
            if action == 'savepreset' and form.group is None:
                _preset_library(download_queues)
                form.naming_preset = True
            elif action in {'presets', 'loadpreset', 'delpreset'}:
                library = _preset_library(download_queues)
                presets = library.presets(key[1], form.source)
                if action == 'loadpreset':
                    selected = next((payload for preset_id, _, payload in presets if preset_id == index), None)
                    if selected is None:
                        raise FicbookSearchError('Этот набор уже удалён.')
                    form.filters = _load_preset(form, selected)
                    form.open()
                else:
                    if action == 'delpreset':
                        library.delete_preset(key[1], form.source, index)
                    form.presets = library.presets(key[1], form.source)
            elif action == 'run' and form.group is None:
                status = await lookup_status(callback.message, 'Ищу работы на площадке…')
                source = SEARCH_SOURCES[form.source]
                title = form.filters.entries.get(source.title_field, ())
                snapshot = FicbookSearch(form.filters.entries.copy())
                filters = snapshot if form.source == 'ficbook' else catalog_params(form.source, snapshot.entries)
                works = await _run_catalog_preview(
                    download_queues, form.source,
                    lambda: run_worker(search_works, source, title[0].value if title else '', filters), key[1])
                if _forms.get(key) is form:
                    form.accept_title = False
                    await _display(form)
                    await show(callback.message, key[1], works, premium_only=True)
                return
            if action == 'lookup' and form.item is not None and form.item.kind in _LOOKUP_KINDS:
                if form.pending_character is not None or index not in {form.page - 1, form.page + 1} or index < 1:
                    return
                await _lookup(form, download_queues, key[1], form.query, index)
            elif action == 'suggest' and form.item is not None and form.item.kind in _LOOKUP_KINDS:
                await _lookup(form, download_queues, key[1], '', 1)
            else:
                _edit(form, action, index)
            if _forms.get(key) is form:
                await _display(form)
        except FicbookSearchChallenge as error:
            if _forms.get(key) is form:
                markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                    text='Открыть поиск на Ficbook', url=error.url)]])
                await callback.message.answer(escape(str(error)), reply_markup=markup)
        except (DiscoveryError, FicbookSearchError, AO3ReadPausedError, QueueFullError, ResourceLimitError) as error:
            await callback.message.answer(escape(str(error)))
        finally:
            form.busy = False
            await clear_lookup_status(status)


def _edit(form, action, index):
    item = form.item
    if action == 'home':
        form.open()
    elif action == 'up':
        form.open(form.group)
    elif action == 'group' and form.group is None and index < len(form.groups):
        form.open(index)
    elif action == 'field' and form.group is not None and index < len(form.groups[form.group][1]):
        selected = form.groups[form.group][1][index]
        if selected.kind == 'flag':
            form.open(form.group, index)
            form.toggle(Option(*selected.options[0]))
            form.open(form.group)
        elif selected.kind == 'pairing' and not _fandom_ids(form):
            raise FicbookSearchError('Сначала выбери фэндом в разделе «Фэндомы».')
        else:
            form.open(form.group, index)
    elif action == 'reset' and item is None:
        if form.group is None:
            form.filters.entries.clear()
        else:
            for selected in form.groups[form.group][1]:
                form.filters.entries.pop(selected.key, None)
                if selected.key == 'fandom_ids[]':
                    _remove_pairings(form)
    elif item is not None:
        values = form.filters.get(item)
        if action == 'toggle' and index < len(item.options):
            original = form.filters.get(item)
            form.toggle(Option(*item.options[index]))
            if form.filters.get(item) != original:
                _clear_hogwarts_dependents(form, item.key)
        elif action == 'clear' and item.options:
            form.filters.entries.pop(item.key, None)
            _clear_hogwarts_dependents(form, item.key)
        elif action == 'remove' and index < len(values):
            form.filters.entries[item.key] = values[:index] + values[index + 1:]
            if item.key == 'fandom_ids[]':
                _remove_pairings(form, values[index])
            _clear_hogwarts_dependents(form, item.key)
        elif action == 'pick' and index < min(_SUGGESTION_LIMIT, len(form.options)) and form.pending_character is None:
            option = form.options[index]
            if item.kind == 'pairing':
                _select_character(form, option)
            else:
                form.toggle(option)
                _clear_hogwarts_dependents(form, item.key)
                if item.key == 'fandom_ids[]':
                    removed = next((value for value in values if value.value == option.value), None)
                    if removed is not None:
                        _remove_pairings(form, removed)
        elif action == 'undo' and form.draft and form.pending_character is None:
            form.draft.pop()
        elif action == 'literal' and form.accepts_literal and form.query:
            form.toggle(Option(form.query, form.query))
        elif action == 'save' and item.kind == 'pairing' and form.draft and form.pending_character is None:
            pairing = Pairing(tuple(form.draft))
            if pairing not in values:
                form.toggle(pairing)
            form.open(form.group, form.index)
