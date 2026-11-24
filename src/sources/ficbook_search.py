"""Parameters and public selectors for Ficbook's advanced search."""

from dataclasses import dataclass, field
from datetime import date
import json
import re
from secrets import randbelow
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request

from bs4 import BeautifulSoup

from src.core.limits import bounded_operation, read_bounded, request_timeout
from src.core.text import is_printable_text
from src.sources.safe_http import build_safe_opener, require_https_url


BASE = 'https://ficbook.net'
HOSTS = frozenset({'ficbook.net', 'www.ficbook.net'})


class FicbookSearchError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Filter:
    key: str
    label: str
    kind: str = 'text'
    options: tuple[tuple[str, str], ...] = ()
    default: str = ''
    limit: int = 60


def choices(key, label, labels, *, values=None, kind='multi', default=''):
    values = values if values is not None else range(1, len(labels) + 1)
    return Filter(key, label, kind, tuple(zip(map(str, values), labels, strict=True)), default)


def flag(key, label):
    return choices(key, label, (label,), kind='flag')


def range_fields(key, label, *, kind='number', limit=9999):
    return tuple(Filter(f'{key}_{end}', f'{label} · {word}', kind, limit=limit)
                 for end, word in (('min', 'от'), ('max', 'до')))


GROUPS = (
    ('Тип работы', (
        choices('work_types[]', 'Тип', ('Ориджиналы', 'Фанфики'), values=('originals', 'fandom'), default='fandom'),
        flag('by_request', 'Написанные по заявкам'), flag('only_premium', '«Горячие работы»'),
    )),
    ('Фэндомы', (
        Filter('fandom_ids[]', 'Включить фэндомы', 'fandom', limit=10),
        choices('fandoms_search_options', 'Совпадение', ('Все выбранные', 'Любой из выбранных'), kind='radio', default='2'),
        Filter('fandom_exclude_ids[]', 'Исключить фэндомы', 'fandom', limit=10),
        flag('exclude_crossovers', 'Исключить кроссоверы'),
    )),
    ('Пэйринги', (
        Filter('pairings', 'Включить пэйринги', 'pairing', limit=30),
        flag('pairings_order', 'Учитывать порядок'),
        Filter('pairings_exclude', 'Исключить пэйринги', 'pairing', limit=30),
        flag('pairings_exclude_order', 'Учитывать порядок в исключениях'),
    )),
    ('Статус и размер', (
        choices('statuses[]', 'Статус', ('В процессе', 'Завершён', 'Заморожен')),
        choices('sizes[]', 'Размер', ('Мини (до 20 страниц)', 'Миди', 'Макси (от 71 страницы)'), values=(2, 3, 4)),
        *range_fields('pages', 'Страницы'), *range_fields('parts', 'Главы'),
    )),
    ('Популярность работы', (
        *range_fields('likes', 'Лайки', limit=999999), *range_fields('comments', 'Отзывы', limit=999999),
        *range_fields('rewards', 'Награды', limit=999999),
    )),
    ('Направленность', (
        choices('directions[]', 'Направленность', ('Джен', 'Гет', 'Слэш', 'Фемслэш', 'Другие виды отношений',
                                                'Смешанная', 'Статья', 'Не определено'),
                values=(1, 2, 3, 4, 7, 6, 5, 8)),
    )),
    ('Рейтинг', (choices('ratings[]', 'Рейтинг', ('G', 'PG-13', 'R', 'NC-17', 'NC-21'), values=range(5, 10)),)),
    ('Метки', (
        Filter('tags_include[]', 'Включить метки', 'tag', limit=30),
        choices('tags_search_options', 'Совпадение', ('Любая из выбранных', 'Все выбранные'), kind='radio', default='2'),
        Filter('tags_exclude[]', 'Исключить метки', 'tag', limit=30),
    )),
    ('Дата', (*range_fields('date_create', 'Добавлен', kind='date'),
              *range_fields('date_update', 'Обновлён', kind='date'))),
    ('Авторство', (Filter('author_id', 'Автор работы', 'author', limit=1),)),
    ('Перевод', (flag('translations_only', 'Только переводы'), Filter('real_author_id', 'Имя автора оригинала'))),
    ('Слова в названии', (Filter('title', 'Название'),)),
    ('Сортировка', (
        choices('sort', 'Сортировка', ('Релевантность', 'Лайки', 'Количество отзывов', 'Обновление · сначала новые',
                                     'Обновление · сначала старые', 'Количество страниц', 'Количество наград',
                                     '20 случайных работ'), values=range(8), kind='radio', default='0'),
    )),
)


@dataclass(frozen=True, slots=True)
class Option:
    value: str
    label: str
    detail: str = ''
    fandom_id: str = ''


@dataclass(frozen=True, slots=True)
class Pairing:
    characters: tuple[Option, ...]

    @property
    def label(self):
        return ' / '.join(character.label for character in self.characters)


EXCLUSIONS = {
    'fandom_exclude_ids[]': ('add_fandom_exceptions', '1'),
    'pairings_exclude': ('add_pairing_exceptions', '1'),
    'tags_exclude[]': ('add_tags_exclude', '1'),
}


