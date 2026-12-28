from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from aiogram import Router

from src.bot import discovery, following
from src.bot.ficbook_search import _run_catalog_preview
from src.core.download_queue import AO3ReadPausedError, DownloadQueuePool
from src.sources.ao3_status import AO3RateLimitError
from src.sources.ficbook import RanobelibSiteUnavailableError


AO3 = 'https://archiveofourown.org/works/123'


class FollowCooldownTests(IsolatedAsyncioTestCase):
    async def test_ranobelib_outage_skips_background_fetch_and_subscription_updates(self):
        queues = DownloadQueuePool()
        queues.run_ranobelib_read = AsyncMock(side_effect=RanobelibSiteUnavailableError('offline'))
        library = Mock()
        library.follows.return_value = [dict(id=1, user_id=1, url='https://ranobelib.me/ru/42--test-novel')]
        saved = SimpleNamespace(paused=False, entries={}, library=library)
        enqueue = Mock()
        with (patch.object(following, 'has_subscription', return_value=True),
              patch.object(following, 'run_worker') as worker):
            await following.check_follows(saved, queues, Mock(), None, enqueue)
        queues.run_ranobelib_read.assert_awaited_once()
        worker.assert_not_awaited()
        library.edit_follow.assert_not_called()
        enqueue.assert_not_called()

    async def test_plain_search_limit_blocks_follow_setup(self):
        queues = DownloadQueuePool()
        router = Router()
        discovery.register_discovery_handlers(router, None, None)
        search = next(h.callback for h in router.message.handlers if h.callback.__name__ == 'search')
        message = SimpleNamespace(from_user=SimpleNamespace(id=1), text='story')
        with (patch.object(discovery, 'clear_search', return_value=discovery.SearchInput(source='ao3')),
              patch.object(discovery, 'has_subscription', return_value=True),
              patch.object(discovery, 'lookup_status'),
              patch.object(discovery, 'lookup_result') as result,
              patch.object(discovery, 'run_worker', side_effect=AO3RateLimitError({'Retry-After': '600'})),
              patch.object(following, 'run_worker') as probe):
            await search(message, None, queues)
            result.assert_awaited_once()
            with self.assertRaises(AO3ReadPausedError):
                await following._probe(queues, Mock(), AO3, user_id=2)
            probe.assert_not_awaited()

    async def test_background_limit_blocks_search_and_tags_but_allows_ficbook(self):
        queues = DownloadQueuePool()
        other = 'https://ficbook.net/readfic/123'
        library = Mock()
        library.follows.return_value = [
            dict(id=i, user_id=1, url=url) for i, url in enumerate((AO3, AO3 + '4', other), 1)
        ]
        library.follow.return_value = None
        saved = SimpleNamespace(paused=False, entries={}, library=library)
        client = Mock()
        with (patch.object(following, 'has_subscription', return_value=True),
              patch.object(following, 'run_worker', side_effect=[
                  AO3RateLimitError({'Retry-After': '600'}), Mock()]) as worker):
            await following.check_follows(saved, queues, client, None, Mock())
        self.assertEqual([call.args[1] for call in worker.await_args_list], [AO3, other])
        library.follow.assert_called_once_with(3, 1)
        job = AsyncMock()
        for source in ('ao3', 'ao3_tags'):
            with self.assertRaises(AO3ReadPausedError):
                await _run_catalog_preview(queues, source, job, 2)
        job.assert_not_awaited()
