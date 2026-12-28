"""Public work lists used by the bot's author and search views."""

from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import re
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, quote, unquote, urlencode, urljoin, urlsplit
from urllib.request import Request

from bs4 import BeautifulSoup

from src.core.limits import bounded_operation, read_bounded, request_timeout
from src.sources.ao3_status import AO3RateLimitError
from src.sources.catalog_filters import ao3_tag_param
from src.sources.ficbook_search import EXCLUSIONS, FicbookSearch
from src.sources.ficbook_search import HOSTS as FICBOOK_HOSTS
from src.sources.registry import FICBOOK_ID_PATTERN, FIKBOOKS_HOSTS, FIKBOOKS_PATH, ZAHLEB_PATH, normalize_url
from src.sources.safe_http import build_safe_opener, is_cloudflare_challenge, require_https_url


_AUTHOR = re.compile(r'/authors/([0-9]{1,20})(?:/fanfics)?/?')
_HTTP_AUTHOR_ORIGIN = re.compile(r'\Ahttp://((?:www\.)?ficbook\.net)(?::80)?(?=/)', re.I)
_FICBOOK_WORK = re.compile(rf'/readfic/{FICBOOK_ID_PATTERN}/?', re.I)
_WORK_SELECTORS = '.fanfic-inline-title a[href], a.fanfic-inline-title[href], .fanfic-block h3 a[href], article h3 a[href]'
MAX_PAGES = 20
MAX_RESULTS = 500


class DiscoveryError(Exception):
    pass


class FicbookSearchChallenge(DiscoveryError):
    def __init__(self, url: str) -> None:
        super().__init__('Ficbook показывает браузерную проверку. Твой запрос и фильтры сохранены.')
        self.url = url


@dataclass(frozen=True, slots=True)
class WorkResult:
    title: str
    url: str
    original: str = ''


@dataclass(frozen=True, slots=True)
class WorkList:
    title: str
    url: str
    works: tuple[WorkResult, ...]
    complete: bool


@dataclass(frozen=True, slots=True)
class SearchSource:
    name: str
    url: str
    title_field: str
    work_path: re.Pattern
    selector: str
    filters: tuple[tuple[str, str], ...] = ()
    fixed: tuple[tuple[str, str], ...] = ()
    json_catalog: bool = False


SEARCH_SOURCES = {
    'ranobeme': SearchSource('Ranobe.me', 'https://ranobe.me/index.php', 'q',
                             re.compile(r'/ranobe[0-9]+'), 'a[href^="/ranobe"]'),
    'ranobehub': SearchSource('RanobeHub', 'https://ranobehub.org/ranobe', 'q',
                              re.compile(r'/ranobe/[0-9]+-[\w-]+'), 'a[href^="/ranobe/"]'),
    'ficbook': SearchSource('Ficbook', 'https://ficbook.net/find', 'title', _FICBOOK_WORK, _WORK_SELECTORS),
    'ao3': SearchSource('AO3', 'https://archiveofourown.org/works/search', 'work_search[title]',
                        re.compile(r'/works/[0-9]+/?'), 'li.work.blurb h4.heading a[href]',
                        filters=(('Фэндом', 'work_search[fandom_names]'),
                                 ('Пейринг', 'work_search[relationship_names]'))),
    'ao3_tags': SearchSource('AO3 · выдача по метке', 'https://archiveofourown.org/works', 'tag_id',
                             re.compile(r'/works/[0-9]+/?'), 'li.work.blurb h4.heading a[href]'),
    'litnet': SearchSource('Litnet', 'https://litnet.com/ru/search', 'q',
                           re.compile(r'/ru/book/[^/]+-b[0-9]+/?'), '.book-item .book-title a[href]',
                           filters=(('Только завершённые', ''),)),
    'ranobelib': SearchSource('RanobeLIB', 'https://api.cdnlibs.org/api/manga', 'q',
                              re.compile(r'[0-9]+--[a-z0-9_-]+', re.I), '',
                              filters=(('ID жанра', 'genres[]'),), fixed=(('site_id[]', '3'),),
                              json_catalog=True),
    'fikbooks': SearchSource('Fikbooks', 'https://fikbooks.ru/advanced', 'filter_name',
                             FIKBOOKS_PATH, '.card-item__name a[href]'),
    'hogwartsnet': SearchSource('Hogwartsnet', 'https://hogwartsnet.ru/mfanf/findex.php', '',
                                re.compile(r'/mfanf/ffshowfic\.php'), 'a[href*="ffshowfic.php?fid="]'),
    'wattpad': SearchSource('Wattpad', 'https://www.wattpad.com/search', 'q',
                            re.compile(r'/story/[0-9]+(?:-[^/]+)?/?'), 'a.story-card[href]'),
    'zahleb': SearchSource('Взахлёб', 'https://zahleb.me/search', 'q',
                           ZAHLEB_PATH, 'main a[href^="/story/"]'),
}


