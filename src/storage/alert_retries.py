from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
import json
from secrets import token_urlsafe

from psycopg import Connection

from src.exporters.formats import ALLOWED_FORMATS
from src.core.models import OPENING_PAGES
from src.sources.registry import is_ficbook_collection_url, is_supported_story_url


@dataclass(frozen=True, slots=True)
class AlertRetry:
    token: str
    user_id: int
    chat_id: int
    url: str
    formats: tuple[str, ...]
    cover_enabled: bool
    chapter_numbers: tuple[int, ...] | None
    sent_formats: tuple[str, ...] = ()
    delivered: bool = False
    username: str = ''
    full_name: str = ''
    opening_page: str = 'default'


def _release_connection(db: Connection, connection: AbstractContextManager, token: str, locked: bool) -> None:
    try:
        if locked:
            db.execute('SELECT pg_advisory_unlock(hashtextextended(%s, 78124))', (token,))
    except BaseException:
        db.close()
        raise
    finally:
        connection.__exit__(None, None, None)


class RetryClaim:
    """Keep a session lock until delivery ends; a process crash releases it in PostgreSQL."""

    def __init__(self, db: Connection, connection: AbstractContextManager, request: AlertRetry):
        self.db = db
        self.connection = connection
        self.request = request

    def record_sent(self, fmt: str) -> None:
        if fmt not in self.request.formats or fmt in self.request.sent_formats:
            raise ValueError('Unexpected delivered format')
        self.request = _record_sent(self.db, self.request, fmt)

    def close(self) -> None:
        _release_connection(self.db, self.connection, self.request.token, True)


def _record_sent(db: Connection, request: AlertRetry, fmt: str) -> AlertRetry:
    row = db.execute(
        """UPDATE alert_retries SET
            sent_formats = CASE WHEN %s = ANY(sent_formats) THEN sent_formats ELSE array_append(sent_formats, %s) END,
            delivered = formats <@ array_append(sent_formats, %s)
           WHERE token = %s AND %s = ANY(formats) RETURNING sent_formats, delivered""",
        (fmt, fmt, fmt, request.token, fmt),
    ).fetchone()
    if row is None:
        raise RuntimeError('Retry request expired during delivery')
    return replace(request, sent_formats=tuple(row['sent_formats']), delivered=row['delivered'])


