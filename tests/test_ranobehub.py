import json
import unittest
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zipfile import ZipFile
from xml.etree import ElementTree as ET

from bs4 import BeautifulSoup

from src.bot import app
from src.bot.discovery import offer_hub
from src.core.download_queue import DownloadQueuePool
from src.core.models import Chapter, Story
from src.exporters.epub import build_epub
from src.sources.ao3_browser import BrowserTransientError
from src.sources.ficbook import FicbookClient, FicbookError, FicbookPaidContentError
from src.sources.ranobehub import _contents
from src.sources.registry import normalize_url, is_supported_story_url


URL = 'https://ranobehub.org/ranobe/2113-the-artist-who-paints-dungeon'
BOOK = '<h1 class="book-title-cyrillic">Test</h1><div class="book-chapter-count">2 главы</div>'.encode()


def batch(offset, cid):
    row = dict(id=cid, volume=1, number=offset+1, bookId=2113, title='Test')
    return json.dumps(dict(total=2, offset=offset, items=[row], nextOffset=offset+1)).encode()


class HubTests(unittest.IsolatedAsyncioTestCase):
    def test_normalize(self):
        self.assertEqual(normalize_url(URL + '/chapter/12?q=9'), URL)
        self.assertFalse(is_supported_story_url(URL + '/../../etc'))
        self.assertFalse(is_supported_story_url(URL.replace('.org', '.org.example')))

    def test_incomplete_and_repeated_page_rejected(self):
        for second in (batch(1, 1), batch(0, 2), b'{}'):
            with patch('src.sources.ranobehub._get', side_effect=[batch(0, 1), second]):
                with self.assertRaises(FicbookError):
                    _contents(2113, 2)

    def test_selection_across_pages(self):
        chapter = b'<div id="reader-content-32"><p>second</p></div>'
        with patch('src.sources.ranobehub._get', side_effect=[BOOK, batch(0, 31), batch(1, 32), chapter]) as get:
            book = FicbookClient().download(URL, chapter_numbers={2})
        self.assertEqual(get.call_args.args[0], URL + '/chapter/32')
        self.assertEqual([c.html for c in book.chapters], ['<p>second</p>'])

    async def test_alternative_requires_choice(self):
        message = SimpleNamespace(chat=SimpleNamespace(id=1), from_user=SimpleNamespace(id=1))
        results = SimpleNamespace(url=URL, works=(SimpleNamespace(url=URL, title='Test'),), complete=True)
        with patch('src.bot.discovery.run_worker', new=AsyncMock(return_value=results)) as search, \
                patch('src.bot.discovery._show', new=AsyncMock()) as show:
            await offer_hub(message, 'https://ranobelib.me/ru/book/223838--dungeon-artist?ui=1')
            self.assertEqual(search.await_args.args[1], 'dungeon artist')
            self.assertIn('Перевод', show.await_args.args[2].title)

    async def test_ao3_work_yields_ticket_and_request_lock(self):
        queues = DownloadQueuePool()
        queue = queues.assign('https://archiveofourown.org/works/1').queue
        retries = iter((60, 300))
        async def fail():
            raise FicbookError('incomplete') from BrowserTransientError('temporary')
        async def fetch(operation):
            return await app._run_site_request(queues, operation, AsyncMock(), (), ao3=True, work_retries=retries)
        for pause in (60, 300):
            with self.assertRaises(app._RetryAO3Work) as caught:
                await queue.run(lambda: fetch(fail))
            self.assertEqual(caught.exception.delay, pause)
            self.assertFalse(queues.ao3_request_lock.locked())
            self.assertEqual(await queue.run(lambda: fetch(AsyncMock(return_value='next'))), 'next')
        with self.assertRaises(FicbookError):
            await queue.run(lambda: fetch(fail))

    def test_paid_after_empty_chapter(self):
        client = FicbookClient()
        pages = ['', '<select><option value="9">1</option></select>', '<div class="reader-text"></div>',
                 '<div class="buy-button-container"><button>Купить</button></div>']
        with patch.object(client.litnet, '_soup', side_effect=[BeautifulSoup(p, 'lxml') for p in pages]):
            with self.assertRaises(FicbookPaidContentError):
                client.download('https://litnet.com/ru/book/example-b123')

    def test_long_epub_chapter_roundtrip(self):
        lines = [f'Абзац {i} — ' + 'текст ' * 22 + 'конец' for i in range(1600)]
        html = ''.join(f'<p>{line}</p>' for line in lines)
        story = Story('Title', 'Author', URL, chapters=[Chapter('Test', html)])
        with ZipFile(BytesIO(build_epub(story))) as archive:
            page = ET.fromstring(archive.read('OEBPS/chapter-0001.xhtml'))
        self.assertEqual([''.join(p.itertext()) for p in page.findall('.//{*}p')], lines)
