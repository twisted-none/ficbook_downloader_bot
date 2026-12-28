"""Filter definitions for the public search forms of supported catalogs."""

from dataclasses import replace
from html import unescape
from urllib.parse import quote, urlencode
from urllib.request import Request
from urllib.error import URLError, HTTPError
import json

from bs4 import BeautifulSoup

from src.core.limits import bounded_operation, read_bounded, request_timeout
from src.sources.ao3_status import AO3RateLimitError
from src.sources.ficbook_search import Filter, FicbookSearchError, Option, choices, flag, range_fields
from src.sources.safe_http import build_safe_opener


def _radio(key, label, values):
    return choices(key, label, tuple(name for _, name in values),
                   values=tuple(value for value, _ in values), kind='radio')


def _ao3(key, label, kind='text'):
    return Filter(f'work_search[{key}]', label, kind, limit=250)


def _ao3_options(key, label, values, *, multi=False):
    item = _radio(f'work_search[{key}]' + ('[]' if multi else ''), label, values)
    return replace(item, kind='multi') if multi else item


AO3_GROUPS = (
    ('О работе', (
        _ao3('query', 'Любое поле'), _ao3('title', 'Название'), _ao3('creators', 'Автор'),
        _ao3('revised_at', 'Дата обновления'),
        _ao3_options('complete', 'Завершённость', (('T', 'Завершённые'), ('F', 'В процессе'))),
        _ao3_options('crossover', 'Кроссоверы', (('F', 'Без кроссоверов'), ('T', 'Только кроссоверы'))),
        flag('work_search[single_chapter]', 'Только одна глава'),
        _ao3('word_count', 'Количество слов'), _ao3('language_id', 'Язык', 'suggest_one'),
    )),
    ('Метки и персонажи', (
        _ao3('fandom_names', 'Фэндомы', 'suggest_multi'),
        _ao3_options('rating_ids', 'Рейтинг', (('9', 'Not Rated'), ('10', 'General Audiences'),
                                              ('11', 'Teen And Up'), ('12', 'Mature'), ('13', 'Explicit'))),
        _ao3_options('archive_warning_ids', 'Предупреждения',
                     (('14', 'Автор не указал'), ('16', 'Без предупреждений'), ('17', 'Графическое насилие'),
                      ('18', 'Смерть главного персонажа'), ('19', 'Изнасилование'), ('20', 'Несовершеннолетние')), multi=True),
        _ao3_options('category_ids', 'Категории',
                     (('21', 'Gen'), ('22', 'F/M'), ('23', 'M/M'), ('24', 'Other'), ('116', 'F/F'), ('2246', 'Multi')),
                     multi=True),
        _ao3('character_names', 'Персонажи', 'suggest_multi'),
        _ao3('relationship_names', 'Пэйринги', 'suggest_multi'),
        _ao3('freeform_names', 'Дополнительные метки', 'suggest_multi'),
    )),
    ('Популярность', tuple(_ao3(key, label) for key, label in (
        ('hits', 'Просмотры'), ('kudos_count', 'Кудосы'), ('comments_count', 'Комментарии'),
        ('bookmarks_count', 'Закладки')))),
    ('Сортировка', (
        _ao3_options('sort_column', 'Порядок выдачи',
                     (('_score', 'Релевантность'), ('authors_to_sort_on', 'Автор'), ('title_to_sort_on', 'Название'),
                      ('created_at', 'Публикация'), ('revised_at', 'Обновление'), ('word_count', 'Слова'),
                      ('hits', 'Просмотры'), ('kudos_count', 'Кудосы'), ('comments_count', 'Комментарии'),
                      ('bookmarks_count', 'Закладки'))),
        _ao3_options('sort_direction', 'Направление', (('asc', 'По возрастанию'), ('desc', 'По убыванию'))),
    )),
)

