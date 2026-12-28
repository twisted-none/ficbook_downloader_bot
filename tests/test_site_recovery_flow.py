import asyncio
from io import BytesIO
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from urllib.error import HTTPError

from bs4 import BeautifulSoup

from src.bot import app
from src.core.download_queue import DownloadQueuePool
from src.sources.ao3_browser import BrowserTransientError
from src.sources.ficbook import (
    FicbookClient, FicbookError, FicbookNotFoundError, MissingWorkError,
    RanobelibSiteUnavailableError, _is_rate_limited,
)


class SiteRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def test_litnet_only_book_404_is_missing(self):
        client = FicbookClient()
        url = 'https://litnet.com/ru/book/test-b123'
        for path in (url, url.replace('/book/', '/reader/')):
            error = HTTPError(path, 404, 'missing', {}, BytesIO())
            with patch.object(client.litnet._opener, 'open', side_effect=error), self.assertRaises(FicbookError) as caught:
                client.preview(url)
            self.assertEqual(isinstance(caught.exception, MissingWorkError), path == url)

    def test_hogwarts_missing_vs_bad_html(self):
        for text, missing in [('Такого фанфика не существует.', True), ('broken', False)]:
            with self.assertRaises(FicbookError) as caught:
                FicbookClient()._hogwartsnet_metadata(BeautifulSoup(text, 'lxml'), '')
            self.assertEqual(isinstance(caught.exception, FicbookNotFoundError), missing)

    def test_ranobelib_ip_block_vs_private_work(self):
        client = FicbookClient()
        url = 'https://ranobelib.me/ru/book/223838--dungeon-artist'
        for body, blocked in [(b'DDoS-Guard Restricted access from your current IP', True), (b'Forbidden', False)]:
            error = HTTPError(url, 403, 'denied', {}, BytesIO(body))
            with patch.object(client.ranobelib._api_opener, 'open', side_effect=error), self.assertRaises(FicbookError) as caught:
                client.download(url)
            self.assertEqual(isinstance(caught.exception, RanobelibSiteUnavailableError), blocked)

    def test_work_id_does_not_trigger_rate_limit(self):
        self.assertFalse(_is_rate_limited(ConnectionError('failed /works/429987')))
        self.assertTrue(_is_rate_limited(Exception('HTTP Error 429')))

    def test_ranobelib_api_unavailable_is_distinct_from_access_denied(self):
        client = FicbookClient()
        url = 'https://ranobelib.me/ru/book/223838--dungeon-artist'
        client.ranobelib._retry_attempts = 1
        error = HTTPError(url, 503, 'offline', {}, BytesIO())
        with patch.object(client.ranobelib._api_opener, 'open', side_effect=error):
            with self.assertRaises(app.RanobelibApiError):
                client.preview(url)

    async def test_queue_reports_ranobelib_delay(self):
        queues = DownloadQueuePool()
        queues.ranobelib_retry_at = 1000
        message = SimpleNamespace(chat=SimpleNamespace(id=1), from_user=SimpleNamespace(id=1), answer=AsyncMock())
        with patch.object(app, 'monotonic', return_value=100):
            await app.on_queue_command(message, 1, queues)
        self.assertIn('ограничение доступа RanobeLIB · следующая попытка примерно через 15 мин.',
                      message.answer.await_args.args[0])

    async def test_pause_is_scoped_and_retries_only_fetch(self):
        for ao3 in (True, False):
            queues = DownloadQueuePool()
            failure = FicbookError('temporary') if ao3 else RanobelibSiteUnavailableError('blocked')
            if ao3:
                failure.__cause__ = BrowserTransientError('incomplete')
            operation = AsyncMock(side_effect=[failure, 'result'])
            progress = SimpleNamespace(start_phase=AsyncMock())
            clock = [100.0]
            async def wait(delay):
                clock[0] += delay
                self.assertAlmostEqual(delay, 60 if ao3 else 900, delta=2)
                # An incomplete individual work must not block unrelated AO3 requests.
                self.assertFalse(queues.ao3_request_lock.locked())
                self.assertEqual(queues.ranobelib_request_lock.locked(), not ao3)
            with (patch.object(app, 'asyncio', SimpleNamespace(sleep=wait, wait_for=asyncio.wait_for)),
                  patch.object(app, 'monotonic', side_effect=lambda: clock[0])):
                result = await app._run_site_request(queues, operation, progress, ('epub',), ao3=ao3)
            self.assertEqual(result, 'result')
            self.assertEqual(operation.await_count, 2)
            self.assertFalse(queues.is_site_unavailable('ranobelib.me'))
            self.assertFalse(queues.ao3_request_lock.locked())
            self.assertFalse(queues.ranobelib_request_lock.locked())

    async def test_long_outage_one_admin_notice_and_recovery(self):
        queues = DownloadQueuePool()
        sender = AsyncMock()
        progress = SimpleNamespace(start_phase=AsyncMock())
        operation = AsyncMock(side_effect=[app.RanobelibApiError('offline')] * 26 + ['ok'])
        clock = [0.0]

        async def wait(delay):
            clock[0] += delay

        with (patch.object(app, 'asyncio', SimpleNamespace(sleep=wait, wait_for=asyncio.wait_for)),
              patch.object(app, 'monotonic', side_effect=lambda: clock[0])):
            result = await app._run_site_request(queues, operation, progress, ('epub',), ao3=False,
                                                 notify=(sender, 12))
        self.assertEqual(result, 'ok')
        sender.send_message.assert_awaited_once()
        self.assertIn('API', sender.send_message.await_args.args[1])
        self.assertFalse(queues.outage_reported)
        self.assertFalse(queues.outage_started)
        self.assertFalse(queues.ranobelib_api_down)

    async def test_interval_between_downloads_releases_lock_after_completion(self):
        queues = DownloadQueuePool()
        progress = SimpleNamespace(start_phase=AsyncMock())
        state = app.DownloadProgressState(source_url='https://archiveofourown.org/works/1')
        wait = AsyncMock()
        with (patch.object(app, 'asyncio', SimpleNamespace(sleep=wait, wait_for=asyncio.wait_for)),
              patch.object(app, 'monotonic', return_value=100)):
            for _ in range(2):
                await app._run_ao3_request(queues, AsyncMock(), progress, ('txt',), state=state)
        wait.assert_awaited_once_with(60)
        self.assertFalse(queues.ao3_request_lock.locked())
