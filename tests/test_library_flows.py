from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

from src.bot.ficbook_search import Form, _load_preset, _preset_filters
from src.bot.following import chapter_keys, check_follows, follow_url, next_follow_check, plan_updates
from src.core.models import ChapterPreview, StoryPreview
from src.sources.ficbook_search import Option, Pairing
from src.storage.download_jobs import CollectionRetryExpired, DownloadJobs


URL = 'https://ficbook.net/readfic/123'
OPTIONS = dict(mode='batch', formats=['fb2'], cover_enabled=True, opening_page='default')


def story(ids, *, status=''):
    return StoryPreview('Название', 'Автор', URL, [
        ChapterPreview(index, f'Глава {index}', f'{URL}/{identifier}')
        for index, identifier in enumerate(ids, 1)
    ], status=status)


class LibraryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'queue.sqlite'
        self.jobs = DownloadJobs(self.path, 1, 20)
        self.addCleanup(lambda: self.jobs.db.close())

    def reopen(self):
        self.jobs.db.close()
        self.jobs = DownloadJobs(self.path, 1, 20)

    def test_collection_retry_survives_restart_and_is_claimed_once_with_the_job(self):
        payload = {'urls': [URL], 'formats': ['fb2']}
        self.jobs.library.save_retry('token', 11, 11, payload, 30)
        self.reopen()
        self.assertIsNone(self.jobs.library.retry('token', 12, 11))
        self.assertEqual(self.jobs.library.retry('token', 11, 11), payload)
        request = {'message': {'from_user': {'id': 11}, 'chat': {'id': 11}}}
        job = self.jobs.add(request, retry_token='token')
        self.reopen()
        self.assertIn(job.id, self.jobs.entries)
        self.assertIsNone(self.jobs.library.retry('token', 11, 11))
        with self.assertRaises(CollectionRetryExpired):
            self.jobs.add(request, retry_token='token')

    def test_collection_retry_expiration(self):
        with patch('src.storage.library.time', return_value=1):
            self.jobs.library.save_retry('token', 11, 11, {}, 30)
        with patch('src.storage.library.time', return_value=30 * 86400 + 1):
            self.assertIsNone(self.jobs.library.retry('token', 11, 11))

    def test_presets_restore_pairings_and_are_scoped_to_the_user_and_platform(self):
        form = Form()
        form.filters.entries.update({
            'fandom_ids[]': (Option('5', 'Фэндом'),),
            'pairings': (Pairing((Option('3', 'Персонаж', fandom_id='5'),)),),
            'ratings[]': (Option('5', 'G'), Option('6', 'PG-13')),
        })
        self.jobs.library.save_preset(11, 'ficbook', 'Набор', _preset_filters(form))
        self.reopen()
        preset_id, name, filters = self.jobs.library.presets(11, 'ficbook')[0]
        self.assertEqual(name, 'Набор')
        self.assertEqual(_load_preset(form, filters).entries, form.filters.entries)
        self.assertFalse(self.jobs.library.presets(12, 'ficbook'))
        self.assertFalse(self.jobs.library.presets(11, 'wattpad'))
        self.jobs.library.delete_preset(12, 'ficbook', preset_id)
        self.assertEqual(len(self.jobs.library.presets(11, 'ficbook')), 1)

    async def test_one_probe_serves_two_subscribers_using_their_own_delivery_modes(self):
        known = tuple(chapter_keys(story([10])))
        first = self.jobs.library.add_follow(11, URL, 'Книга', OPTIONS, known, '')
        second = self.jobs.library.add_follow(12, URL, 'Книга', {**OPTIONS, 'mode': 'separate'}, known, '')
        enqueue = []

        def submit(row, indexes, keys, completed):
            enqueue.append((row['id'], indexes))
            return True

        with (patch('src.bot.following.has_subscription', AsyncMock(return_value=True)),
              patch('src.bot.following._probe', AsyncMock(return_value=story([10, 11, 12]))) as probe):
            await check_follows(self.jobs, None, None, None, submit)
        probe.assert_awaited_once()
        self.assertEqual(enqueue, [(first, {2, 3}), (second, {2}), (second, {3})])

    def test_delivered_chapters_are_persisted_with_the_queue_acknowledgement(self):
        known = tuple(chapter_keys(story([10])))
        follow_id = self.jobs.library.add_follow(11, URL, 'Книга', OPTIONS, known, '')
        preview = story([11, 10, 12])
        row = self.jobs.library.follow(follow_id, 11)
        indexes, keys, complete = plan_updates(row, preview)[0]
        self.assertEqual(indexes, {1, 3})
        payload = {'message': {'from_user': {'id': 11}},
                   'follow': {'id': follow_id, 'chapters': keys, 'completed': complete}}
        entry = self.jobs.add(payload)
        self.jobs.finish(entry, delivered=False)
        self.assertEqual(plan_updates(self.jobs.library.follow(follow_id, 11), preview)[0][0], {1, 3})
        self.jobs.finish(self.jobs.add(payload), delivered=True)
        self.reopen()
        self.assertFalse(self.jobs.entries)
        self.assertFalse(plan_updates(self.jobs.library.follow(follow_id, 11), preview))

    def test_complete_mode_requires_explicit_status_and_initial_delivery_can_wait(self):
        known = tuple(chapter_keys(story([10])))
        row = dict(options={'mode': 'complete'}, seen=known, completed=False)
        self.assertFalse(plan_updates(row, story([10, 11])))
        self.assertEqual(plan_updates(row, story([10, 11], status='Завершён'))[0][0], None)
        row['options']['initial_pending'] = True
        self.assertEqual(plan_updates(row, story([10]))[0], (None, known, False))

    def test_canonical_work_links_and_moscow_schedule(self):
        self.assertEqual(follow_url('https://archiveofourown.org/works/123/chapters/456'),
                         'https://archiveofourown.org/works/123')
        self.assertEqual(follow_url('https://www.wattpad.com/amp/123'), 'https://www.wattpad.com/123')
        self.assertEqual(follow_url('https://www.wattpad.com/story/345-book'), 'https://www.wattpad.com/story/345')
        self.assertEqual(next_follow_check(datetime(2026, 11, 23, 5, tzinfo=timezone.utc)).hour, 9)
        self.assertEqual(next_follow_check(datetime(2026, 11, 23, 6, tzinfo=timezone.utc)).hour, 21)