def _ao3_tag_group(action, title):
    filters = tuple(replace(item, key=f'{action}_work_search' + item.key.removeprefix('work_search').removesuffix('[]') + '[]',
                            kind='radio' if action == 'include' and 'rating_ids' in item.key else 'multi')
                    for item in AO3_GROUPS[1][1] if item.options)
    other = 'other_tag_names' if action == 'include' else 'excluded_tag_names'
    facets = tuple(Filter(f'{action}_work_search[{key}_ids][]', label, 'suggest_multi', limit=30)
                   for key, label in (('fandom', 'Фэндомы'), ('character', 'Персонажи'),
                                      ('relationship', 'Пэйринги'), ('freeform', 'Дополнительные метки')))
    return title, (*filters, *facets, _ao3(other, 'Другие метки по названию', 'suggest_multi'))


AO3_TAG_GROUPS = (
    ('Метка выдачи', (Filter('tag_id', 'Название основной метки', limit=140),)),
    _ao3_tag_group('include', 'Включить'),
    _ao3_tag_group('exclude', 'Исключить'),
    ('Дополнительно', (
        *tuple(item for item in AO3_GROUPS[0][1] if item.key in {
            'work_search[complete]', 'work_search[crossover]', 'work_search[language_id]'}),
        Filter('work_search[words_from]', 'Слова · от', 'number', limit=999999999),
        Filter('work_search[words_to]', 'Слова · до', 'number', limit=999999999),
        Filter('work_search[date_from]', 'Обновление · от', 'date'),
        Filter('work_search[date_to]', 'Обновление · до', 'date'),
        _ao3('query', 'Поиск внутри выдачи'),
    )),
    ('Сортировка', (replace(AO3_GROUPS[-1][1][0], options=AO3_GROUPS[-1][1][0].options[1:]),)),
)

FIKBOOKS_GROUPS = (
    ('Название и фэндомы', (Filter('filter_name', 'Название'),
                            Filter('filter_fandom[]', 'Фэндомы', 'suggest_multi', limit=20))),
    ('Работа', (
        choices('statuses[]', 'Статус', ('Завершён', 'В процессе', 'Заморожен'), values=(1, 2, 4)),
        choices('directions[]', 'Направленность', ('Слэш', 'Гет', 'Джен', 'Фемслэш', 'Смешанная',
                                                  'Не определено', 'Статья', 'Другие виды отношений')),
        choices('ratings[]', 'Рейтинг', ('NC-17', 'R', 'PG-13', 'G', 'NC-21')),
        choices('is_translate', 'Только переводы', ('Только переводы',), values=('true',), kind='flag'),
        choices('is_cover', 'Только с обложкой', ('Только с обложкой',), values=('true',), kind='flag'),
    )),
)

HOGWARTS_GROUPS = (
    ('Раздел и персонажи', (
        _radio('partition', 'Раздел', tuple(enumerate(('Мир Гарри Поттера', 'Книги', 'Фильмы', 'Сериалы', 'Аниме и манга',
                                                       'Оригинальные произведения', 'Игры'), 1))),
        Filter('fandoms', 'Фэндом', 'suggest_one'),
        *(Filter(f'pers{i}', f'Персонаж {i}', 'suggest_one') for i in range(1, 4)),
    )),
    ('Работа', (
        _radio('genre1', 'Жанр', ((11, 'Angst'), (10, 'AU'), (9, 'Детектив'), (15, 'Драбблы'), (2, 'Драма'),
                                  (6, 'Любовный роман'), (1, 'Общий'), (3, 'Пародия'), (5, 'Приключения'),
                                  (7, 'Ужасы'), (8, 'Юмор'), (16, 'Crossover'), (14, 'Hurt/comfort'), (12, 'PWP'))),
        _radio('type1', 'Направленность', tuple(enumerate(('Джен', 'Гет', 'Слэш', 'Фемслэш'), 1))),
        _radio('raiting', 'Рейтинг', tuple(enumerate(('G', 'PG', 'PG-13', 'R', 'NC-17'), 1))),
        _radio('transl', 'Перевод', ((1, 'Перевод'), (2, 'Оригинал'))),
        _radio('ficsize_a', 'Размер', ((1, 'Мини'), (2, 'Миди'), (3, 'Макси'))),
        _radio('stars', 'Оценка', ((5, 'Без оценки'), (1, 'Так себе'), (2, 'Средне'), (3, 'Хорошо'),
                                   (4, 'Отлично'), (16, 'Средне и выше'), (17, 'Хорошо или отлично'), (6, 'Стёб'))),
        choices('status[]', 'Статус', ('Законченные', 'В работе', 'Приостановленные', 'Заброшенные')),
    )),
)

