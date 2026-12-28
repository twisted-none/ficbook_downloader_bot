"""Public RanobeHub pages and the site's paginated table of contents."""
import json
import re
from io import BytesIO
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit

from bs4 import BeautifulSoup
from PIL import Image

from src.core.limits import bounded_operation, bounded_sleep, check_chapter_count, read_bounded, request_timeout
from src.core.limits import image_is_safe
from src.core.models import Chapter, ChapterPreview, CoverImage, Story, StoryPreview
from src.core.progress import report_title
from src.sources.ficbook import FicbookError, FicbookNotFoundError
from src.sources.registry import HUB_PATH, normalize_url
from src.sources.safe_http import build_safe_opener, UnsafeRequestError

BASE = 'https://ranobehub.org'


def _get(url):
    try:
        with build_safe_opener(frozenset({'ranobehub.org'})).open(url, timeout=request_timeout()) as response:
            if urlsplit(response.geturl()).path.rstrip('/') != urlsplit(url).path.rstrip('/'):
                raise FicbookError('RanobeHub перенаправил запрос на другую страницу.')
            return read_bounded(response)
    except HTTPError as error:
        error.close()
        if error.code in (404, 410):
            raise FicbookNotFoundError('Страница RanobeHub не найдена.') from error
        raise FicbookError(f'RanobeHub вернул HTTP {error.code}.') from error
    except (URLError, OSError, UnsafeRequestError) as error:
        raise FicbookError('Не удалось подключиться к RanobeHub.') from error


def _page(url):
    return BeautifulSoup(_get(url), 'lxml', from_encoding='utf-8')


def search(query):
    from src.sources.discovery import DiscoveryError, WorkList, WorkResult
    url = BASE + '/ranobe?' + urlencode({'q': query})
    try:
        page = _page(url)
    except FicbookError as error:
        raise DiscoveryError(str(error)) from error
    found = {}
    for title in page.select('a[href^="/ranobe/"] h3'):
        path = title.find_parent('a')['href']
        if HUB_PATH.fullmatch(path) and '/chapter/' not in path:
            found[path] = WorkResult(title.get_text(' ', strip=True), BASE + path)
    return WorkList('RanobeHub · ' + query, url, tuple(found.values()), not page.select_one('a[rel="next"], a[href*="page=2"]'))


def _cover(page):
    image = page.select_one('.book-hero-shell img[src^="/_next/image?url=%2Fapi%2Fmedia%2F"]')
    if not image:
        return None
    try:
        data = _get(BASE + image['src'])
        if not image_is_safe(data):
            return None
        with Image.open(BytesIO(data)) as cover:
            if cover.format == 'JPEG':
                return CoverImage(data, 'image/jpeg', 'jpg')
            if cover.format == 'PNG':
                return CoverImage(data, 'image/png', 'png')
    except (FicbookError, OSError, ValueError):
        pass
    return None


def _contents(book_id, expected):
    rows = []
    seen = set()
    while len(rows) < expected:
        url = f'{BASE}/api/books/{book_id}/chapters?sort=asc&offset={len(rows)}&limit=100'
        try:
            data = json.loads(_get(url))
            if data['total'] != expected or data['offset'] != len(rows) or not data['items']:
                raise ValueError
            for item in data['items']:
                cid = item['id']
                if (type(cid) is not int or cid <= 0 or cid in seen or item['bookId'] != book_id
                        or item.get('isDraft') or item.get('scheduledFor')):
                    raise ValueError
                seen.add(cid)
                title = str(item.get('title') or f"Глава {item['number']}")
                rows.append(ChapterPreview(len(rows) + 1, f"Том {item['volume']}. {title}", str(cid)))
            if len(rows) > expected or (len(rows) < expected and data.get('nextOffset') != len(rows)):
                raise ValueError
        except (KeyError, TypeError, ValueError) as error:
            raise FicbookError('RanobeHub вернул неполное оглавление. Попробуй позже.') from error
    return rows


@bounded_operation
def load(url, progress=None, chapter_numbers=None, *, preview=False):
    root = normalize_url(url)
    page = _page(root)
    title = page.select_one('h1.book-title-cyrillic, .book-copy h1')
    count = page.select_one('.book-chapter-count')
    match = count and re.match(r'([\d\s]+)', count.get_text(strip=True))
    if not title or not match:
        raise FicbookError('Не удалось прочитать карточку RanobeHub.')
    expected = int(''.join(match[1].split()))
    if not 0 < expected <= 50000:
        raise FicbookError('Не удалось определить число глав RanobeHub.')
    author = page.select_one('.book-copy a[href^="/author/"]')
    status = page.select_one('.book-copy a[href*="status="]')
    meta = dict(title=title.get_text(' ', strip=True), author=author.get_text(' ', strip=True) if author else 'Автор неизвестен',
                source_url=root, status=status.get_text(strip=True).lower().replace('завершено', 'завершён') if status else '')
    report_title(progress, meta['title'])
    rows = _contents(int(urlsplit(root).path.split('/')[2].split('-')[0]), expected)
    if preview:
        return StoryPreview(**meta, chapters=rows)
    selected = [c for c in rows if chapter_numbers is None or c.index in chapter_numbers]
    if not selected or (chapter_numbers is not None and len(selected) != len(chapter_numbers)):
        raise FicbookError(f'В работе {expected} глав. Проверь номера.')
    check_chapter_count(len(selected))
    chapters = []
    for i, row in enumerate(selected, 1):
        if i > 1:
            bounded_sleep(1)
        if progress:
            progress(f'Скачиваю главы: {i}/{len(selected)}')
        link = root + '/chapter/' + row.source_id
        body = _page(link).select_one('#reader-content-' + row.source_id)
        if not body or not body.get_text(strip=True):
            raise FicbookError(f'RanobeHub не отдал текст главы {row.index}.')
        for tag in body.select('script, style, iframe, button, form'):
            tag.decompose()
        for tag in body.find_all(True):
            if tag.name in ('p','br','b','strong','i','em','s','u','blockquote','hr','sub','sup','h2','h3','div'):
                tag.attrs.clear()
            else:
                tag.unwrap()
        chapters.append(Chapter.from_download(row.title, body.decode_contents(), link))
    description = page.select_one('.book-description-copy')
    return Story(**meta, chapters=chapters, cover=_cover(page),
                 description=description.get_text(' ', strip=True) if description else '')
