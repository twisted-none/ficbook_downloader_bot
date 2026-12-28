import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch
from urllib.error import HTTPError

from src.core.download_queue import DownloadQueuePool
from src.sources.ficbook import FicbookClient, RanobelibSiteUnavailableError
from src.storage.download_jobs import DownloadJobs


class SitePauseTests(unittest.IsolatedAsyncioTestCase):
    async def test_catalog_pauses_for_ip_restriction_only(self):
        from src.bot.ficbook_search import _run_catalog_preview, FicbookSearchError
        from src.sources.catalog_filters import _public_response

        queues = DownloadQueuePool()
        url = 'https://api.cdnlibs.org/api/manga'

        async def lookup():
            return _public_response(url, 'api.cdnlibs.org')

        with patch('src.sources.catalog_filters.build_safe_opener') as opener:
            fetch = opener.return_value.open
            for body, expected in [(b'Forbidden', False),
                                   (b'DDoS-Guard Restricted access from your current IP', True)]:
                fetch.side_effect = HTTPError(url, 403, 'Forbidden', {}, BytesIO(body))
                with self.assertRaises(FicbookSearchError):
                    await _run_catalog_preview(queues, 'ranobelib', lookup, 42)
                self.assertEqual(bool(queues.ranobelib_retry_at), expected)
            with self.assertRaises(FicbookSearchError):
                await _run_catalog_preview(queues, 'ranobelib', lookup, 42)
            self.assertEqual(fetch.call_count, 2)

    def test_restart_preserves_remaining_time_and_backoff_per_bot(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'queue.db'
            saved = DownloadJobs(path, 1, 10)
            try:
                queues = DownloadQueuePool()
                with patch('src.core.download_queue.time', return_value=1000):
                    queues.restore_site_pauses(saved)
                    queues.record_ao3_rate_limit(None, now=10)
                    queues.record_ranobelib_failure(RanobelibSiteUnavailableError('blocked'), now=10)
            finally:
                saved.db.close()
            other = DownloadJobs(path, 2, 10)
            try:
                self.assertFalse(list(other.site_pauses()))
            finally:
                other.db.close()
            saved = DownloadJobs(path, 1, 10)
            try:
                queues = DownloadQueuePool()
                with patch('src.core.download_queue.time', return_value=1100), \
                        patch('src.core.download_queue.monotonic', return_value=5):
                    queues.restore_site_pauses(saved)
                    self.assertEqual(queues.ao3_retry_at, 205)
                    self.assertEqual(queues.ranobelib_retry_at, 805)
                    self.assertEqual(queues.record_ao3_rate_limit(None, now=205), 600)
                    queues.clear_ao3_rate_limit()
                    self.assertEqual([row[0] for row in saved.site_pauses()], ['ranobelib.me'])
                    queues.clear_ranobelib_pause()
                    self.assertFalse(list(saved.site_pauses()))
            finally:
                saved.db.close()

    async def test_ranobe_429_stops_retries_and_pauses_other_reads(self):
        url = 'https://ranobelib.me/ru/book/42--test-novel'
        client = FicbookClient()
        for call in (client.download, client.preview):
            queues = DownloadQueuePool()
            error = HTTPError(url, 429, 'Limited', {'Retry-After': '1800'}, BytesIO())
            with patch.object(client.ranobelib._api_opener, 'open', side_effect=error) as fetch, \
                    patch('src.core.download_queue.monotonic', return_value=100):
                async def read():
                    return call(url)
                with self.assertRaises(RanobelibSiteUnavailableError):
                    await queues.run_ranobelib_read(read)
                fetch.assert_called_once()
                self.assertEqual(queues.ranobelib_retry_at, 1900)
                second = AsyncMock()
                with self.assertRaises(RanobelibSiteUnavailableError):
                    await queues.run_ranobelib_read(second)
                second.assert_not_awaited()