@dataclass(slots=True)
class FicbookSearch:
    entries: dict[str, tuple[Option | Pairing, ...]] = field(default_factory=dict)

    def get(self, item):
        return self.entries.get(item.key, (Option(item.default, dict(item.options)[item.default]),)
                                if item.default else ())

    def params(self):
        result = [('find', ''), ('rnd', str(randbelow(900000000) + 100000000))]
        for _, items in GROUPS:
            for item in items:
                selected = self.get(item)
                if not selected:
                    continue
                if item.key in EXCLUSIONS:
                    result.append(EXCLUSIONS[item.key])
                if item.kind == 'pairing':
                    for i, pairing in enumerate(selected):
                        prefix = f'{item.key}[{i}]'
                        result.extend((f'{prefix}[chars][]', char.value) for char in pairing.characters)
                        result.append((f'{prefix}[pairing]', '---'.join(char.label for char in pairing.characters)))
                else:
                    result.extend((item.key, option.value) for option in selected)
        data = dict(result)
        for name in ('pages', 'parts', 'likes', 'comments', 'rewards', 'date_create', 'date_update'):
            lower, upper = data.get(f'{name}_min'), data.get(f'{name}_max')
            if lower is not None and upper is not None:
                convert = date.fromisoformat if name.startswith('date_') else int
                if convert(lower) > convert(upper):
                    raise FicbookSearchError('В одном из диапазонов значение «от» больше значения «до».')
        return result


def parse_value(item, value):
    value = value.strip()
    if not value or len(value) > item.limit or not is_printable_text(value):
        raise FicbookSearchError(f'Введи значение длиной до {item.limit} символов.')
    if item.kind == 'number' and (not re.fullmatch(r'[0-9]{1,9}', value) or int(value) > item.limit):
        raise FicbookSearchError(f'Введи целое число от 0 до {item.limit}.')
    if item.kind == 'decimal':
        value = value.replace(',', '.')
        if not re.fullmatch(r'[0-9]{1,2}(?:\.[0-9]{1,2})?', value) or float(value) > item.limit:
            raise FicbookSearchError(f'Введи число от 0 до {item.limit}.')
    if item.kind == 'date':
        try:
            if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value) or date.fromisoformat(value) > date.today():
                raise ValueError
        except ValueError:
            raise FicbookSearchError('Введи дату в формате ГГГГ-ММ-ДД, не позднее сегодняшнего дня.') from None
    return Option(value, value)


_LOOKUPS = {
    'fandom': ('/fandoms/search', 'title', 'result'),
    'author': ('/authors/search', 'username', 'result'),
    'tag': ('/tags/search', 'title', 'tags'),
    'pairing': ('/ajax/fandoms/characters', 'name', ''),
}


@bounded_operation
def lookup(kind, query, fandom_ids=(), *, page=1):
    path, name_field, result_field = _LOOKUPS[kind]
    params = [('q', query), ('page', page)]
    if kind == 'tag':
        params = [('title', query), ('page', page)]
        if not query:
            path, params = '/tags/search_popular', []
    elif kind == 'fandom':
        params.extend((('show_empty', 'false'), ('show_originals', 'false'), ('show_universes', 'true')))
    elif kind == 'pairing':
        params = [('fandomIds[]', item) for item in fandom_ids]
    request = Request(BASE + path, data=urlencode(params).encode('ascii'), headers={
        'Accept': 'application/json', 'X-Requested-With': 'XMLHttpRequest', 'Referer': BASE + '/find',
    })
    try:
        with build_safe_opener(HOSTS).open(request, timeout=request_timeout()) as response:
            if require_https_url(response.geturl(), HOSTS).path != path:
                raise FicbookSearchError('Ficbook перенаправил запрос подсказок.')
            content = json.loads(read_bounded(response))
    except (URLError, TimeoutError, ValueError) as error:
        code = f' (HTTP {error.code})' if isinstance(error, HTTPError) else ''
        if isinstance(error, HTTPError):
            error.close()
        raise FicbookSearchError(f'Подсказки Ficbook временно недоступны{code}.') from error
    if isinstance(content, dict) and content.get('result') is False:
        raise FicbookSearchError('Ficbook не вернул подсказки для этого запроса.')
    if isinstance(content, dict) and 'data' in content:
        content = content['data']
    more = False
    if result_field and isinstance(content, dict):
        more = bool(content.get('more'))
        content = content.get(result_field)
    if not isinstance(content, list):
        raise FicbookSearchError('Ficbook вернул неизвестный формат подсказок.')
    if kind == 'pairing':
        characters = [(item, '', '') for item in (
            {'id': -1, 'name': 'ОМП'}, {'id': -2, 'name': 'ОЖП'})]
        for group in content:
            if isinstance(group, dict) and isinstance(group.get('chars'), list):
                characters.extend((item, str(group.get('title') or ''), str(group.get('id', '')))
                                  for item in group['chars'])
    else:
        characters = [(item, '', '') for item in content]
    matches = {}
    for item, detail, fandom_id in characters:
        if not isinstance(item, dict):
            continue
        identifier, name = str(item.get('id', '')), item.get(name_field)
        if not re.fullmatch(r'(?:[1-9][0-9]{0,19}|-[12])', identifier) or not isinstance(name, str) or not name.strip():
            continue
        aliases = item.get('aliases')
        names = [name, *map(str, aliases)] if isinstance(aliases, list) else [name]
        if kind == 'pairing' and query.casefold() not in ' '.join(names).casefold():
            continue
        detail = detail or item.get('sec_title') or ('Вселенная' if item.get('is_universe') else '')
        if kind == 'tag':
            category = item.get('category_highlight') or item.get('category')
            if isinstance(category, str):
                detail = BeautifulSoup(category, 'html.parser').get_text(' ', strip=True)
        matches[identifier] = Option(identifier, name.strip()[:180], str(detail)[:80], fandom_id)
    if kind == 'pairing':
        limit = 8
        matches = list(matches.values())
        return tuple(matches[(page - 1) * limit:page * limit]), len(matches) > page * limit
    return tuple(matches.values()), more