ZAHLEB_GROUPS = (
    ('Название', (Filter('q', 'Поисковый запрос', limit=30),)),
    ('История', (
        choices('ct', 'Формат', ('Чат', 'Аудио', 'Видео', 'Проза', 'Комикс', 'Комбо'),
                values=('chat', 'audioStory', 'video', 'prose', 'comics', 'combo')),
        _radio('eb', 'Эпизоды', tuple((value, value) for value in ('0-10', '11-20', '21-30', '31-40', '41-50', '50+'))),
        _radio('edb', 'Последнее обновление', (('today', 'Сегодня'), ('this-week', 'За неделю'),
                                               ('this-month', 'За месяц'), ('this-year', 'За год'))),
        _radio('cont', 'Статус', (('completed', 'Завершена'), ('in-progress', 'Выходит'))),
        _radio('dur', 'Длительность аудио', (('0-1', 'До часа'), ('1-3', '1–3 ч'), ('3-6', '3–6 ч'),
                                             ('6-14', '6–14 ч'), ('14+', 'От 14 ч'))),
    )),
    ('Сортировка', (_radio('sort', 'Порядок выдачи', (('relevance', 'Релевантность'),
                   ('popularity-desc', 'Популярность'), ('edited-desc', 'Обновление'), ('episodes-desc', 'Число эпизодов'))),)),
)


def _suggest(key, label):
    return Filter(key, label, 'suggest_multi', limit=30)


RANOBE_GROUPS = (
    ('Название', (Filter('q', 'Название', limit=140),)),
    ('Жанры, теги, страна', (
        _suggest('genres[]', 'Жанры'), _suggest('genres_exclude[]', 'Исключить жанры'),
        flag('genres_soft_search', 'Любой из выбранных жанров'),
        _suggest('tags[]', 'Теги'), _suggest('tags_exclude[]', 'Исключить теги'),
        flag('tags_soft_search', 'Любой из выбранных тегов'),
        _radio('tags_relevance', 'Значимость тегов', (('1', 'Любая'), ('2', 'Заметный и выше'), ('3', 'Ключевой'))),
        _suggest('country[]', 'Страны'), _suggest('country_exclude[]', 'Исключить страны'),
    )),
    ('Тайтл и перевод', (
        _suggest('types[]', 'Тип тайтла'), _suggest('caution[]', 'Возрастной рейтинг'),
        _suggest('format[]', 'Формат выпуска'), _suggest('format_exclude[]', 'Исключить форматы'),
        _suggest('status[]', 'Статус тайтла'), _suggest('scanlate_status[]', 'Статус перевода'),
        choices('extra_release_status[]', 'Дополнительные главы', ('Анонсированы', 'Выходят'),
                values=('announced', 'ongoing')),
        flag('long_no_translation', 'Нет перевода два месяца'),
        _radio('licensed', 'Издательский контент', (('1', 'Только издательский'), ('0', 'Исключить издательский'))),
        flag('buy', 'Можно приобрести'),
        flag('has_droppable_cards', 'Есть карточки'), flag('has_voice', 'Есть озвучка'),
    )),
    ('Диапазоны', (
        *range_fields('chap_count', 'Главы', limit=999999), *range_fields('year', 'Год выпуска'),
        *range_fields('rating', 'Оценка', kind='decimal', limit=10),
        *range_fields('rate', 'Число оценок', limit=999999),
    )),
    ('Сортировка', (
        _radio('sort_by', 'Порядок выдачи', (('rating_score', 'По рейтингу'), ('rate_avg', 'По средней оценке'),
               ('rate', 'По числу оценок'), ('views', 'По просмотрам'), ('name', 'По названию'),
               ('rus_name', 'По русскому названию'), ('created_at', 'По добавлению'),
               ('chap_count', 'По числу глав'), ('last_chapter_at', 'По последней главе'),
               ('random_order', 'Случайно'))),
        _radio('sort_type', 'Направление', (('asc', 'По возрастанию'), ('desc', 'По убыванию'))),
    )),
)