def ficbook_author_url(url: str) -> str | None:
    url = _HTTP_AUTHOR_ORIGIN.sub(r'https://\1', url)
    try:
        parts = require_https_url(url, FICBOOK_HOSTS)
    except (ValueError, URLError):
        return None
    match = _AUTHOR.fullmatch(parts.path)
    return f'https://ficbook.net/authors/{match[1]}' if match else None


def _results(soup, url, hosts, work_path, selector):
    for anchor in soup.select(selector):
        try:
            target = urljoin(url, anchor['href'])
            parts = require_https_url(target, hosts)
            if work_path.fullmatch(parts.path):
                if parts.path == '/mfanf/ffshowfic.php' and not re.fullmatch(
                        r'[1-9][0-9]{0,17}', dict(parse_qsl(parts.query)).get('fid', '')):
                    continue
                heading = anchor.select_one('.title, [class*="rowTitle"], [class*="Row_title"], [class*="Result_title"]')
                title = (heading or anchor).get_text(' ', strip=True)[:240]
                if title:
                    yield WorkResult(title, normalize_url(target))
        except (ValueError, URLError):
            continue


def _read(opener, url, allowed):
    parts = urlsplit(url)
    ficbook_search = parts.hostname in FICBOOK_HOSTS and bool(re.fullmatch(r'/find(?:-fanfics-[0-9]+)?/?', parts.path))
    request = Request(url, headers={'User-Agent': 'FicbookDownloadBot/1.0', 'Accept-Language': 'ru,en;q=0.8'})
    try:
        with opener.open(request, timeout=request_timeout()) as response:
            if ficbook_search and is_cloudflare_challenge(response.headers):
                raise FicbookSearchChallenge(url)
            if not allowed(response.geturl()):
                raise DiscoveryError('Сайт перенаправил запрос на другую страницу.')
            payload = read_bounded(response)
    except (URLError, TimeoutError) as error:
        code = getattr(error, 'code', None)
        if isinstance(error, HTTPError):
            if ficbook_search and is_cloudflare_challenge(error.headers or {}):
                error.close()
                raise FicbookSearchChallenge(url) from error
            limited = (AO3RateLimitError(error.headers or {}, stage='search', transport='http')
                       if code == 429 and urlsplit(url).hostname in {'archiveofourown.org', 'www.archiveofourown.org'}
                       else None)
            error.close()
            if limited is not None:
                raise limited from error
        suffix = f' (HTTP {code})' if code else ''
        raise DiscoveryError(f'Не удалось открыть список работ{suffix}. Попробуй позже.') from error
    soup = BeautifulSoup(payload, 'lxml')
    if parts.hostname in FIKBOOKS_HOSTS and parts.path == '/advanced':
        from src.sources.fikbooks import FikbooksError, render_if_needed
        try:
            soup = render_if_needed(soup, response.geturl(), getattr(response, 'status', 200))
        except FikbooksError as error:
            raise DiscoveryError(str(error)) from error
    if (ficbook_search and not soup.select_one(_WORK_SELECTORS)
            and not re.search(r'ничего не найдено|работы не найдены|по (?:вашему|твоему) запросу.{0,60}не найден[оы]|0[ ]+(?:работ|фанфиков)', soup.get_text(' ', strip=True), re.I)):
        raise FicbookSearchChallenge(url)
    return soup, response.geturl()


