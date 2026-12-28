"""Reader for publicly listed Ranobe.me chapters."""
import re
from io import BytesIO
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit

from bs4 import BeautifulSoup
from PIL import Image

from src.core.limits import (bounded_operation, bounded_sleep, check_chapter_count, image_is_safe,
                             read_bounded, request_timeout)
from src.core.models import Story, Chapter, StoryPreview, ChapterPreview, CoverImage
from src.core.progress import report_title
from src.sources.ficbook import FicbookError, FicbookNotFoundError
from src.sources.registry import normalize_url
from src.sources.safe_http import build_safe_opener, UnsafeRequestError

BASE = 'https://ranobe.me'


def _get(url):
    try:
        with build_safe_opener(frozenset({'ranobe.me'})).open(url, timeout=request_timeout()) as r:
            if urlsplit(r.geturl()).path.rstrip('/') != urlsplit(url).path.rstrip('/'):
                raise FicbookNotFoundError('Страница Ranobe.me недоступна.')
            return read_bounded(r)
    except HTTPError as error:
        error.close()
        if error.code in (404, 410):
            raise FicbookNotFoundError('Страница Ranobe.me не найдена.') from error
        raise FicbookError(f'Ranobe.me вернул HTTP {error.code}.') from error
    except (URLError, OSError, UnsafeRequestError) as error:
        raise FicbookError('Не удалось подключиться к Ranobe.me.') from error


def _page(url):
    return BeautifulSoup(_get(url), 'lxml', from_encoding='utf-8')


def search(query):
    from src.sources.discovery import DiscoveryError, WorkList, WorkResult
    url = BASE + '/index.php?' + urlencode({'section': 'search', 'str': query})
    try:
        page = _page(url)
    except FicbookError as error:
        raise DiscoveryError(str(error)) from error
    results = {}
    for link in page.select('a[href^="/ranobe"]'):
        title = link.get_text(' ', strip=True)
        if title and re.fullmatch(r'/ranobe[1-9][0-9]{0,14}', link['href']):
            results.setdefault(link['href'], WorkResult(title, BASE + link['href']))
    more = page.select_one('a[rel="next"], a[href*="page="]')
    return WorkList('Ranobe.me · ' + query, url, tuple(results.values()), not more)


def _cover(page):
    node = page.select_one('.FicCover img')
    if not node:
        return None
    path = node.get('data-src') or node.get('src', '')
    if not re.fullmatch(r'/images/covers/[0-9/]+(?:-big)?\.(?:jpe?g|png)', path, re.I):
        return None
    try:
        data = _get(BASE + path)
        if image_is_safe(data):
            with Image.open(BytesIO(data)) as image:
                if image.format in ('JPEG', 'PNG'):
                    return CoverImage(data, Image.MIME[image.format], 'jpg' if image.format == 'JPEG' else 'png')
    except (FicbookError, ValueError, OSError):
        pass
    return None


def _metadata(root, page):
    book = root.removeprefix(BASE)
    title = page.find('h1')
    if not title or not page.select_one('#fic_id') or page.select_one('#fic_id').text.strip() != book[7:]:
        raise FicbookError('Не удалось подтвердить книгу Ranobe.me.')
    fields = {}
    for label in page.select('.tr .title'):
        value = label.find_next_sibling(class_='content')
        if value:
            fields[label.get_text(strip=True).rstrip(':')] = value.get_text(' ', strip=True)
    chapters = {}
    for link in page.select('.FicContents a[href]'):
        match = re.fullmatch(re.escape(book) + r'/([0-9]{1,12})', link['href'])
        if match:
            chapters.setdefault(int(match[1]), link.get_text(' ', strip=True))
    if not chapters:
        raise FicbookNotFoundError('На Ranobe.me нет доступных глав этой книги.')
    count = re.match(r'[\d\s]+', fields.get('Глав в переводе', ''))
    if not count or int(''.join(count[0].split())) != len(chapters):
        raise FicbookError('Ranobe.me вернул неполное оглавление. Попробуй позже.')
    rows = [ChapterPreview(i, chapters[n] or f'Глава {i}', str(n))
            for i, n in enumerate(sorted(chapters), 1)]
    status = fields.get('Статус', '').casefold()
    return StoryPreview(title.get_text(' ', strip=True), fields.get('Автор') or 'Автор неизвестен',
                        root, rows, status='завершён' if status == 'завершено' else status)


@bounded_operation
def load(url, progress=None, chapter_numbers=None, *, preview=False):
    root = normalize_url(url)
    page = _page(root)
    info = _metadata(root, page)
    report_title(progress, info.title)
    if preview:
        return info
    selected = [c for c in info.chapters if chapter_numbers is None or c.index in chapter_numbers]
    if not selected or (chapter_numbers is not None and len(selected) != len(chapter_numbers)):
        raise FicbookError(f'В работе {len(info.chapters)} глав. Проверь номера.')
    check_chapter_count(len(selected))
    chapters = []
    for i, row in enumerate(selected, 1):
        if i > 1:
            bounded_sleep(1)
        if progress:
            progress(f'Скачиваю главы: {i}/{len(selected)}')
        link = root + '/' + row.source_id
        reader = _page(link)
        body = reader.select_one('.ReadContent .chapter#c' + row.source_id)
        if not body or not body.select_one('p.fict'):
            raise FicbookError(f'Ranobe.me не отдал текст главы {row.index}.')
        for tag in body.select('script, style, iframe, form, button'):
            tag.decompose()
        for tag in body.find_all(True):
            if tag.name in ('p', 'br', 'i', 'b', 'u', 'strong', 'em', 'blockquote', 'hr', 's', 'sup', 'sub'):
                tag.attrs.clear()
            else:
                tag.unwrap()
        if not body.get_text(strip=True):
            raise FicbookError(f'Ranobe.me вернул пустую главу {row.index}.')
        chapters.append(Chapter.from_download(row.title, body.decode_contents(), link))
    summary = page.select_one('.summary_text_fic3')
    return Story(info.title, info.author, root, status=info.status, chapters=chapters, cover=_cover(page),
                 description=summary.get_text(' ', strip=True) if summary else '')