LITNET_GROUPS = (
    ('По названию', (Filter('q', 'Название'),)),
    ('Каталог', (
        Filter('genre1', 'Основной жанр', 'suggest_one'),
        _suggest('include-genres', 'Дополнительные жанры'), _suggest('exclude-genres', 'Исключить жанры'),
        _radio('period', 'Период', (('2', 'Вчера'), ('3', 'За 7 дней'), ('4', 'За 30 дней'), ('5', 'За год'))),
        *(choices(key, label, (label,), values=('on',), kind='flag') for key, label in (
            ('onlyFinished', 'Только законченные'), ('onlyBrandNew', 'Только новинки'),
            ('onlyBestsellers', 'Только бестселлеры'), ('onlyRent', 'Книги в прокате (бесплатные)'), ('audio', 'С аудио'))),
        _radio('sort', 'Сортировка', (('rate', 'По популярности'), ('new', 'По новизне'))),
        _radio('sortDirection', 'Направление', (('desc', 'По убыванию'), ('asc', 'По возрастанию'))),
    )),
)

WATTPAD_GROUPS = (
    ('Название и теги', (Filter('q', 'Поисковый запрос', limit=100),
                        Filter('tag', 'Теги', 'suggest_multi', limit=10))),
    ('Работа', (
        choices('length', 'Количество частей', ('1–10', '10–20', '20–50', '50 и больше'),
                values=('oneToTen', 'tenToTwenty', 'twentyToFifty', 'moreThanFifty')),
        choices('lastUpdated', 'Обновление', ('Сегодня', 'За неделю', 'За месяц', 'За год'),
                values=('day', 'week', 'month', 'year')),
        choices('content', 'Содержание', ('Только завершённые', 'Скрыть бесплатные', 'Скрыть Wattpad Originals'),
                values=('complete', 'free', 'paid')),
    )),
)

CATALOG_GROUPS = {
    'ranobeme': (('Название', (Filter('q', 'Поисковый запрос', limit=100),)),),
    'ranobehub': (('Название', (Filter('q', 'Поисковый запрос', limit=100),)),),
    'ao3': AO3_GROUPS, 'fikbooks': FIKBOOKS_GROUPS, 'hogwartsnet': HOGWARTS_GROUPS, 'zahleb': ZAHLEB_GROUPS,
    'ranobelib': RANOBE_GROUPS, 'litnet': LITNET_GROUPS, 'wattpad': WATTPAD_GROUPS, 'ao3_tags': AO3_TAG_GROUPS,
}


def catalog_params(key, entries):
    fields = []
    for _, filters in CATALOG_GROUPS[key]:
        for item in filters:
            values = [option.value for option in entries.get(item.key, ())]
            if key in {'ao3', 'ao3_tags'} and item.kind == 'suggest_multi' and item.key.startswith('work_search[') and values:
                values = [', '.join(values)]
            if values and (key == 'zahleb' and item.key == 'ct'
                           or key == 'litnet' and item.key in {'include-genres', 'exclude-genres'}):
                values = [','.join(values)]
            fields.extend((item.key, value) for value in values)
    if key == 'ranobelib':
        if entries.get('buy'):
            fields = [(name, value) for name, value in fields if name != 'licensed']
            fields.append(('licensed', '1'))
        _validate_ranges(fields, ((f'{base}_min', f'{base}_max', float)
                                  for base in ('chap_count', 'year', 'rate', 'rating')))
    if key == 'ao3_tags':
        _validate_ranges(fields, (('work_search[words_from]', 'work_search[words_to]', int),
                                  ('work_search[date_from]', 'work_search[date_to]', str)))
    return fields


def ao3_tag_param(value):
    return value.translate(str.maketrans({'/': '*s*', '&': '*a*', '.': '*d*', '?': '*q*', '#': '*h*'}))