def _search_ranobelib(source, title, params):
    if any(name == 'genres[]' and not re.fullmatch(r'[1-9][0-9]{0,5}', value)
           for name, value in params):
        raise DiscoveryError('Укажи числовой ID жанра RanobeLIB.')
    opener = build_safe_opener(frozenset({'api.cdnlibs.org'}))
    works = {}
    more = True
    for page in range(1, MAX_PAGES + 1):
        request = Request(f'{source.url}?{urlencode([*params, ("page", page)])}',
                          headers={'Referer': 'https://ranobelib.me/', 'Accept': 'application/json'})
        try:
            with opener.open(request, timeout=request_timeout()) as response:
                data = json.loads(read_bounded(response))
        except (URLError, ValueError, TimeoutError) as error:
            if isinstance(error, HTTPError):
                from src.sources.ranobelib import check_site_restriction
                with error:
                    check_site_restriction(error)
            raise DiscoveryError('Каталог RanobeLIB временно недоступен.') from error
        if not isinstance(data, dict) or not isinstance(data.get('data'), list):
            raise DiscoveryError('RanobeLIB вернул неизвестный формат выдачи.')
        for item in data['data']:
            if not isinstance(item, dict) or item.get('site') != 3:
                continue
            slug, name = item.get('slug_url'), item.get('rus_name') or item.get('name')
            if isinstance(slug, str) and source.work_path.fullmatch(slug) and isinstance(name, str) and name.strip():
                url = f'https://ranobelib.me/ru/{slug}'
                works[url] = WorkResult(name.strip()[:240], url)
        meta = data.get('meta')
        if not isinstance(meta, dict) or not isinstance(meta.get('has_next_page'), bool):
            raise DiscoveryError('RanobeLIB не сообщил, есть ли следующая страница.')
        more = meta['has_next_page']
        seed = meta.get('seed')
        if page == 1 and isinstance(seed, str) and re.fullmatch(r'[a-zA-Z0-9_-]{1,80}', seed):
            params = [*params, ('seed', seed)]
        if not more or len(works) >= MAX_RESULTS:
            break
    return WorkList(f'{source.name} · {title}' if title else source.name, 'https://ranobelib.me/ru/catalog',
                    tuple(works.values())[:MAX_RESULTS], not more and len(works) <= MAX_RESULTS)


_WATTPAD_LENGTHS = {'oneToTen': (1, 10), 'tenToTwenty': (10, 20),
                    'twentyToFifty': (20, 50), 'moreThanFifty': (50, float('inf'))}
_WATTPAD_HOSTS = frozenset({'www.wattpad.com'})
_WATTPAD_V4 = 'https://www.wattpad.com/v4/search/stories/'
_WATTPAD_V3 = 'https://www.wattpad.com/api/v3/stories'


def _wattpad_matches(story, filters, now):
    length = story.get('numParts')
    lengths = filters.get('length', ())
    if lengths and (type(length) is not int or not any(
            _WATTPAD_LENGTHS[value][0] <= length <= _WATTPAD_LENGTHS[value][1] for value in lengths)):
        return False
    periods = filters.get('lastUpdated', ())
    if periods:
        today = now.date()
        starts = {'day': today, 'month': today.replace(day=1), 'year': today.replace(month=1, day=1)}
        published = story.get('lastPublishedPart')
        modified = story.get('modifyDate') or (published.get('createDate') if isinstance(published, dict) else None)
        try:
            updated = datetime.fromisoformat(modified)
        except (ValueError, TypeError):
            return False
        updated = updated.replace(tzinfo=timezone.utc) if updated.tzinfo is None else updated.astimezone(timezone.utc)
        if not (('week' in periods and now - timedelta(hours=168) <= updated <= now)
                or any(starts[value] <= updated.date() <= today for value in periods if value in starts)):
            return False
    return 'complete' not in filters.get('content', ()) or story.get('completed') is True


