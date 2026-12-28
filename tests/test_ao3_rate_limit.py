import asyncio
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
from urllib.error import HTTPError

from src.bot import app
from src.bot.ficbook_search import _run_catalog_preview
from src.core.download_queue import AO3ReadPausedError, DownloadQueuePool
from src.core.models import Story
from src.sources.ao3_status import AO3RateLimitError, probe_status
from src.sources.catalog_filters import _public_response
from src.sources.discovery import _read
from src.sources.ficbook import FicbookClient, FicbookRateLimitError


URL = 'https://archiveofourown.org/works/95108896'


class AO3RateLimitTests(unittest.IsolatedAsyncioTestCase):
    def test_http_adapter_keeps_retry_after(self):
        from src.sources.ao3_http import AO3Adapter
        response = SimpleNamespace(
            is_redirect=False, is_permanent_redirect=False, status_code=429,
            raw=Mock(headers={}), headers={'Retry-After': '720'}, close=Mock(),
        )
        with patch('requests.adapters.HTTPAdapter.send', return_value=response), \
                patch('src.sources.ao3_http.read_bounded', side_effect=TimeoutError) as read, \
                self.assertLogs('src.sources.ao3_status', 'WARNING') as logs, \
                self.assertRaises(AO3RateLimitError) as caught:
            request = SimpleNamespace(url=URL + '?view_full_work=true&private=fixture-value')
            AO3Adapter().send(request)
        read.assert_not_called()
        self.assertEqual(caught.exception.retry_after, 720)
        self.assertIn('stage=full_work transport=http', logs.output[0])
        self.assertNotIn('fixture-value', logs.output[0])
        response.close.assert_called_once()

    def test_browser_server_forwards_rate_limit(self):
        import json
        from browser.server import Handler
        handler = object.__new__(Handler)
        handler.path = '/works/95108896'
        handler.respond = Mock()
        payload = json.dumps({'work_id': '95108896', 'rate_limited': True, 'retry_after': '720'}).encode()
        with patch('browser.server.download', return_value=payload):
            handler.do_GET()
        handler.respond.assert_called_once_with(429, payload)

    def test_browser_rate_limit_reports_html_export_stage_to_bot(self):
        import json
        from src.sources.ao3_browser import fetch_bundle

        from browser.server import Handler
        handler = Handler.__new__(Handler)
        handler.send_response = Mock()
        handler.send_header = Mock()
        handler.end_headers = Mock()
        handler.wfile = Mock()
        handler.respond(429, json.dumps({'retry_after': '720', 'stage': 'html_export'}).encode())
        headers = dict(call.args for call in handler.send_header.call_args_list)
        error = HTTPError(URL, 429, 'Limited', headers, None)
        with patch.dict('os.environ', {'AO3_BROWSER_URL': 'http://ao3-browser:8000'}), \
                patch('src.sources.ao3_browser.build_opener', return_value=Mock(open=Mock(side_effect=error))), \
                self.assertLogs('src.sources.ao3_status', 'WARNING') as logs, \
                self.assertRaises(AO3RateLimitError) as caught:
            fetch_bundle(URL)
        self.assertEqual(caught.exception.retry_after, 720)
        self.assertIn('stage=html_export transport=camoufox', logs.output[0])

    def test_retry_after_seconds_date_and_invalid_value(self):
        self.assertEqual(AO3RateLimitError({'Retry-After': '720'}).retry_after, 720)
        later = format_datetime(datetime.now(timezone.utc) + timedelta(minutes=10))
        self.assertGreater(AO3RateLimitError({'Retry-After': later}).retry_after, 590)
        self.assertIsNone(AO3RateLimitError({'Retry-After': 'invalid'}).retry_after)

    def test_missing_retry_after_backs_off_and_success_resets_the_delay(self):
        queues = DownloadQueuePool()
        now = 100.0
        for delay in (300, 600, 1200, 2400, 4800, 9600, 19200, 21600, 21600):
            self.assertEqual(queues.record_ao3_rate_limit(None, now=now), delay)
            now += delay
        self.assertEqual(queues.record_ao3_rate_limit(7200, now=now), 7200)
        queues.clear_ao3_rate_limit()
        self.assertEqual(queues.record_ao3_rate_limit(None, now=now), 300)

    async def test_admin_queue_shows_time_until_next_ao3_attempt(self):
        message = SimpleNamespace(from_user=SimpleNamespace(id=1), chat=SimpleNamespace(id=1), answer=AsyncMock())
        queues = DownloadQueuePool()
        entry = SimpleNamespace(payload={'url': URL, 'token': 'queued-ao3'})
        queues.saved_jobs = SimpleNamespace(entries={1: entry}, deferred=set(), paused=False)
        queues.ao3_retry_at = 280.1
        with patch.object(app, 'monotonic', return_value=100):
            await app.on_queue_command(message, 1, queues)
        reply = message.answer.await_args.args[0]
        self.assertIn('AO3: выполняется 0, ждёт 1', reply)
        self.assertIn('следующая попытка примерно через 4 мин.', reply)

    def test_search_and_suggestions_preserve_retry_after(self):
        def limited():
            return HTTPError(URL, 429, 'Limited', {'Retry-After': '720'}, None)

        with self.assertRaises(AO3RateLimitError) as caught:
            _read(Mock(open=Mock(side_effect=limited())), URL, lambda _: True)
        self.assertEqual(caught.exception.retry_after, 720)
        with patch('src.sources.catalog_filters.build_safe_opener',
                   return_value=Mock(open=Mock(side_effect=limited()))), self.assertRaises(AO3RateLimitError) as caught:
            _public_response('https://archiveofourown.org/autocomplete/fandom', 'archiveofourown.org')
        self.assertEqual(caught.exception.retry_after, 720)

    def test_status_probe_preserves_retry_after_without_a_second_request(self):
        with patch.dict('os.environ', {'AO3_BROWSER_URL': 'http://ao3-browser:8000'}), \
                patch('src.sources.ao3_status._probe_http_status', side_effect=AO3RateLimitError({'Retry-After': '720'})), \
                patch('src.sources.ao3_browser.probe_browser_status') as browser, \
                self.assertRaises(AO3RateLimitError) as caught:
            probe_status(propagate_rate_limit=True)
        self.assertEqual(caught.exception.retry_after, 720)
        browser.assert_not_called()

    async def test_search_rate_limit_pauses_suggestions_and_downloads_but_not_other_sites(self):
        queues = DownloadQueuePool()
        clock = [100.0]
        search = AsyncMock(side_effect=AO3RateLimitError({}))
        suggestions = AsyncMock()
        unrelated = AsyncMock(return_value='ok')
        work = AsyncMock(return_value='story')
        pauses = []

        async def sleep(delay):
            pauses.append(delay)
            clock[0] += delay
        fake_asyncio = SimpleNamespace(sleep=sleep, wait_for=asyncio.wait_for)
        with (patch('src.core.download_queue.monotonic', side_effect=lambda: clock[0]),
              patch.object(app, 'monotonic', side_effect=lambda: clock[0]),
              patch.object(app, 'asyncio', fake_asyncio)):
            with self.assertRaises(AO3ReadPausedError):
                await _run_catalog_preview(queues, 'ao3', search, 1)
            with self.assertRaises(AO3ReadPausedError):
                await _run_catalog_preview(queues, 'ao3_tags', suggestions, 1)
            self.assertEqual(await _run_catalog_preview(queues, 'wattpad', unrelated, 1), 'ok')
            self.assertEqual(await app._run_ao3_request(
                queues, work, SimpleNamespace(start_phase=AsyncMock()), ('epub',)), 'story')
        suggestions.assert_not_awaited()
        work.assert_awaited_once()
        self.assertEqual(pauses, [300])
        self.assertEqual(queues.ao3_retry_at, 0)

    def test_download_and_preview_preserve_rate_limit(self):
        for method, internal in (('download', '_download_once'), ('preview', '_preview_once')):
            client = FicbookClient()
            error = FicbookRateLimitError('Limited', retry_after=720)
            with self.subTest(method=method), patch.object(client, internal, side_effect=error), \
                    self.assertRaises(FicbookRateLimitError) as caught:
                getattr(client, method)(URL)
            self.assertIs(caught.exception, error)

    async def test_shared_pause_retries_one_request_before_next_job(self):
        queues = DownloadQueuePool()
        progress = SimpleNamespace(start_phase=AsyncMock())
        order = []
        entered = asyncio.Event()
        release = asyncio.Event()
        clock = [0.0]

        async def sleep(delay):
            self.assertEqual(delay, 720)
            entered.set()
            await release.wait()
            clock[0] += delay

        async def first():
            order.append('first')
            if len(order) == 1:
                raise FicbookRateLimitError('Limited', retry_after=720)
            return 'one'

        async def second():
            order.append('second')
            return 'two'

        # Patch the module reference, keeping asyncio's own scheduling untouched.
        fake_asyncio = SimpleNamespace(sleep=sleep, wait_for=asyncio.wait_for)
        with patch.object(app, 'monotonic', side_effect=lambda: clock[0]), patch.object(app, 'asyncio', fake_asyncio):
            task = asyncio.create_task(app._run_ao3_request(queues, first, progress, ('epub',)))
            other = None
            try:
                await asyncio.wait_for(entered.wait(), 2)
                other = asyncio.create_task(app._run_ao3_request(queues, second, progress, ('fb2',)))
                await asyncio.sleep(0)
                self.assertEqual(order, ['first'])
                release.set()
                self.assertEqual(await asyncio.wait_for(asyncio.gather(task, other), 2), ['one', 'two'])
                self.assertEqual(order, ['first', 'first', 'second'])
                self.assertEqual(queues.ao3_retry_at, 0)
            finally:
                for pending in (task, other):
                    if pending is not None and not pending.done():
                        pending.cancel()
                await asyncio.gather(*(t for t in (task, other) if t is not None), return_exceptions=True)

    async def test_default_pause_and_cancellation_keep_deadline_and_release_lock(self):
        queues = DownloadQueuePool()
        entered = asyncio.Event()
        async def sleep(delay):
            self.assertGreater(delay, 299)
            entered.set()
            await asyncio.Event().wait()
        with patch.object(app, 'asyncio', SimpleNamespace(sleep=sleep, wait_for=asyncio.wait_for)):
            task = asyncio.create_task(app._run_ao3_request(
                queues, AsyncMock(side_effect=FicbookRateLimitError('Limited')),
                SimpleNamespace(start_phase=AsyncMock()), ('epub',),
            ))
            await asyncio.wait_for(entered.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertFalse(queues.ao3_request_lock.locked())
        self.assertGreater(queues.ao3_retry_at, 0)

    async def test_download_waits_and_delivers_selected_formats_without_alert(self):
        from tests.test_download_status_flow import IncomingMessage, NoopAction
        queues = DownloadQueuePool()
        queues.ao3_download_interval = 0.001
        client = SimpleNamespace(download=Mock(side_effect=[
            FicbookRateLimitError('Limited', retry_after=1), Story('Book', 'Writer', URL),
        ]))
        message = IncomingMessage()
        with patch.object(app, '_start_download', AsyncMock()), \
                patch.object(app, '_finish_download', AsyncMock()), \
                patch.object(app, '_notify_admin', AsyncMock()) as notify, \
                patch.object(app, '_build_selected_files', AsyncMock(return_value=[('epub', b'file')])), \
                patch.object(app.ChatActionSender, 'upload_document', return_value=NoopAction()):
            await app._process_download(message, client, None, None, object(), queues,
                                        URL, ('epub',), frozenset(), chapter_numbers={2})
        self.assertEqual(client.download.call_count, 2)
        self.assertEqual(client.download.call_args.kwargs['chapter_numbers'], {2})
        self.assertEqual(len(message.documents), 1)
        notify.assert_not_awaited()
