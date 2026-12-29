import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from src.bot import app
from src.core.download_queue import DownloadQueuePool
from src.core.models import Story
from src.core.retry_rounds import RetryRounds
from src.sources.ao3_browser import BrowserTransientError
from src.sources.ficbook import FicbookError, RanobelibSiteUnavailableError
from src.sources.ranobelib import RanobelibAccessError
from src.storage.download_jobs import DownloadJobs
from tests.test_download_status_flow import IncomingMessage, NoopAction

AO3 = 'archiveofourown.org'
RANOBE = 'ranobelib.me'


async def until(condition):
    async with asyncio.timeout(3):
        while not condition():
            await asyncio.sleep(0.002)


class RetryTests(IsolatedAsyncioTestCase):
    async def test_seventy_jobs_and_one_notice_after_hour(self):
        cycle = RetryRounds(AO3)
        bot = AsyncMock()
        for key in range(70):
            cycle.register(key)
        cycle.complete(0, retry=True)
        task = asyncio.create_task(cycle.wait(0, (bot, 1)))
        await asyncio.sleep(0.01)
        self.assertFalse(cycle.deadline)
        for key in range(1, 70):
            cycle.complete(key)
        for number, delay in enumerate((60, 120, 300, 600, 1800, 3600, 3600, 3600), 1):
            await until(lambda: cycle.deadline)
            self.assertEqual(cycle.number, number)
            self.assertEqual(cycle.delay, delay)
            self.assertEqual(bot.send_message.await_count, int(number > 6))
            cycle.deadline = 1
            cycle.changed.set()
            await asyncio.wait_for(task, 1)
            cycle.complete(0, retry=True)
            task = asyncio.create_task(cycle.wait(0, (bot, 1)))
        cycle.reset()
        await task
        cycle.complete(0)
        self.assertEqual(cycle.number, 1)

    async def test_reset_all_admin_only_and_obey_server(self):
        queues = DownloadQueuePool()
        queues.record_ao3_rate_limit(7200)
        queues.record_ranobelib_failure(RanobelibSiteUnavailableError('down'), now=app.monotonic())
        tasks = []
        for cycle in queues.rounds.values():
            cycle.register(1)
            cycle.complete(1, retry=True)
            tasks.append(asyncio.create_task(cycle.wait(1, None)))
        await until(lambda: all(c.deadline for c in queues.rounds.values()))
        message = IncomingMessage()
        await app.on_reset_wait(message, 2, queues)
        self.assertTrue(all(c.deadline for c in queues.rounds.values()))
        await app.on_reset_wait(message, 1, queues)
        await asyncio.wait_for(asyncio.gather(*tasks), 1)
        self.assertGreater(queues.ao3_retry_at, app.monotonic() + 7100)
        self.assertEqual(queues.ranobelib_retry_at, 0)
        self.assertIn('Retry-After', message.statuses[-1].text)

    def test_keyboard_only_for_admin(self):
        from src.bot.ui import main_keyboard
        for admin in (True, False):
            buttons = main_keyboard(is_admin=admin, has_search=True).keyboard
            self.assertEqual(any(b.text == '🔄 Сбросить ожидание' for row in buttons for b in row), admin)

    async def test_reset_interrupts_running_pause(self):
        queues = DownloadQueuePool()
        operation = AsyncMock(side_effect=[app.FicbookRateLimitError('busy'), 'done'])
        task = asyncio.create_task(app._run_ao3_request(queues, operation, AsyncMock(), ()))
        await until(lambda: queues.ao3_retry_at)
        queues.reset_waits()
        self.assertEqual(await asyncio.wait_for(task, 2), 'done')
        self.assertEqual(operation.await_count, 2)

    async def test_all_deferred_wake_once_after_full_pass(self):
        cycle = RetryRounds(AO3)
        for key in range(70):
            cycle.register(key)
        tasks = []
        for key in range(70):
            cycle.complete(key, retry=True)
            tasks.append(asyncio.create_task(cycle.wait(key, None)))
            if key == 68:
                await asyncio.sleep(0.02)
                self.assertFalse(cycle.deadline)
        await until(lambda: cycle.deadline)
        cycle.reset()
        await asyncio.wait_for(asyncio.gather(*tasks), 2)
        self.assertEqual(cycle.pending, set(range(70)))
        self.assertEqual(cycle.number, 2)
        self.assertFalse(cycle.failed)

    async def test_round_restored(self):
        with TemporaryDirectory() as folder:
            store = DownloadJobs(Path(folder) / 'queue.db', 1, 10)
            try:
                entry = store.add(dict(url='https://archiveofourown.org/works/1'))
                queues = DownloadQueuePool()
                queues.restore_site_pauses(store)
                cycle = queues.rounds[AO3]
                cycle.register(entry.id)
                cycle.complete(entry.id, retry=True)
                task = asyncio.create_task(cycle.wait(entry.id, None))
                await until(lambda: cycle.deadline)
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                other = DownloadQueuePool()
                other.restore_site_pauses(store)
                restored = other.rounds[AO3]
                self.assertEqual(restored.failed, {entry.id})
                self.assertAlmostEqual(restored.remaining, 60, delta=2)
                other.reset_waits()
                self.assertFalse(restored.failed)
            finally:
                store.db.close()

    async def test_new_job_next(self):
        queue = DownloadQueuePool().assign('https://archiveofourown.org/works/1').queue
        order = []
        gate = asyncio.Event()

        async def fetch(key):
            order.append(key)
            await gate.wait()

        first = asyncio.create_task(queue.run(lambda: fetch(1)))
        await until(lambda: order)
        old = asyncio.create_task(queue.run(lambda: fetch(2)))
        new = asyncio.create_task(queue.run(lambda: fetch(3), fresh=True))
        await until(lambda: len(queue._scheduler.waiting) == 2)
        gate.set()
        await asyncio.gather(first, old, new)
        self.assertEqual(order, [1, 3, 2])

    async def test_ranobe_individual_failure_searches_both(self):
        error = FicbookError('chapter')
        error.__cause__ = RanobelibAccessError('empty')
        message = IncomingMessage()
        url = 'https://ranobelib.me/ru/book/223838--dungeon-artist'
        results = SimpleNamespace(works=(), complete=True)
        with patch('src.bot.discovery.run_worker', new=AsyncMock(return_value=results)) as search:
            with self.assertRaises(app._RetryWork):
                await app._run_site_request(DownloadQueuePool(), AsyncMock(side_effect=error), AsyncMock(),
                                            (), ao3=False, cyclic=True, alternative=(message, url))
        self.assertEqual({call.args[0].__module__ for call in search.await_args_list},
                         {'src.sources.ranobehub', 'src.sources.ranobeme'})

    async def test_download_new_while_old_waits_then_reset_no_duplicate(self):
        queues = DownloadQueuePool()
        queues.ao3_download_interval = 0
        failure = FicbookError('temporary')
        failure.__cause__ = BrowserTransientError('timeout')
        a, b = ['https://archiveofourown.org/works/' + n for n in ('11', '12')]
        client = SimpleNamespace(download=Mock(side_effect=[failure, Story('B', 'Writer', b), Story('A', 'Writer', a)]))
        first, second = IncomingMessage(), IncomingMessage()

        async def download(message, url):
            await app._process_download(message, client, None, None, object(), queues, url, ('epub',), frozenset())

        with (patch.object(app, '_start_download', AsyncMock()), patch.object(app, '_finish_download', AsyncMock()),
              patch.object(app, '_notify_admin', AsyncMock()) as notify,
              patch.object(app, '_build_selected_files', AsyncMock(return_value=[('epub', b'file')])),
              patch.object(app.ChatActionSender, 'upload_document', return_value=NoopAction())):
            task = asyncio.create_task(download(first, a))
            await until(lambda: queues.rounds[AO3].deadline)
            await asyncio.wait_for(download(second, b), 3)
            self.assertFalse(task.done())
            queues.reset_waits()
            await asyncio.wait_for(task, 3)
            self.assertEqual([call.args[0] for call in client.download.call_args_list], [a, b, a])
            self.assertEqual((len(first.documents), len(second.documents)), (1, 1))
            notify.assert_not_awaited()