def _wattpad_ranges(selected):
    ranges = []
    for low, high in sorted(_WATTPAD_LENGTHS[value] for value in selected):
        if ranges and low <= ranges[-1][1] + 1:
            previous_low, previous_high = ranges[-1]
            ranges[-1] = previous_low, max(previous_high, high)
        else:
            ranges.append((low, high))
    if not ranges:
        return [()]
    return [
        (('minParts', str(low)),) if high == float('inf') else (('minParts', str(low)), ('maxParts', str(high)))
        for low, high in ranges
    ]


def _wattpad_next(endpoint, target):
    if not isinstance(target, str) or not target:
        return None
    try:
        page = require_https_url(urljoin(endpoint, target), _WATTPAD_HOSTS)
    except (URLError, ValueError):
        return None
    if page.path.rstrip('/') != urlsplit(endpoint).path.rstrip('/'):
        return None
    navigation = {}
    for key, value in parse_qsl(page.query):
        if key in {'offset', 'page'} and re.fullmatch(r'[0-9]{1,9}', value):
            navigation[key] = value
        elif key == 'cursor' and 0 < len(value) <= 1024 and value.isprintable():
            navigation[key] = value
    return tuple(sorted(navigation.items())) or None


def _search_wattpad(source, title, params):
    filters = _ficbook_query(params)
    tags = [f'#{tag.lstrip("#")}' for tag in filters.get('tag', ()) if tag.lstrip('#')]
    term = ' '.join(part for part in (title, *tags) if part)
    if not term:
        raise DiscoveryError('Введи название или тег, с которого начать поиск Wattpad.')
    search_url = f'{source.url}/{quote(term, safe="")}/stories'
    lengths, periods, content = (filters.get(key, ()) for key in ('length', 'lastUpdated', 'content'))
    week_on_server = 'week' in periods and set(periods) <= {'day', 'week'}
    native = bool(lengths or week_on_server or content)
    endpoint = _WATTPAD_V4 if native else _WATTPAD_V3
    opener = build_safe_opener(_WATTPAD_HOSTS)
    date_field = 'lastPublishedPart(createDate)' if native else 'modifyDate'
    fields = f'stories(id,title,numParts,{date_field},completed),nextUrl,total'
    query = [('query', term), ('limit', '15' if native else '20'), ('fields', fields)]
    if 'complete' in content:
        query.append(('filter', 'complete'))
    if week_on_server:
        query.append(('updateYoungerThan', '168'))
    # The website names these parameters after the stories to retain.
    query.extend((key, '1') for option, key in (('free', 'paid'), ('paid', 'free')) if option in content)
    local_filters = {
        'length': lengths,
        'lastUpdated': () if week_on_server else periods,
        'content': ('complete',) if 'complete' in content else (),
    }
    pending = deque((bounds, ()) for bounds in _wattpad_ranges(lengths))
    works, seen = {}, set()
    complete = True
    now = datetime.now(timezone.utc)
    for _ in range(MAX_PAGES):
        if not pending or len(works) >= MAX_RESULTS:
            break
        bounds, navigation = pending.popleft()
        seen.add((bounds, navigation))
        request = Request(f'{endpoint}?{urlencode([*query, *bounds, *navigation])}', headers={
            'Referer': search_url, 'User-Agent': 'FicbookDownloadBot/1.0', 'Accept': 'application/json',
        })
        try:
            with opener.open(request, timeout=request_timeout()) as response:
                effective = require_https_url(response.geturl(), _WATTPAD_HOSTS)
                actual = dict(parse_qsl(effective.query))
                if (effective.path.rstrip('/') != urlsplit(endpoint).path.rstrip('/')
                        or any(actual.get(key) != value for key, value in (*query, *bounds, *navigation)
                               if key not in {'fields', 'limit'})):
                    raise DiscoveryError('Wattpad перенаправил поиск на другую страницу.')
                data = json.loads(read_bounded(response))
        except (URLError, ValueError, TimeoutError) as error:
            if isinstance(error, HTTPError):
                error.close()
            if works:
                complete = False
                break
            raise DiscoveryError('Поиск Wattpad временно недоступен.') from error
        if not isinstance(data, dict) or not isinstance(data.get('stories'), list):
            raise DiscoveryError('Wattpad вернул неизвестный формат выдачи.')
        for story in data['stories']:
            if not isinstance(story, dict) or not _wattpad_matches(story, local_filters, now):
                continue
            identifier, name = str(story.get('id', '')), story.get('title')
            if re.fullmatch(r'[1-9][0-9]{0,17}', identifier) and isinstance(name, str) and name.strip():
                url = f'https://www.wattpad.com/story/{identifier}'
                works[url] = WorkResult(name.strip()[:240], url)
        next_url = data.get('nextUrl')
        if next_url:
            next_page = _wattpad_next(endpoint, next_url)
            if next_page is None or (bounds, next_page) in seen:
                complete = False
            else:
                pending.append((bounds, next_page))
    return WorkList(f'Wattpad · {term}', search_url, tuple(works.values())[:MAX_RESULTS],
                    complete and not pending and len(works) <= MAX_RESULTS)


