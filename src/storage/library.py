"""User search presets, collection retries and followed works for one bot."""

import json
from time import time


class Library:
    def __init__(self, db, bot_id):
        self.db = db
        self.bot_id = bot_id
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS collection_retries (
                bot_id INTEGER NOT NULL, token TEXT NOT NULL, user_id INTEGER NOT NULL, chat_id INTEGER NOT NULL,
                payload TEXT NOT NULL, expires REAL NOT NULL, PRIMARY KEY(bot_id, token))""")
            db.execute("""CREATE TABLE IF NOT EXISTS search_presets (
                id INTEGER PRIMARY KEY, bot_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
                source TEXT NOT NULL, name TEXT NOT NULL, filters TEXT NOT NULL,
                UNIQUE(bot_id, user_id, source, name))""")
            db.execute("""CREATE TABLE IF NOT EXISTS followed_stories (
                id INTEGER PRIMARY KEY AUTOINCREMENT, bot_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
                url TEXT NOT NULL, title TEXT NOT NULL, options TEXT NOT NULL, seen TEXT NOT NULL,
                paused INTEGER NOT NULL DEFAULT 0, completed INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT '', UNIQUE(bot_id, user_id, url))""")

    def save_retry(self, token, user_id, chat_id, payload, days):
        with self.db:
            now = time()
            self.db.execute('DELETE FROM collection_retries WHERE bot_id = ? AND expires <= ?', (self.bot_id, now))
            self.db.execute('INSERT OR IGNORE INTO collection_retries VALUES (?, ?, ?, ?, ?, ?)',
                            (self.bot_id, token, user_id, chat_id, json.dumps(payload), now + days * 86400))

    def retry(self, token, user_id, chat_id):
        row = self.db.execute("""SELECT payload FROM collection_retries
            WHERE bot_id = ? AND token = ? AND user_id = ? AND chat_id = ? AND expires > ?""",
                              (self.bot_id, token, user_id, chat_id, time())).fetchone()
        return json.loads(row[0]) if row else None

    def consume_retry(self, token, user_id, chat_id):
        """Must be called inside the transaction that admits the retry job."""
        result = self.db.execute("""DELETE FROM collection_retries
            WHERE bot_id = ? AND token = ? AND user_id = ? AND chat_id = ? AND expires > ?""",
                                 (self.bot_id, token, user_id, chat_id, time()))
        return result.rowcount == 1

    def prune_retries(self):
        with self.db:
            self.db.execute('DELETE FROM collection_retries WHERE bot_id = ? AND expires <= ?', (self.bot_id, time()))

    def presets(self, user_id, source):
        return [(row[0], row[1], json.loads(row[2])) for row in self.db.execute(
            'SELECT id, name, filters FROM search_presets WHERE bot_id=? AND user_id=? AND source=? ORDER BY id',
            (self.bot_id, user_id, source))]

    def save_preset(self, user_id, source, name, filters):
        with self.db:
            self.db.execute("""INSERT INTO search_presets(bot_id,user_id,source,name,filters)
                VALUES(?,?,?,?,?) ON CONFLICT(bot_id,user_id,source,name) DO UPDATE SET filters=excluded.filters""",
                            (self.bot_id, user_id, source, name, json.dumps(filters)))

    def delete_preset(self, user_id, source, preset_id):
        with self.db:
            self.db.execute('DELETE FROM search_presets WHERE bot_id=? AND user_id=? AND source=? AND id=?',
                            (self.bot_id, user_id, source, preset_id))

    def add_follow(self, user_id, url, title, options, seen, status):
        with self.db:
            cursor = self.db.execute("""INSERT INTO followed_stories(bot_id,user_id,url,title,options,seen,status)
                VALUES(?,?,?,?,?,?,?) ON CONFLICT(bot_id,user_id,url) DO NOTHING""",
                                     (self.bot_id, user_id, url, title, json.dumps(options), json.dumps(seen), status))
        return cursor.lastrowid if cursor.rowcount else None

    def follows(self, user_id=None):
        columns = 'id,user_id,url,title,options,seen,paused,completed,status'
        rows = self.db.execute(f'SELECT {columns} FROM followed_stories WHERE bot_id=? AND user_id=? ORDER BY id',
                               (self.bot_id, user_id)) if user_id is not None else self.db.execute(
                                   f'SELECT {columns} FROM followed_stories WHERE bot_id=? AND paused=0 AND completed=0 ORDER BY id',
                                   (self.bot_id,))
        return [self._follow(row) for row in rows]

    def follow(self, follow_id, user_id):
        row = self.db.execute("""SELECT id,user_id,url,title,options,seen,paused,completed,status
            FROM followed_stories WHERE bot_id=? AND id=? AND user_id=?""",
                              (self.bot_id, follow_id, user_id)).fetchone()
        return self._follow(row) if row else None

    @staticmethod
    def _follow(row):
        return dict(id=row[0], user_id=row[1], url=row[2], title=row[3], options=json.loads(row[4]),
                    seen=json.loads(row[5]), paused=bool(row[6]), completed=bool(row[7]), status=row[8])

    def edit_follow(self, follow_id, user_id, *, options=None, paused=None, status=None, completed=None):
        with self.db:
            self.db.execute("""UPDATE followed_stories SET options=COALESCE(?,options),
                paused=COALESCE(?,paused), status=COALESCE(?,status), completed=COALESCE(?,completed)
                WHERE bot_id=? AND id=? AND user_id=?""",
                            (json.dumps(options) if options is not None else None, paused, status, completed, self.bot_id,
                             follow_id, user_id))

    def remove_follow(self, follow_id, user_id):
        with self.db:
            self.db.execute('DELETE FROM followed_stories WHERE bot_id=? AND id=? AND user_id=?',
                            (self.bot_id, follow_id, user_id))

    def record_delivery(self, user_id, delivery):
        """Called inside the same transaction that removes the delivered queue entry."""
        row = self.follow(delivery['id'], user_id)
        if row:
            seen = sorted(set(row['seen']) | set(delivery['chapters']))
            options = row['options']
            if delivery.get('initial'):
                options.pop('initial_pending', None)
            completed = delivery['completed'] and options['mode'] == 'complete'
            self.db.execute('UPDATE followed_stories SET seen=?, options=?, completed=MAX(completed,?) WHERE bot_id=? AND id=?',
                            (json.dumps(seen), json.dumps(options), completed, self.bot_id, row['id']))