def _validate_ranges(fields, keys):
    data = dict(fields)
    for lower, upper, convert in keys:
        if lower in data and upper in data and convert(data[lower]) > convert(data[upper]):
            raise FicbookSearchError('В одном из диапазонов значение «от» больше значения «до».')


def _public_response(url, host, params=(), *, post=False, referer=None):
    encoded = urlencode(params)
    headers = {'User-Agent': 'FicbookDownloadBot/1.0', 'Accept': 'application/json, text/html'}
    if referer:
        headers['Referer'] = referer
    request = Request(url if post or not params else f'{url}?{encoded}',
                      data=encoded.encode('ascii') if post else None, headers=headers)
    try:
        with build_safe_opener(frozenset({host})).open(request, timeout=request_timeout()) as response:
            return read_bounded(response)
    except (URLError, TimeoutError) as error:
        suffix = f' (HTTP {error.code})' if isinstance(error, HTTPError) else ''
        if isinstance(error, HTTPError):
            if host == 'api.cdnlibs.org':
                from src.sources.ranobelib import check_site_restriction
                with error:
                    check_site_restriction(error)
            limited = (AO3RateLimitError(error.headers or {}, stage='search', transport='http')
                       if error.code == 429 and host == 'archiveofourown.org' else None)
            error.close()
            if limited is not None:
                raise limited from error
        raise FicbookSearchError(f'Подсказки площадки временно недоступны{suffix}.') from error


def _page_options(matches, page, page_size=8):
    return tuple(matches[(page - 1) * page_size:page * page_size]), len(matches) > page * page_size


@bounded_operation
def catalog_options(key, field, query, entries, page=1):
    if key == 'fikbooks':
        if not query:
            return (), False
        raw = _public_response('https://fikbooks.ru/api/search', 'fikbooks.ru',
                               [('action', 'fandom'), ('query', query)])
        data = _json(raw)
        matches = []
        for item in data.get('suggestions', []) if isinstance(data, dict) else ():
            if not isinstance(item, dict):
                continue
            identifier = item.get('id')
            title = item.get('value')
            if str(identifier).isdigit() and isinstance(title, str):
                matches.append(Option(str(identifier), unescape(title)))
        return _page_options(matches, page)
    if key == 'hogwartsnet':
        is_fandom = field == 'fandoms'
        parent = entries.get('partition' if is_fandom else 'fandoms')
        if not parent:
            needed = 'раздел' if is_fandom else 'фэндом'
            raise FicbookSearchError(f'Сначала выбери {needed}.')
        raw = _public_response('https://hogwartsnet.ru/mfanf/ssajax.php', 'hogwartsnet.ru',
                               [('do', 'partition' if is_fandom else 'fandom'), ('id', parent[0].value),
                                ('add', '' if is_fandom else field[-1]), ('code', 'top sicret')], post=True)
        soup = BeautifulSoup(raw, 'lxml')
        return _page_options([Option(item['value'], item.get_text(' ', strip=True))
                              for item in soup.select('option[value]')
                              if item['value'].isdigit() and item['value'] != '0'
                              and query.casefold() in item.get_text(' ', strip=True).casefold()], page)
    if key == 'ranobelib':
        return _ranobe_options(field, query, page)
    if key == 'litnet':
        raw = _public_response('https://litnet.com/ru/top/all', 'litnet.com')
        soup = BeautifulSoup(raw, 'lxml')
        return _page_options([Option(f'{item["value"]}:{item["alias"]}' if field == 'genre1' else item['value'],
                                     item.get_text(' ', strip=True))
                              for item in soup.select('select[name="genre1"] option[value][alias]')
                              if item['value'].isdigit() and query.casefold() in item.get_text(' ', strip=True).casefold()],
                             page)
    if key in {'ao3', 'ao3_tags'}:
        if field.startswith(('include_work_search[', 'exclude_work_search[')):
            return _ao3_facets(field, query, entries, page)
        return _ao3_options_from_site(field, query, page)
    if key == 'wattpad':
        title = entries.get('q')
        term = title[0].value if title else query
        raw = _public_response(f'https://www.wattpad.com/search/{quote(term, safe="")}/stories', 'www.wattpad.com')
        soup = BeautifulSoup(raw, 'lxml')
        matches = [Option(label, label) for item in soup.select('.tag-filter-container a[href]')
                   if (label := item.get_text(' ', strip=True).lstrip('#'))
                   and query.lstrip('#').casefold() in label.casefold()]
        return _page_options(matches, page)
    return (), False