def _page_links(soup, url):
    for anchor in soup.select('.pagination a[href], .paginator a[href], a[rel~="next"][href], link[rel~="next"][href]'):
        yield urljoin(url, anchor['href'])


@bounded_operation
def load_author(url: str) -> WorkList:
    base = ficbook_author_url(url)
    if base is None:
        raise DiscoveryError('Нужна ссылка на профиль автора Ficbook.')

    def allowed(target):
        if ficbook_author_url(target) != base:
            return False
        parts = urlsplit(target)
        if parts.scheme != 'https':
            return False
        query = parse_qsl(parts.query, keep_blank_values=True)
        return not query or (len(query) == 1 and query[0][0] in {'page', 'p'}
                             and re.fullmatch(r'[1-9][0-9]{0,3}', query[0][1]))

    opener = build_safe_opener(FICBOOK_HOSTS)
    pending = [base]
    seen = set()
    works = {}
    name = ''
    recognized_empty = False
    while pending and len(seen) < MAX_PAGES and len(works) < MAX_RESULTS:
        target = pending.pop(0)
        soup, effective = _read(opener, target, allowed)
        seen.add(target)
        heading = soup.select_one('main h1, h1')
        if not name and heading:
            name = heading.get_text(' ', strip=True)[:160]
        seen.add(effective)
        main = soup.select_one('main') or soup
        for sidebar in main.select('header, footer, aside, .recommendations, .recommended-fanfics'):
            sidebar.decompose()
        works.update((work.url, work) for work in _results(main, effective, FICBOOK_HOSTS, _FICBOOK_WORK, _WORK_SELECTORS))
        recognized_empty |= bool(re.search(r'(?:нет (?:фанфиков|работ)|не опубликовал[аи]? ни одной работы)',
                                          main.get_text(' ', strip=True), re.I))
        pages = list(_page_links(main, effective))
        pages.extend(urljoin(effective, a['href']) for a in main.select('a[href]')
                     if urlsplit(urljoin(effective, a['href'])).path.rstrip('/') == urlsplit(base).path + '/fanfics'
                     and not urlsplit(a['href']).query)
        for page in pages:
            if page not in seen and page not in pending and allowed(page):
                pending.append(page)
        pending.sort(key=_page_number)
    if not name or (not works and not recognized_empty):
        raise DiscoveryError('Не удалось распознать список работ в профиле Ficbook.')
    return WorkList(name, base, tuple(works.values())[:MAX_RESULTS], not pending and len(works) <= MAX_RESULTS)


