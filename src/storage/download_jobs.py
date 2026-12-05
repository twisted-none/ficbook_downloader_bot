"""Durable job descriptions and delivery checkpoints, owned by the bot event loop."""

import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
from pathlib import Path
import sqlite3

from src.storage.library import Library
from src.sources.registry import site_key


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
        self.library = Library(self.db, bot_id)
        self.bot_id = bot_id
        self.capacity = capacity
        self.collection_capacity = collection_capacity
        self._collection_users: set[int] = set()
        self._collection_changed = asyncio.Condition()
        with self.db:
            self.db.execute('''CREATE TABLE IF NOT EXISTS downloads (
                id INTEGER PRIMARY KEY AUTOINCREMENT, bot_id INTEGER NOT NULL,
                payload TEXT NOT NULL, checkpoint TEXT NOT NULL DEFAULT '{}')''')
            self.db.execute('CREATE TABLE IF NOT EXISTS paused (bot_id INTEGER PRIMARY KEY)')
        self.entries = {row[0]: SavedDownload(row[0], json.loads(row[1]), json.loads(row[2]))
                        for row in self.db.execute('SELECT id, payload, checkpoint FROM downloads '
                                                   'WHERE bot_id = ? ORDER BY id', (bot_id,))}
        self._regular_count = sum(not entry.payload.get('alert') for entry in self.entries.values())
        self.paused = self.db.execute('SELECT 1 FROM paused WHERE bot_id = ?', (bot_id,)).fetchone() is not None
        self.cutoff = 0
        self.generation = 0
        self.deferred: set[int] = set()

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

    def save(self, entry: SavedDownload, **changes) -> None:
        checkpoint = {**entry.checkpoint, **changes}
        with self.db:
            self.db.execute('UPDATE downloads SET checkpoint = ? WHERE id = ? AND bot_id = ?',
                            (json.dumps(checkpoint), entry.id, self.bot_id))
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

    def restore_candidates(self, running, failed):
        if self.paused and not self.cutoff:
            return
        retry_sites = {site_key(self.entries[entry_id].payload['url']) for entry_id in running
                       if entry_id in self.entries and self.entries[entry_id].payload.get('alert')}
        for entry in self.entries.values():
            if entry.id in running or entry.id in failed:
                continue
            if self.paused and (entry.id > self.cutoff or entry.id in self.deferred):
                continue
            if entry.payload.get('alert'):
                site = site_key(entry.payload['url'])
                if site in retry_sites:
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