class AlertRetryStore:
    def __init__(self, connect: Callable[[], AbstractContextManager[Connection]]):
        self.connect = connect

    def record_queued_sent(self, request: AlertRetry, fmt: str) -> AlertRetry:
        with self.connect() as db:
            return _record_sent(db, request, fmt)

    @staticmethod
    def initialize(db: Connection) -> None:
        db.execute("""
            CREATE TABLE IF NOT EXISTS alert_retries (
                token TEXT PRIMARY KEY,
                user_id BIGINT NOT NULL,
                chat_id BIGINT NOT NULL,
                url TEXT NOT NULL,
                formats TEXT[] NOT NULL,
                cover_enabled BOOLEAN NOT NULL,
                chapter_numbers INTEGER[],
                sent_formats TEXT[] NOT NULL DEFAULT '{}',
                delivered BOOLEAN NOT NULL DEFAULT FALSE,
                bot_id BIGINT NOT NULL,
                admin_chat_id BIGINT NOT NULL,
                message_id BIGINT,
                expires_at TIMESTAMPTZ NOT NULL DEFAULT now() + interval '30 days'
            )
        """)
        db.execute('CREATE INDEX IF NOT EXISTS idx_alert_retries_expiry ON alert_retries(expires_at)')
        # Nullable for old snapshots; their unexpired profile can supply the identity.
        db.execute('ALTER TABLE alert_retries ADD COLUMN IF NOT EXISTS username TEXT')
        db.execute('ALTER TABLE alert_retries ADD COLUMN IF NOT EXISTS full_name TEXT')
        db.execute("ALTER TABLE alert_retries ADD COLUMN IF NOT EXISTS opening_page TEXT NOT NULL DEFAULT 'default'")
        db.execute('ALTER TABLE alert_retries ADD COLUMN IF NOT EXISTS reserved_at TIMESTAMPTZ NOT NULL DEFAULT now()')
        db.execute('CREATE INDEX IF NOT EXISTS idx_alert_retries_pending_user '
                   'ON alert_retries(bot_id, admin_chat_id, user_id, chat_id) WHERE NOT delivered')

    def create(self, *, user_id: int, chat_id: int, url: str, formats: tuple[str, ...],
               cover_enabled: bool, chapter_numbers: set[int] | None,
               bot_id: int, admin_chat_id: int, username: str = '', full_name: str = '',
               opening_page: str = 'default') -> str | None:
        if (not formats or len(set(formats)) != len(formats) or not set(formats) <= set(ALLOWED_FORMATS)
                or len(url) > 4096 or not (is_supported_story_url(url) or is_ficbook_collection_url(url)) or user_id <= 0
                or opening_page not in OPENING_PAGES
                or (chapter_numbers is not None and (not chapter_numbers or len(chapter_numbers) > 10000
                                                     or any(n < 1 for n in chapter_numbers)))):
            raise ValueError('Invalid retry request')
        token = token_urlsafe(18)
        chapters = sorted(chapter_numbers) if chapter_numbers is not None else None
        identity = json.dumps((bot_id, admin_chat_id, user_id, chat_id, url, sorted(formats),
                               cover_enabled, chapters, opening_page))
        with self.connect() as db, db.transaction():
            db.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 78125))', (identity,))
            existing = db.execute("""
                SELECT 1 FROM alert_retries
                WHERE bot_id = %s AND admin_chat_id = %s AND user_id = %s AND chat_id = %s AND url = %s
                  AND formats @> %s::text[] AND formats <@ %s::text[] AND cover_enabled = %s
                  AND chapter_numbers IS NOT DISTINCT FROM %s::integer[] AND opening_page = %s
                  AND NOT delivered AND expires_at > now()
                  AND (message_id IS NOT NULL OR reserved_at > now() - interval '2 minutes')
                LIMIT 1
                """, (bot_id, admin_chat_id, user_id, chat_id, url, list(formats), list(formats),
                      cover_enabled, chapters, opening_page)).fetchone()
            if existing:
                return None
            db.execute("""
                INSERT INTO alert_retries
                    (token, user_id, chat_id, url, formats, cover_enabled, chapter_numbers, bot_id, admin_chat_id,
                     username, full_name, opening_page)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """, (token, user_id, chat_id, url, list(formats), cover_enabled,
                      chapters, bot_id, admin_chat_id, username[:64], full_name[:256], opening_page))
        return token

    def bind_message(self, token: str, message_id: int) -> None:
        with self.connect() as db:
            db.execute('UPDATE alert_retries SET message_id = %s WHERE token = %s AND message_id IS NULL',
                       (message_id, token))

    def replace_message(self, token: str, previous_id: int, message_id: int) -> None:
        with self.connect() as db:
            row = db.execute(
                'UPDATE alert_retries SET message_id = %s, expires_at = now() + interval \'30 days\' '
                'WHERE token = %s AND message_id IN (%s, %s) RETURNING token',
                (message_id, token, previous_id, message_id),
            ).fetchone()
            if row is None:
                raise RuntimeError('Retry alert could not be rebound')

    def claim(self, token: str, bot_id: int, admin_chat_id: int, message_id: int) -> RetryClaim | None:
        connection = self.connect()
        db = connection.__enter__()
        locked = False
        try:
            locked = db.execute('SELECT pg_try_advisory_lock(hashtextextended(%s, 78124)) AS locked',
                                (token,)).fetchone()['locked']
            if locked:
                row = db.execute("""SELECT * FROM alert_retries WHERE token = %s AND bot_id = %s
                    AND admin_chat_id = %s AND message_id = %s AND expires_at > now()""",
                    (token, bot_id, admin_chat_id, message_id)).fetchone()
                if row is not None and is_supported_story_url(row['url']):
                    profile = {}
                    if row['full_name'] is None:
                        profile = db.execute('SELECT username, full_name FROM bot_users WHERE user_id = %s '
                                             'AND profile_expires_at > now()', (row['user_id'],)).fetchone() or {}
                    request = AlertRetry(
                        row['token'], row['user_id'], row['chat_id'], row['url'], tuple(row['formats']),
                        row['cover_enabled'], tuple(row['chapter_numbers']) if row['chapter_numbers'] is not None else None,
                        tuple(row['sent_formats']), row['delivered'],
                        row['username'] or profile.get('username', ''),
                        row['full_name'] or profile.get('full_name', ''),
                        row.get('opening_page', 'default'),
                    )
                    return RetryClaim(db, connection, request)
        except BaseException:
            _release_connection(db, connection, token, locked)
            raise
        _release_connection(db, connection, token, locked)
        return None