@bounded_operation
def search_works(source: SearchSource, title: str, filters: dict[str, str] | FicbookSearch | list[tuple[str, str]]) -> WorkList:
    if source is SEARCH_SOURCES['ranobeme']:
        from src.sources.ranobeme import search
        if not title.strip():
            raise DiscoveryError('Введи название книги Ranobe.me.')
        return search(title)
    if source is SEARCH_SOURCES['ranobehub']:
        from src.sources.ranobehub import search
        if not title.strip():
            raise DiscoveryError('Введи название книги RanobeHub.')
        return search(title)
    base_url = source.url
    native = isinstance(filters, list)
    ficbook = isinstance(filters, FicbookSearch)
    if ficbook:
        if source is not SEARCH_SOURCES['ficbook']:
            raise DiscoveryError('Эти фильтры доступны только для Ficbook.')
        params, finished = filters.params(), ''
    elif native:
        params = [*source.fixed, *filters]
        finished = ''
        if source is SEARCH_SOURCES['ao3'] and not params:
            params = [('work_search[query]', '')]
        if source is SEARCH_SOURCES['ao3_tags']:
            if not title:
                raise DiscoveryError('Введи название основной метки AO3.')
            params = [(name, ao3_tag_param(value) if name == 'tag_id' else value) for name, value in params]
        if source is SEARCH_SOURCES['zahleb'] and not title:
            raise DiscoveryError('Введи поисковый запрос для Взахлёб.')
        if source is SEARCH_SOURCES['wattpad']:
            return _search_wattpad(source, title, params)
        elif source is SEARCH_SOURCES['litnet'] and not title:
            base_url = 'https://litnet.com/ru/top/all'
            primary_genre = next((value.partition(':')[2] for name, value in params if name == 'genre1'), '')
            if re.fullmatch(r'[a-z0-9-]+', primary_genre):
                base_url = f'https://litnet.com/ru/top/{primary_genre}'
            params = [(name, value.partition(':')[0] if name == 'genre1' else value)
                      for name, value in params]
            if params:
                params.append(('action', 'filter'))
        elif source is SEARCH_SOURCES['litnet']:
            if any(name not in {'q', 'onlyFinished'} for name, _ in params):
                raise DiscoveryError('На Litnet поиск по названию и подбор по каталогу работают отдельно. '
                                     'Очисти название или сбрось раздел «Каталог».')
            finished = 'да' if ('onlyFinished', 'on') in params else ''
            params = [(name, value) for name, value in params if name == 'q']
    else:
        fields = {source.title_field: title, **dict(source.fixed)}
        fields.update({field: filters[label] for label, field in source.filters if field and filters.get(label)})
        params = list(fields.items())
        finished = filters.get('Только завершённые', '').casefold()
    if source.json_catalog:
        return _search_ranobelib(source, title, params)
    if finished not in {'', 'да', 'нет'}:
        raise DiscoveryError('Для фильтра «Только завершённые» укажи «да» или «нет».')
    parts = urlsplit(base_url)
    host = parts.hostname.removeprefix('www.')
    hosts = frozenset({host, 'www.' + host})
    url = f'{base_url}?{urlencode(params)}' if params else base_url
    expected = _ficbook_query(params) if ficbook or native else None

    def allowed(target):
        try:
            page = require_https_url(target, hosts)
        except (ValueError, URLError):
            return False
        query = parse_qsl(page.query, keep_blank_values=True)
        if ficbook:
            canonical = re.fullmatch(r'/find-fanfics-[0-9]{1,20}/?', page.path)
            return bool((canonical or page.path == parts.path)
                        and (_ficbook_query(query) == expected or canonical and _page_only(query)))
        if native:
            actual = _ficbook_query(query)
            if source is SEARCH_SOURCES['litnet'] and not title:
                return _litnet_path(page.path, parts.path, actual, expected)
            return (unquote(page.path).rstrip('/') == unquote(parts.path).rstrip('/')
                    and all(actual.get(key) == values for key, values in expected.items()))
        actual = dict(query)
        return page.path == parts.path and all(actual.get(key) == value for key, value in params)

    opener = build_safe_opener(hosts)
    pending, seen, works = [url], set(), {}
    while pending and len(seen) < MAX_PAGES and len(works) < MAX_RESULTS:
        target = pending.pop(0)
        try:
            soup, effective = _read(opener, target, allowed)
        except FicbookSearchChallenge:
            from src.sources.ficbook_search_browser import read_search, SearchBrowserError
            try:
                soup, effective = read_search(target, allowed)
            except SearchBrowserError as browser_error:
                if browser_error.reason in {'browser_challenge', 'browser_unavailable'}:
                    raise FicbookSearchChallenge(url) from browser_error
                raise DiscoveryError(str(browser_error)) from browser_error
        seen.update((target, effective))
        if ficbook:
            soup = soup.select_one('#result') or soup.select_one('main') or soup
            for sidebar in soup.select('header, footer, aside, .recommendations, .recommended-fanfics'):
                sidebar.decompose()
        recognized = bool(soup.select_one(source.selector))
        if source.name == 'Litnet':
            for card in soup.select('.book-item'):
                price = card.select_one('.item-price')
                if (price is None or price.get_text(' ', strip=True).casefold() != 'бесплатно'
                        or (finished == 'да' and not card.select_one('.book-status-full'))):
                    card.decompose()
        items = list(_results(soup, effective, hosts, source.work_path, source.selector))
        if not items and not recognized and not re.search(r'(?:ничего не найдено|работы не найдены|'
                                       r'по (?:вашему|твоему) запросу.{0,60}не найден[оы]|'
                                       r'0\s+(?:works|работ|фанфиков|results)|не нашли|'
                                       r'no (?:works|results|stories)(?: found)?)',
                                       soup.get_text(' ', strip=True), re.I):
            raise DiscoveryError('Не удалось распознать выдачу площадки. Попробуй позже.')
        works.update((work.url, work) for work in items)
        pages = list(_page_links(soup, effective))
        if native and source is SEARCH_SOURCES['hogwartsnet']:
            pages.extend(urljoin(effective, anchor['href']) for anchor in soup.select('a[href*="findex.php?page="]'))
        for page in pages:
            if ficbook:
                target_parts = urlsplit(page)._replace(fragment='')
                page = target_parts.geturl()
                if target_parts.path == parts.path:
                    query = parse_qsl(target_parts.query, keep_blank_values=True)
                    if query and _page_only(query):
                        page = target_parts._replace(query=urlencode((*params, *query)), fragment='').geturl()
                elif target_parts.path != urlsplit(effective).path:
                    continue
            elif native and urlsplit(page).path == parts.path:
                target_parts = urlsplit(page)
                p = _page_number(page)
                if p > 1 and not allowed(page):
                    navigation = [pair for pair in parse_qsl(target_parts.query) if pair[0] in {'p', 'page'}]
                    page = target_parts._replace(query=urlencode((*params, *navigation)), fragment='').geturl()
            if page not in seen and page not in pending and allowed(page):
                pending.append(page)
        pending.sort(key=_page_number)
    return WorkList(f'{source.name} · {title}' if title else f'Поиск по {source.name}',
                    url, tuple(works.values())[:MAX_RESULTS],
                    not pending and len(works) <= MAX_RESULTS)