def _ranobe_options(field, query, page):
    key = field.removesuffix('[]').removesuffix('_exclude')
    remote_field = {'caution': 'ageRestriction', 'scanlate_status': 'scanlateStatus',
                    'country': 'mediaCountry'}.get(key, key)
    raw = _public_response('https://api.cdnlibs.org/api/constants', 'api.cdnlibs.org',
                           [('fields[]', remote_field)], referer='https://ranobelib.me/')
    payload = _json(raw)
    data = payload.get('data') if isinstance(payload, dict) else None
    content = data.get(remote_field) if isinstance(data, dict) else None
    if not isinstance(content, list):
        raise FicbookSearchError('RanobeLIB не вернул справочник для этого фильтра.')
    matches = []
    for item in content:
        if not isinstance(item, dict) or (site_ids := item.get('site_ids')) is not None and 3 not in site_ids:
            continue
        title, identifier = item.get('name') or item.get('label'), item.get('id')
        if isinstance(title, str) and identifier is not None and query.casefold() in title.casefold():
            matches.append(Option(str(identifier), title))
    return _page_options(matches, page)


def _json(raw):
    try:
        return json.loads(raw)
    except (ValueError, UnicodeError) as error:
        raise FicbookSearchError('Площадка вернула неизвестный формат подсказок.') from error


def _ao3_facets(field, query, entries, page):
    if not entries.get('tag_id'):
        raise FicbookSearchError('Сначала введи название основной метки AO3.')
    params = [(name, ao3_tag_param(value) if name == 'tag_id' else value)
              for name, value in catalog_params('ao3_tags', entries)]
    raw = _public_response('https://archiveofourown.org/works', 'archiveofourown.org', params)
    soup = BeautifulSoup(raw, 'lxml')
    form = soup.select_one('#work-filters')
    if form is None:
        raise FicbookSearchError('AO3 не вернул фильтры для этой выдачи.')
    options = []
    for item in form.find_all('input', attrs={'name': field}):
        identifier = item.get('value', '')
        label = item.find_parent('label') or form.find('label', attrs={'for': item.get('id')})
        title = label.get_text(' ', strip=True) if label else ''
        if identifier.isdigit() and title and query.casefold() in title.casefold():
            options.append(Option(identifier, title))
    return _page_options(options, page)


def _ao3_options_from_site(field, query, page):
    field = field.removeprefix('work_search[').removesuffix(']')
    if field == 'language_id':
        raw = _public_response('https://archiveofourown.org/works/search', 'archiveofourown.org')
        soup = BeautifulSoup(raw, 'lxml')
        selector = soup.select_one('select[name="work_search[language_id]"]')
        if selector is None:
            raise FicbookSearchError('AO3 не вернул список языков.')
        return _page_options([Option(item['value'], item.get_text(' ', strip=True))
                              for item in selector.select('option[value]') if item['value']
                              and query.casefold() in item.get_text(' ', strip=True).casefold()], page)
    kind = 'tag' if field in {'other_tag_names', 'excluded_tag_names'} else field.removesuffix('_names')
    raw = _public_response(f'https://archiveofourown.org/autocomplete/{kind}',
                           'archiveofourown.org', [('term', query)])
    data = _json(raw)
    matches = []
    for item in data if isinstance(data, list) else ():
        if isinstance(item, str) and item.strip():
            matches.append(Option(item, item))
        elif isinstance(item, dict) and isinstance(name := item.get('label') or item.get('name'), str) and name.strip():
            matches.append(Option(name, name))
    return _page_options(matches, page)
