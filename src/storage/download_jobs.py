"""Durable job descriptions and delivery checkpoints, owned by the bot event loop."""

import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
from pathlib import Path
import sqlite3

from src.storage.library import Library
from src.sources.registry import is_supported_source, site_key


restoring_job: ContextVar[int | None] = ContextVar('restoring_job', default=None)


class CollectionRetryExpired(LookupError):
    pass


@dataclass(slots=True)
class SavedDownload:
    id: int
    payload: dict
    checkpoint: dict = field(default_factory=dict)


class DownloadJobs:
    def __init__(self, path: Path, bot_id: int, capacity: int, collection_capacity: int = 10):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(mode=0o600, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.execute('PRAGMA foreign_keys = ON')
        self.library = Library(self.db, bot_id)
        self.bot_id = bot_id
        self.capacity = capacity
        self.collection_capacity = collection_capacity
        self._collection_users: set[int] = set()
        self.sleeping_retries: set[int] = set()
        self.resume_pending = None
        self._collection_changed = asyncio.Condition()
        with self.db:
            self.db.execute('''CREATE TABLE IF NOT EXISTS downloads (
                id INTEGER PRIMARY KEY AUTOINCREMENT, bot_id INTEGER NOT NULL,
                payload TEXT NOT NULL, checkpoint TEXT NOT NULL DEFAULT '{}')''')
            self.db.execute('CREATE TABLE IF NOT EXISTS paused (bot_id INTEGER PRIMARY KEY)')
            self.db.execute('''CREATE TABLE IF NOT EXISTS retry_rounds (
                bot_id INTEGER NOT NULL, site TEXT NOT NULL, state TEXT NOT NULL,
                PRIMARY KEY (bot_id, site))''')
            self.db.execute('''CREATE TABLE IF NOT EXISTS site_pauses (
                bot_id INTEGER NOT NULL, site TEXT NOT NULL, retry_at REAL NOT NULL,
                next_delay INTEGER NOT NULL, reason TEXT NOT NULL,
                PRIMARY KEY (bot_id, site))''')
            self.db.execute('''CREATE TABLE IF NOT EXISTS download_files (
                download_id INTEGER NOT NULL REFERENCES downloads(id) ON DELETE CASCADE,
                position INTEGER NOT NULL, format TEXT NOT NULL, data BLOB NOT NULL,
                PRIMARY KEY (download_id, format))''')
        self.entries = {row[0]: SavedDownload(row[0], json.loads(row[1]), json.loads(row[2]))
                        for row in self.db.execute('SELECT id, payload, checkpoint FROM downloads '
                                                   'WHERE bot_id = ? ORDER BY id', (bot_id,))}
        # Retain retired sources on disk without scheduling them or reserving queue slots.
        self.entries = {key: item for key, item in self.entries.items()
                        if not item.payload.get('url') or is_supported_source(item.payload['url'])}
        self._regular_count = sum(not entry.payload.get('alert') for entry in self.entries.values())
        self.paused = self.db.execute('SELECT 1 FROM paused WHERE bot_id = ?', (bot_id,)).fetchone() is not None
        self.cutoff = 0
        self.generation = 0
        self.deferred: set[int] = set()

    def load_round(self, site):
        row = self.db.execute('SELECT state FROM retry_rounds WHERE bot_id=? AND site=?',
                              (self.bot_id, site)).fetchone()
        return json.loads(row[0]) if row else None

    def save_round(self, site, state):
        with self.db:
            if state is None:
                self.db.execute('DELETE FROM retry_rounds WHERE bot_id=? AND site=?', (self.bot_id, site))
            else:
                self.db.execute('INSERT OR REPLACE INTO retry_rounds VALUES (?, ?, ?)',
                                (self.bot_id, site, json.dumps(state)))

    def site_pauses(self):
        return self.db.execute('SELECT site, retry_at, next_delay, reason FROM site_pauses WHERE bot_id = ?',
                               (self.bot_id,)).fetchall()

    def save_site_pause(self, site: str, retry_at: float, next_delay: int, reason: str) -> None:
        with self.db:
            if retry_at:
                self.db.execute('INSERT OR REPLACE INTO site_pauses VALUES (?, ?, ?, ?, ?)',
                                (self.bot_id, site, retry_at, next_delay, reason))
            else:
                self.db.execute('DELETE FROM site_pauses WHERE bot_id = ? AND site = ?', (self.bot_id, site))

    def add(self, payload: dict, *, retry_token: str | None = None) -> SavedDownload:
        regular = not payload.get('alert')
        if regular and self._regular_count >= self.capacity:
            raise OverflowError('Persistent download queue is full')
        with self.db:
            if retry_token:
                identity = payload['message']
                if not self.library.consume_retry(retry_token, identity['from_user']['id'], identity['chat']['id']):
                    raise CollectionRetryExpired
            cursor = self.db.execute('INSERT INTO downloads (bot_id, payload) VALUES (?, ?)',
                                     (self.bot_id, json.dumps(payload)))
        entry = SavedDownload(cursor.lastrowid, payload)
        self.entries[entry.id] = entry
        self._regular_count += regular
        return entry

    def has_files(self, entry: SavedDownload) -> bool:
        """A staged delivery can have zero pending files after the last receipt."""
        return self.entries.get(entry.id) is entry and 'delivery_title' in entry.checkpoint

    def save_files(self, entry: SavedDownload, title: str, files: list[tuple[str, bytes]]) -> None:
        """Stage generated files atomically, preserving receipts from earlier attempts."""
        checkpoint = {**entry.checkpoint, 'delivery_title': title}
        sent = set(checkpoint.get('sent_formats', ()))
        with self.db:
            if not self._write_checkpoint(entry, checkpoint):
                return
            self.db.execute('DELETE FROM download_files WHERE download_id = ?', (entry.id,))
            self.db.executemany('INSERT INTO download_files (download_id, position, format, data) '
                                'VALUES (?, ?, ?, ?)',
                                ((entry.id, index, fmt, data) for index, (fmt, data) in enumerate(files)
                                 if fmt not in sent))
        entry.checkpoint = checkpoint

    def load_files(self, entry: SavedDownload) -> tuple[str, list[tuple[str, bytes]]] | None:
        if not self.has_files(entry):
            return None
        rows = self.db.execute('SELECT format, data FROM download_files WHERE download_id = ? '
                               'ORDER BY position', (entry.id,))
        return entry.checkpoint['delivery_title'], rows.fetchall()

    def _write_checkpoint(self, entry: SavedDownload, checkpoint: dict) -> bool:
        if self.entries.get(entry.id) is not entry:
            return False
        cursor = self.db.execute('UPDATE downloads SET checkpoint = ? WHERE id = ? AND bot_id = ?',
                                 (json.dumps(checkpoint), entry.id, self.bot_id))
        return cursor.rowcount == 1

    def save(self, entry: SavedDownload, **changes) -> None:
        checkpoint = {**entry.checkpoint, **changes}
        advanced = checkpoint.get('processed', 0) != entry.checkpoint.get('processed', 0)
        if advanced:
            checkpoint.pop('delivery_title', None)
            checkpoint['sent_formats'] = changes.get('sent_formats', [])
        with self.db:
            if not self._write_checkpoint(entry, checkpoint):
                return
            if advanced:
                self.db.execute('DELETE FROM download_files WHERE download_id = ?', (entry.id,))
            elif self.has_files(entry) and 'sent_formats' in changes:
                self.db.executemany('DELETE FROM download_files WHERE download_id = ? AND format = ?',
                                    ((entry.id, fmt) for fmt in changes['sent_formats']))
        entry.checkpoint = checkpoint

    def finish(self, entry: SavedDownload, *, delivered: bool = False) -> None:
        with self.db:
            if delivered and (follow := entry.payload.get('follow')):
                self.library.record_delivery(entry.payload['message']['from_user']['id'], follow)
            self.db.execute('DELETE FROM downloads WHERE id = ? AND bot_id = ?', (entry.id, self.bot_id))
        removed = self.entries.pop(entry.id, None)
        if removed is not None and not removed.payload.get('alert'):
            self._regular_count -= 1
        self.deferred.discard(entry.id)

    def pause(self) -> int:
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO paused VALUES (?)', (self.bot_id,))
        self.paused = True
        self.generation += 1
        self.cutoff = max(self.entries, default=0)
        return self.cutoff

    def resume(self) -> None:
        with self.db:
            self.db.execute('DELETE FROM paused WHERE bot_id = ?', (self.bot_id,))
        self.paused = False
        self.generation += 1
        self.cutoff = 0
        self.deferred.clear()

    def restore_candidates(self, running, failed, *, parallel_sites=()):
        if self.paused and not self.cutoff:
            return
        retry_sites = {site_key(self.entries[entry_id].payload['url']) for entry_id in running
                       if entry_id not in self.sleeping_retries and entry_id in self.entries
                       and self.entries[entry_id].payload.get('alert')}
        for entry in self.entries.values():
            if entry.id in running or entry.id in failed:
                continue
            if self.paused and (entry.id > self.cutoff or entry.id in self.deferred):
                continue
            if entry.payload.get('alert'):
                site = site_key(entry.payload['url'])
                if site in retry_sites and site not in parallel_sites:
                    continue
                retry_sites.add(site)
            yield entry

    @asynccontextmanager
    async def collection_slot(self, user_id: int):
        async with self._collection_changed:
            await self._collection_changed.wait_for(lambda: user_id not in self._collection_users
                and len(self._collection_users) < self.collection_capacity)
            self._collection_users.add(user_id)
        try:
            yield
        finally:
            async with self._collection_changed:
                self._collection_users.discard(user_id)
                self._collection_changed.notify_all()
