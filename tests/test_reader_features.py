from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aiogram.types import Message

from src.bot import app
from src.bot.author_watch import check_authors, subscribe_author
from src.bot.reader_profiles import _apply_offer, _offers, offer_profile
from src.bot.types import PendingChapterSelection
from src.core.download_queue import DownloadQueuePool
from src.core.models import ChapterPreview, StoryPreview
from src.sources.discovery import WorkList, WorkResult
from src.storage.analytics import UserDownloadSettings
from src.storage.download_jobs import DownloadJobs


URL = 'https://ficbook.net/readfic/101'
AUTHOR = 'https://ficbook.net/authors/12'
OPTIONS = {'formats': ['epub'], 'cover_enabled': False, 'opening_page': 'contents'}


class ReaderFeaturesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'download-queue.sqlite3'
        self.saved = DownloadJobs(self.path, 33, 50)
        self.addCleanup(self.saved.db.close)

    def message(self, sender=42):
        return Message.model_validate({'message_id': 10, 'date': 1, 'text': 'Test',
                                       'chat': {'id': 42, 'type': 'private'},
                                       'from': {'id': sender, 'is_bot': False, 'first_name': 'Reader'}})

    async def test_range_buttons_use_one_download_and_invalidate_old_selection(self):
        message = self.message(11)
        chapters = [ChapterPreview(i, f'Глава {i}') for i in range(1, 18)]
        pending = PendingChapterSelection(URL, ('epub',), True, StoryPreview('Работа', 'Автор', URL, chapters),
                                          chat_id=42, prompt_message_id=10)
        app._chapter_waiting[42] = pending
        self.addCleanup(app._chapter_waiting.pop, 42, None)
        user = SimpleNamespace(id=42)
        callback = SimpleNamespace(message=message, from_user=user, bot=None, answer=AsyncMock())
        with (patch.object(Message, 'edit_text', new_callable=AsyncMock),
              patch.object(Message, 'edit_reply_markup', new_callable=AsyncMock),
              patch.object(app, '_submit_chapter_selection', new_callable=AsyncMock) as submit):
            for action in ('begin:0', 'start:6', 'page:1', 'end:10', 'end:10'):
                callback.data = f'chapters:{pending.token}:{action}'
                await app.on_chapter_button(callback, None, None, None, None, None, frozenset())
        submit.assert_awaited_once()
        self.assertEqual(submit.await_args.args[2], {7, 8, 9, 10, 11})
        self.assertNotIn(42, app._chapter_waiting)

    async def test_personal_queue_separates_users_and_cancels_saved_work(self):
        queues = DownloadQueuePool()
        queues.saved_jobs = self.saved
        for user_id, work in ((42, '101'), (43, '102')):
            self.saved.add({'token': work, 'kind': 'work', 'url': f'https://ficbook.net/readfic/{work}',
                            'message': {'chat': {'id': user_id}, 'from_user': {'id': user_id}}})
        self.saved.pause()
        self.saved.add({'token': 'paused', 'kind': 'work', 'url': 'https://ficbook.net/readfic/103',
                        'message': {'chat': {'id': 42}, 'from_user': {'id': 42}}})
        text, markup = app._my_queue_page(queues, 42, 42, 0)
        self.assertIn('/readfic/101', text)
        self.assertNotIn('/readfic/102', text)
        self.assertIn('Пауза бота', text)
        self.assertIsNone(app._cancel_owned_job(queues, '102', 42, 42))
        self.assertEqual(app._cancel_owned_job(queues, '101', 42, 42), 'Загрузка отменена.')
        self.assertNotIn('/readfic/101', app._my_queue_page(queues, 42, 42, 0)[0])

    async def test_reader_profile_applies_per_link_and_survives_restart(self):
        library = self.saved.library
        self.assertTrue(library.save_reader_profile(42, 'Kindle', OPTIONS))
        self.assertFalse(library.save_reader_profile(42, 'kindle', OPTIONS))
        key = library.reader_profiles(42)[0][0]
        self.assertTrue(library.save_reader_profile(42, 'E-book', {}, key))
        self.assertFalse(library.save_reader_profile(43, 'Other', {}, key))
        reopened = DownloadJobs(self.path, 33, 50)
        self.addCleanup(reopened.db.close)
        self.assertEqual(reopened.library.reader_profiles(42), [(key, 'E-book', OPTIONS)])
        message = self.message()
        defaults = UserDownloadSettings(formats=('txt',), chapter_selection_enabled=True)
        launch = AsyncMock()
        analytics = SimpleNamespace(subscriptions=SimpleNamespace(active=Mock(return_value=True)))
        with patch.object(Message, 'answer', new_callable=AsyncMock, return_value=message) as answer:
            self.assertTrue(await offer_profile(message, URL, defaults, analytics, SimpleNamespace(saved_jobs=reopened),
                                                None, launch))
            data = answer.await_args.kwargs['reply_markup'].inline_keyboard[0][0].callback_data
        _, _, token, profile = data.split(':')
        self.addCleanup(_offers.pop, token, None)
        callback = SimpleNamespace(message=message, answer=AsyncMock())
        await _apply_offer(callback, reopened.library, 43, token, profile, True)
        await _apply_offer(callback, reopened.library, 42, token, profile, False)
        launch.assert_not_awaited()
        await _apply_offer(callback, reopened.library, 42, token, profile, True)
        await _apply_offer(callback, reopened.library, 42, token, profile, True)
        launch.assert_awaited_once()
        chosen = launch.await_args.args[1]
        self.assertEqual((chosen.formats, chosen.cover_enabled, chosen.opening_page), (('epub',), False, 'contents'))
        self.assertTrue(chosen.chapter_selection_enabled)
        self.assertEqual(defaults.formats, ('txt',))

    async def test_author_watch_baselines_existing_books_and_notifies_once(self):
        old = WorkResult('Старая работа', URL)
        new = WorkResult('Новая работа', 'https://ficbook.net/readfic/102')
        initial = WorkList('Автор', AUTHOR, (old,), True)
        self.assertIn('Теперь', subscribe_author(self.saved.library, 42, initial))
        self.assertIn('уже', subscribe_author(self.saved.library, 42, initial))
        self.assertFalse(self.saved.library.author_notices(42))
        reopened = DownloadJobs(self.path, 33, 50)
        self.addCleanup(reopened.db.close)
        queue = SimpleNamespace(run_preview=AsyncMock(return_value=WorkList('Автор', AUTHOR, (new, old), True)))
        analytics = SimpleNamespace(subscriptions=SimpleNamespace(active=Mock(return_value=True)))
        bot = SimpleNamespace(id=33, send_message=AsyncMock())
        await check_authors(bot, reopened, queue, analytics)
        await check_authors(bot, reopened, queue, analytics)
        bot.send_message.assert_awaited_once()
        self.assertIn('Новая работа', bot.send_message.await_args.args[1])
        button = bot.send_message.await_args.kwargs['reply_markup'].inline_keyboard[0][0]
        notice_id = int(button.callback_data.partition(':')[2])
        self.assertEqual(reopened.library.author_work(42, notice_id), (new.url, new.title))
        self.assertIsNone(reopened.library.author_work(43, notice_id))
