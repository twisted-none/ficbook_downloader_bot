from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from src.storage.download_jobs import DownloadJobs


FILES = [('txt', b'\x00\xff'), ('epub', b'PK...')]


class DownloadFileTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'queue.sqlite3'
        self.jobs = self.open_queue()
        self.entry = self.jobs.add({'formats': ['txt', 'epub']})

    def open_queue(self, bot_id=1):
        jobs = DownloadJobs(self.path, bot_id, 10)
        self.addCleanup(jobs.db.close)
        return jobs

    def test_restart_only_loads_unacknowledged_formats(self):
        self.assertIsNone(self.jobs.load_files(self.entry))
        self.jobs.save_files(self.entry, 'Title', FILES)
        self.assertEqual(self.jobs.load_files(self.entry), ('Title', FILES))
        self.jobs.save(self.entry, sent_formats=['txt'])
        self.jobs.db.close()
        jobs = self.open_queue()
        entry = jobs.entries[self.entry.id]
        self.assertEqual(jobs.load_files(entry), ('Title', FILES[1:]))
        jobs.save(entry, sent_formats=['txt', 'epub'])
        reopened = self.open_queue()
        entry = reopened.entries[entry.id]
        self.assertTrue(reopened.has_files(entry))
        self.assertEqual(reopened.load_files(entry), ('Title', []))

    def test_finish_and_cancel_remove_blobs_and_ignore_late_writes(self):
        for delivered in (True, False):
            entry = self.jobs.add({})
            self.jobs.save_files(entry, 'Title', FILES)
            self.jobs.finish(entry, delivered=delivered)
            self.jobs.save_files(entry, 'Late', FILES)
            self.assertIsNone(self.jobs.load_files(entry))
            self.assertIsNone(self.jobs.db.execute('SELECT 1 FROM download_files').fetchone())

    def test_collection_advance_resets_delivery_and_legacy_receipts(self):
        self.jobs.save(self.entry, sent_formats=['txt'])
        self.jobs.save_files(self.entry, 'First', FILES)
        self.assertEqual(self.jobs.load_files(self.entry), ('First', FILES[1:]))
        self.jobs.save(self.entry, processed=1)
        self.assertIsNone(self.jobs.load_files(self.entry))
        self.assertIsNone(self.jobs.db.execute('SELECT 1 FROM download_files').fetchone())
        self.jobs.save_files(self.entry, 'Second', FILES)
        self.assertEqual(self.jobs.load_files(self.entry), ('Second', FILES))

    def test_failed_replacement_rolls_back_title_and_bytes(self):
        self.jobs.save_files(self.entry, 'Original', FILES)
        with self.assertRaises(sqlite3.IntegrityError):
            self.jobs.save_files(self.entry, 'New', FILES * 2)
        jobs = self.open_queue()
        self.assertEqual(jobs.load_files(jobs.entries[self.entry.id]), ('Original', FILES))

    def test_other_bot_cannot_read_or_replace_files(self):
        self.jobs.save_files(self.entry, 'Original', FILES)
        other = self.open_queue(2)
        self.assertIsNone(other.load_files(self.entry))
        other.save_files(self.entry, 'New', [])
        other.finish(self.entry)
        self.assertEqual(self.jobs.load_files(self.entry), ('Original', FILES))