def _page_only(query):
    return not query or (len(query) == 1 and query[0][0] in {'p', 'page'}
                         and re.fullmatch(r'[1-9][0-9]{0,3}', query[0][1]))


def _litnet_path(path, initial_path, actual, expected):
    prefix, _, alias = path.rstrip('/').rpartition('/')
    _, _, initial_alias = initial_path.rpartition('/')
    if prefix not in {'/ru/top', '/ru/genre'}:
        return False
    if alias == initial_alias:
        return all(actual.get(key) == values for key, values in expected.items())
    flags = {name for name in ('onlyFinished', 'onlyBrandNew', 'onlyBestsellers', 'onlyRent', 'audio')
             if expected.get(name) == ['on']}
    tokens = set(alias.split('-i-'))
    if initial_alias != 'all':
        tokens.discard(initial_alias)
        if not alias.startswith(f'{initial_alias}-i-'):
            return False
    return bool(flags and tokens == {f'o-{name}' for name in flags}
                and all(actual.get(key) == values for key, values in expected.items()
                        if key not in flags | {'action', 'genre1'}))


def _ficbook_query(query):
    fields = defaultdict(list)
    exclusion_flags = {name for name, _ in EXCLUSIONS.values()}
    for name, value in query:
        if name not in {'p', 'page'} and (value or name == 'find'):
            if value == 'on' and name in exclusion_flags:
                value = '1'
            fields[re.sub(r'\[[0-9]+\]$', '[]', name)].append(value)
    return {name: values if name.endswith('[chars][]') else sorted(values)
            for name, values in fields.items()}


def _page_number(url):
    query = dict(parse_qsl(urlsplit(url).query))
    value = query.get('page', query.get('p', '1'))
    return int(value) if re.fullmatch(r'[0-9]{1,9}', value) else 1
