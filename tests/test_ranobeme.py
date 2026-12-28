import asyncio
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from src.bot import app, discovery
from src.bot.jobs import current_job
from src.sources.discovery import WorkResult, WorkList
from src.sources.ficbook import FicbookClient, FicbookError
from src.sources.registry import is_supported_story_url, normalize_url

ROOT = 'https://ranobe.me/ranobe606'
SOURCE = 'https://ranobelib.me/ru/book/1--circle-of-inevitability'
PAGE = """<div id="fic_id">606</div><h1>Title</h1>
<div class="tr"><div class="title">Глав в переводе:</div><div class="content">2 (12 034 символов)</div></div>
<div class="tr"><div class="title">Статус:</div><div class="content">Завершено</div></div>
<ul class="FicContents"><li><a href="/ranobe606/1">Second</a></li>
<li><a href="/ranobe606/0">First</a></li></ul>""".encode()
BODY = b'<div class="ReadContent"><div class="chapter" id="c0"><p class="fict">Start</p></div></div>'


class RanobeMeTests(IsolatedAsyncioTestCase):
    def test_chapter_zero_and_selection(self):
        self.assertEqual(normalize_url(ROOT + '/0?x=1'), ROOT)
        self.assertFalse(is_supported_story_url(ROOT.replace('.me', '.me.evil')))
        self.assertFalse(is_supported_story_url(ROOT + '/1/2'))
        client = FicbookClient()
        with patch('src.sources.ranobeme._get', side_effect=[PAGE, PAGE, BODY]) as read:
            preview = client.preview(ROOT)
            self.assertEqual(preview.status, 'завершён')
            self.assertEqual([c.source_id for c in preview.chapters], ['0', '1'])
            book = client.download(ROOT, chapter_numbers={1})
            self.assertEqual(read.call_args.args[0], ROOT + '/0')
            self.assertEqual(book.chapters[0].html, '<p>Start</p>')

    def test_incomplete_book(self):
        with patch('src.sources.ranobeme._get', return_value=PAGE.replace(b'606/1', b'606/0')):
            with self.assertRaises(FicbookError):
                FicbookClient().preview(ROOT)

    async def test_both_searches_start_and_one_can_fail(self):
        message = SimpleNamespace(chat=SimpleNamespace(id=1), from_user=SimpleNamespace(id=1))
        started = asyncio.Event()
        async def lookup(fn, query):
            if fn.__module__.endswith('ranobehub'):
                await asyncio.wait_for(started.wait(), 1)
                raise TimeoutError
            started.set()
            return WorkList('Title', ROOT, (WorkResult('Book', ROOT),), True)
        context = current_job.set(SimpleNamespace(token='original'))
        try:
            with patch.object(discovery, 'run_worker', side_effect=lookup), patch.object(discovery, '_show') as show:
                await discovery.offer_hub(message, SOURCE)
                work = show.await_args.args[2].works[0]
                self.assertEqual((work.url, work.original), (ROOT, 'original'))
        finally:
            current_job.reset(context)

    async def test_cancel_only_after_success(self):
        msg = SimpleNamespace(chat=SimpleNamespace(id=1), from_user=SimpleNamespace(id=1), answer=AsyncMock())
        ready = asyncio.Event()
        async def pending():
            ready.set()
            await asyncio.Event().wait()
        async def run(url, fn, token=''):
            return await app._run_tracked(msg, url, ('epub',), True, None, 'work', None, fn, original=token)
        task = asyncio.create_task(run(SOURCE, pending))
        await asyncio.wait_for(ready.wait(), 2)
        job = app._jobs.for_chat(1, 1)[0]
        try:
            await run(ROOT, AsyncMock(return_value=False), job.token)
            self.assertFalse(job.cancel_requested)
            await run(ROOT, AsyncMock(return_value=True), job.token)
            self.assertTrue(job.cancel_requested)
            await asyncio.wait_for(task, 2)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
