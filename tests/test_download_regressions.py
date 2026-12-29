import unittest
from io import BytesIO
from unittest.mock import AsyncMock, patch
from zipfile import ZipFile
from xml.etree import ElementTree as ET

from bs4 import BeautifulSoup

from src.bot import app
from src.core.download_queue import DownloadQueuePool
from src.core.models import Chapter, Story
from src.exporters.epub import build_epub
from src.sources.ao3_browser import BrowserTransientError
from src.sources.ficbook import FicbookClient, FicbookError, FicbookPaidContentError


class DownloadRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_ao3_work_yields_ticket_and_request_lock(self):
        queues = DownloadQueuePool()
        queue = queues.assign('https://archiveofourown.org/works/1').queue
        async def fail():
            raise FicbookError('incomplete') from BrowserTransientError('temporary')
        async def fetch(operation):
            return await app._run_site_request(queues, operation, AsyncMock(), (), ao3=True, cyclic=True)
        for _ in range(3):
            with self.assertRaises(app._RetryWork):
                await queue.run(lambda: fetch(fail))
            self.assertFalse(queues.ao3_request_lock.locked())
            self.assertEqual(await queue.run(lambda: fetch(AsyncMock(return_value='next'))), 'next')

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
        story = Story('Title', 'Author', 'https://ficbook.net/readfic/123', chapters=[Chapter('Test', html)])
        with ZipFile(BytesIO(build_epub(story))) as archive:
            page = ET.fromstring(archive.read('OEBPS/chapter-0001.xhtml'))
        self.assertEqual([''.join(p.itertext()) for p in page.findall('.//{*}p')], lines)
