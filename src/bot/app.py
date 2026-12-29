from __future__ import annotations

import asyncio
from copy import deepcopy
import json
from contextlib import nullcontext
from collections.abc import Awaitable, Callable
from concurrent.futures import Future
from dataclasses import dataclass, replace
from html import escape
import logging
from math import ceil
import re
import sqlite3
from secrets import token_urlsafe
from threading import Lock
from time import monotonic, time
from typing import Any
from urllib.parse import urlsplit

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TEST
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.filters import Command, CommandStart, or_f
from aiogram.types import (
    BufferedInputFile,
    BotCommand,
    BotCommandScopeChat,
    CallbackQuery,
    Message,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
)
from aiogram.utils.chat_action import ChatActionSender

from src.storage.analytics import AnalyticsStore, UserDownloadSettings, _public_story_url
from src.storage.alert_retries import AlertRetry, AlertRetryStore
from src.storage.download_jobs import CollectionRetryExpired, DownloadJobs, restoring_job
from src.bot.alert_redelivery import AlertRedelivery, Redelivery, RETRY_PREFIX, poll_bots, retry_keyboard
from src.bot.subscriptions import (
    SEARCH_BUTTON, has_subscription, register_subscription_handlers, subscription_reminder_loop, trial_button,
)
from src.bot.discovery import clear_search, register_discovery_handlers, show_author, start_search
from src.bot.following import FollowDeliveryPaused, clear_follow_input, follow_loop, register_follow_handlers
from src.bot.presentation import NEXT_PAGE, PREVIOUS_PAGE, shorten_label
from src.bot.chapter_buttons import PAGE_SIZE as CHAPTER_BUTTON_PAGE, buttons as _chapter_buttons
from src.bot.reader_profiles import clear_profile_input, offer_profile, register_reader_profiles
from src.bot.author_watch import author_watch_loop, register_author_watch
from src.bot.keyboard_refresh import KeyboardRefresh
from src.sources.discovery import ficbook_author_url
from src.bot.alert_relay import PREFIX as CARD_RETRY_PREFIX, relay_card_retry
from src.bot.types import PendingChapterSelection, PendingSupportMessage, SettingsDraft, SettingsSession
from src.bot.sessions import ExpiringDict, ExpiringSet
from src.bot.jobs import JobRegistry, current_job, download_key
from src.bot.telegram_delivery import DeliveryDeferred, TelegramDeliveryError, deliver, telegram_delivery
from src.bot.ui import (
    active_download_status as _active_download_status,
    cancel_keyboard as _cancel_keyboard,
    chapter_selection_input_text as _chapter_selection_input_text,
    developer_error_text as _developer_error_text,
    download_error_text as _download_error_text,
    download_progress_percent as _download_progress_percent,
    download_identity as _download_identity,
    format_list as _format_list,
    main_keyboard as _main_keyboard,
    main_keyboard_for_message as _main_keyboard_for_message,
    main_keyboard_for_user as _main_keyboard_for_user,
    progress_text as _progress_text,
    queue_status as _queue_status,
    reply_keyboard as _reply_keyboard,
    sending_status as _sending_status,
    settings_back_keyboard as _settings_back_keyboard,
    settings_changed as _settings_changed,
    settings_cover_keyboard as _settings_cover_keyboard,
    settings_cover_text as _settings_cover_text,
    settings_formats_keyboard as _settings_formats_keyboard,
    settings_formats_text as _settings_formats_text,
    settings_menu_keyboard as _settings_menu_keyboard,
    settings_menu_text as _settings_menu_text,
    settings_save_error_text as _settings_save_error_text,
    settings_unsaved_keyboard as _settings_unsaved_keyboard,
    settings_unsaved_text as _settings_unsaved_text,
    support_keyboard as _support_keyboard,
    support_confirmation_keyboard as _support_confirmation_keyboard,
    WELCOME_TEXT,
)
from src.core.chapter_selection import ChapterSelectionError, parse_chapter_selection
from src.core.config import Settings
from src.core.retry_rounds import interruptible
from src.core.download_queue import (
    AO3ReadPausedError,
    FAILOVER_PRIORITY,
    PREMIUM_PRIORITY,
    DownloadQueuePool,
    QueueAssignment,
    QueueFullError,
    suspend_download_slot,
)
from src.core.limits import (ResourceLimitError, ResourceLimits, bounded_async_operation,
                             check_deadline, close_download_workers, current_limits, run_worker, validate_story)
from src.exporters.epub import build_epub
from src.exporters.fb2 import build_fb2
from src.sources.ficbook import (
    FicbookAccount,
    FicbookClient,
    FicbookError,
    FicbookLoginError,
    FicbookNotFoundError,
    FicbookPaidContentError,
    FicbookRateLimitError,
    RanobelibSiteUnavailableError,
    RanobelibApiError,
    FicbookSiteStatus,
    FicbookSiteUnavailableError,
    AO3SiteUnavailableError,
)
from src.sources.ao3_status import AO3SiteStatus, probe_status as probe_ao3_status
from src.core.limits import suspend_deadline
from src.exporters.formats import ALLOWED_FORMATS, build_docx, build_pdf, build_txt, normalize_formats
from src.sources.share_links import (
    MISSING_FICBOOK_ID_TEXT, ShareLinkError, extract_download_url, is_google_share_url, resolve_share_url,
)
from src.sources.collections import CollectionError, FicbookCollection
from src.sources.registry import (
    SUPPORTED_HOST_MARKERS, is_ficbook_collection_url, is_ficbook_url_missing_work_id,
    is_supported_story_url, normalize_collection_url, normalize_url,
    site_display_name, site_key,
)
from src.monitoring.metrics import run_metrics_server
from src.storage.retention import run_history_retention
from src.core.models import OPENING_PAGES, Story, StoryPreview
from src.core.progress import ProgressReporter
from src.core.covers import cover_for_story
from src.storage.users import UserStore, UserStoreError

router = Router()
URL_RE = re.compile(r"https?://[^\s]+")
logger = logging.getLogger(__name__)
_broadcast_waiting: ExpiringSet[int] = ExpiringSet()
_support_waiting: ExpiringSet[int] = ExpiringSet()
_support_pending: ExpiringDict[int, PendingSupportMessage] = ExpiringDict()
_reply_waiting: ExpiringDict[int, int] = ExpiringDict()
_settings_drafts: ExpiringDict[int, SettingsSession] = ExpiringDict()
_chapter_waiting: ExpiringDict[int, PendingChapterSelection] = ExpiringDict()
_chapter_preparing: dict[tuple[int, int], asyncio.Task] = {}
_CHAPTERS_LOADING = 'Считываю список глав. Дождись сообщения с общим числом глав.'
_collection_users: set[int] = set()
_jobs = JobRegistry()


@dataclass(frozen=True)
class FailedCollection:
    message: Message
    collection: FicbookCollection
    formats: tuple[str, ...]
    cover_enabled: bool
    user_id: int
    chat_id: int
    opening_page: str = 'default'
    summary: str = ''


_failed_collections: ExpiringDict[str, FailedCollection] = ExpiringDict(max_entries=1000)
_session_stores = (_broadcast_waiting, _support_waiting, _support_pending,
                   _reply_waiting, _settings_drafts, _chapter_waiting, _failed_collections)
FICBOOK_SITE_RECHECK_SECONDS = 60.0
ACTIVE_PROGRESS_UPDATE_SECONDS = 5.0
TELEGRAM_SEND_ATTEMPTS = 3
TELEGRAM_SEND_RETRY_DELAY_SECONDS = 3.0


class TelegramEditGate:
    _MAX_TRACKED_CHATS = 1024
    _STALE_CHAT_SECONDS = 600.0

    def __init__(self, min_interval: float = 1.1) -> None:
        self._min_interval = min_interval
        self._guard = asyncio.Lock()
        self._locks: dict[int, asyncio.Lock] = {}
        self._last_edit: dict[int, float] = {}

    async def edit(self, message: Message, text: str) -> None:
        chat_id = getattr(getattr(message, "chat", None), "id", None)
        if chat_id is None:
            await message.edit_text(text, **_job_markup())
            return
        async with self._guard:
            if chat_id not in self._locks and len(self._locks) >= self._MAX_TRACKED_CHATS:
                self._prune_stale_chats()
            lock = self._locks.setdefault(chat_id, asyncio.Lock())
        # With a real bot, the shared delivery gate already serializes and paces
        # each chat. Never build a second line of obsolete edits in front of it.
        if getattr(message, 'bot', None) is not None:
            await deliver(message, lambda: message.edit_text(text, **_job_markup()), optional=True)
            return
        async with lock:
            delay = self._min_interval - (monotonic() - self._last_edit.get(chat_id, 0.0))
            if delay > 0:
                await asyncio.sleep(delay)
            try:
                await deliver(message, lambda: message.edit_text(text, **_job_markup()), optional=True)
            finally:
                self._last_edit[chat_id] = monotonic()

    def _prune_stale_chats(self) -> None:
        cutoff = monotonic() - self._STALE_CHAT_SECONDS
        stale = [
            chat_id
            for chat_id, edited_at in self._last_edit.items()
            if edited_at < cutoff and not self._locks[chat_id].locked()
        ]
        for chat_id in stale:
            self._locks.pop(chat_id, None)
            self._last_edit.pop(chat_id, None)


_telegram_edit_gate = TelegramEditGate()


class ProgressMessage:
    def __init__(self, message: Message | None, *, min_interval: float = 1.0, initial_text: str = "") -> None:
        self._message = message
        self._loop = asyncio.get_running_loop()
        self._lock = asyncio.Lock()
        self._last_text = initial_text
        self._last_edited_at = 0.0
        self._min_interval = min_interval
        self._retry_after_until = 0.0
        self._pending_text = ""
        self._pending_force = False
        self._pending_task: asyncio.Task[None] | None = None
        self._closed = False
        self._phase = 0
        self._thread_phase = 0
        self._posts: set[asyncio.Task] = set()

    async def post(self, text: str) -> None:
        """Yield to the edit without holding the download worker on network I/O."""
        if self._closed:
            return
        task = asyncio.create_task(self.set(text, force=True, _phase=self._phase))
        self._posts.add(task)
        task.add_done_callback(self._post_done)
        await asyncio.sleep(0)

    def _post_done(self, task: asyncio.Task) -> None:
        self._posts.discard(task)
        if not task.cancelled() and (error := task.exception()):
            logger.warning('Skipped progress update (%s)', type(error).__name__)

    async def start_phase(self, text: str, *, thread_updates: bool = True) -> None:
        async with self._lock:
            self._phase += 1
            phase = self._phase
            self._thread_phase = phase if thread_updates else -1
            self._clear_pending_locked()
        await self.set(text, force=True, _phase=phase)

    async def set(self, text: str, *, force: bool = False, _phase: int | None = None) -> None:
        async with self._lock:
            if self._closed or (_phase is not None and _phase != self._phase):
                return
            job = current_job.get()
            if job is not None:
                text = 'Отменяю загрузку. Ожидаю завершения текущего запроса...' if job.cancel_requested else text
                job.text = text
            if self._message is None:
                self._last_text = text
                return
            now = monotonic()
            if text == self._last_text:
                return
            if force:
                self._clear_pending_locked()
            if text == self._pending_text:
                self._pending_force = self._pending_force or force
                return
            if now < self._retry_after_until:
                self._schedule_pending_locked(text, force=force, delay=self._retry_after_until - now)
                return
            if not force and now - self._last_edited_at < self._min_interval:
                self._schedule_pending_locked(text, force=force, delay=self._min_interval - (now - self._last_edited_at))
                return
            try:
                await _telegram_edit_gate.edit(self._message, text)
            except DeliveryDeferred as exc:
                self._schedule_pending_locked(text, force=force, delay=exc.delay)
                return
            except TelegramRetryAfter as exc:
                retry_after = float(getattr(exc, "retry_after", 60))
                self._retry_after_until = monotonic() + retry_after + 1.0
                self._schedule_pending_locked(text, force=force, delay=retry_after + 1.0)
                logger.warning("Telegram throttled progress edit for %.0f seconds", retry_after)
                return
            except (TelegramNetworkError, TelegramServerError) as exc:
                logger.warning("Telegram transient error while editing progress: %s", exc)
                self._schedule_pending_locked(text, force=force, delay=TELEGRAM_SEND_RETRY_DELAY_SECONDS)
                return
            except TelegramBadRequest as exc:
                if "message is not modified" in str(exc).lower():
                    self._last_text = text
                    self._last_edited_at = monotonic()
                    return
                if "can't be edited" in str(exc).lower() or "message to edit not found" in str(exc).lower():
                    self._message = None
                    return
                logger.warning("Failed to edit progress message: %s", exc)
                return
            self._last_text = text
            self._last_edited_at = monotonic()

    async def set_required(self, text: str, *, wait_for_throttle: bool = True) -> bool:
        job = current_job.get()
        if job is not None:
            job.text = text
        if self._message is None:
            return False
        while True:
            delay = 0.0
            async with self._lock:
                self._clear_pending_locked()
                if self._closed:
                    return text == self._last_text
                if text == self._last_text:
                    self._closed = True
                    return True
                now = monotonic()
                if now < self._retry_after_until:
                    if not wait_for_throttle:
                        return False
                    delay = self._retry_after_until - now
                else:
                    try:
                        await _telegram_edit_gate.edit(self._message, text)
                    except DeliveryDeferred:
                        return False
                    except TelegramRetryAfter as exc:
                        retry_after = float(getattr(exc, "retry_after", 60))
                        self._retry_after_until = monotonic() + retry_after + 1.0
                        if not wait_for_throttle:
                            return False
                        delay = retry_after + 1.0
                    except (TelegramNetworkError, TelegramServerError) as exc:
                        logger.warning("Telegram transient error while setting required progress: %s", exc)
                        return False
                    except TelegramBadRequest as exc:
                        if "message is not modified" in str(exc).lower():
                            self._last_text = text
                            self._last_edited_at = monotonic()
                            self._closed = True
                            return True
                        logger.warning("Failed to set required progress text: %s", exc)
                        return False
                    else:
                        self._last_text = text
                        self._last_edited_at = monotonic()
                        self._closed = True
                        return True
            await asyncio.sleep(max(0.05, delay))

    def from_thread(self, text: str, *, force: bool = False) -> Future[None]:
        # Capture the phase before scheduling: an old callback may run after maintenance starts.
        phase = self._thread_phase
        return asyncio.run_coroutine_threadsafe(self.set(text, force=force, _phase=phase), self._loop)

    async def close(self) -> None:
        for task in tuple(self._posts):
            task.cancel()
        if self._posts:
            await asyncio.gather(*self._posts, return_exceptions=True)
        async with self._lock:
            self._closed = True
            self._clear_pending_locked()

    def _schedule_pending_locked(self, text: str, *, force: bool, delay: float) -> None:
        self._pending_text = text
        self._pending_force = self._pending_force or force
        if self._pending_task and not self._pending_task.done():
            return
        self._pending_task = asyncio.create_task(self._flush_pending_after(max(0.05, delay)))

    def _clear_pending_locked(self) -> None:
        self._pending_text = ""
        self._pending_force = False
        if self._pending_task and not self._pending_task.done():
            self._pending_task.cancel()
        self._pending_task = None

    async def _flush_pending_after(self, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        async with self._lock:
            text = self._pending_text
            force = self._pending_force
            phase = self._phase
            self._pending_text = ""
            self._pending_force = False
            self._pending_task = None
        if text:
            await self.set(text, force=force, _phase=phase)


class DownloadProgressState:
    def __init__(self, *, source_url: str = '') -> None:
        self._lock = Lock()
        self._attempt_started_at = monotonic()
        self._actual_percent = 0
        self._shown_percent = 0
        self._stage = 'Получаю информацию о фанфике'
        self._identity = _download_identity(url=source_url)

    def start_attempt(self) -> None:
        with self._lock:
            self._attempt_started_at = monotonic()

    def observe(self, text: str) -> None:
        self.set_stage(text)
        self.set_actual(_download_progress_percent(text))

    def set_stage(self, text: str) -> None:
        with self._lock:
            self._stage = text[:400]

    def set_title(self, title: str) -> None:
        if title.strip():
            with self._lock:
                self._identity = _download_identity(title=title)

    def with_identity(self, text: str) -> str:
        with self._lock:
            identity = self._identity
        return identity + '\n' + text if identity else text

    def status(self, formats: tuple[str, ...]) -> str:
        with self._lock:
            stage = self._stage
        return self.with_identity(_active_download_status(formats, self.percent()) + '\n' + escape(stage))

    def set_actual(self, percent: int) -> None:
        with self._lock:
            self._actual_percent = max(self._actual_percent, min(95, percent))

    def percent(self) -> int:
        with self._lock:
            elapsed = max(0.0, monotonic() - self._attempt_started_at)
            timed = min(95, int(elapsed / 120.0 * 90))
            self._shown_percent = max(self._shown_percent, self._actual_percent, timed)
            return self._shown_percent


class RegisterUserMiddleware(BaseMiddleware):
    async def __call__(
        self,
        handler: Callable[[Message, dict[str, Any]], Awaitable[Any]],
        event: Message,
        data: dict[str, Any],
    ) -> Any:
        user_id = event.from_user.id if event.from_user else None
        waiting = any(user_id in state for state in (
            _support_waiting, _broadcast_waiting, _reply_waiting, _chapter_waiting,
        ))
        text = getattr(event, 'text', None) or ''
        url = extract_download_url(text) if not waiting and not text.lstrip().startswith('/') else None
        if url and not is_ficbook_url_missing_work_id(url):
            status = await _acknowledge_link(event)
            data['initial_status'] = status
            data['acknowledgement_attempted'] = True
        user_store: UserStore | None = data.get("user_store")
        if user_store and event.from_user:
            try:
                await asyncio.to_thread(user_store.add, event.from_user.id)
            except (UserStoreError, OSError):
                logger.error('User registry could not be updated; existing data left intact')
        analytics_store: AnalyticsStore | None = data.get("analytics_store")
        if analytics_store and event.from_user:
            await _record_user(analytics_store, event.from_user)
        return await handler(event, data)


def create_dispatcher(
    client: FicbookClient,
    admin_chat_id: int | None,
    alert_bot: Bot | None,
    user_store: UserStore,
    analytics_store: AnalyticsStore,
    download_queues: DownloadQueuePool,
    premium_queue_user_ids: frozenset[int],
) -> Dispatcher:
    dispatcher = Dispatcher()
    dispatcher["ficbook_client"] = client
    dispatcher["admin_chat_id"] = admin_chat_id
    dispatcher["alert_bot"] = alert_bot
    dispatcher["user_store"] = user_store
    dispatcher["analytics_store"] = analytics_store
    dispatcher["download_queues"] = download_queues
    dispatcher["premium_queue_user_ids"] = premium_queue_user_ids
    router.message.middleware(RegisterUserMiddleware())
    dispatcher.include_router(router)
    return dispatcher


async def _expire_sessions(saved=None) -> None:
    while True:
        await asyncio.sleep(60)
        for store in _session_stores:
            store.expire()
        if saved is not None:
            try:
                saved.library.prune_retries()
            except sqlite3.Error:
                logger.warning('Could not prune expired collection retries')


@router.callback_query(F.data.startswith(RETRY_PREFIX))
async def on_alert_retry(callback: CallbackQuery, alert_redelivery: AlertRedelivery | None = None) -> None:
    if alert_redelivery is not None:
        await alert_redelivery.handle(callback)
    else:
        await callback.answer('Повторная отправка недоступна.', show_alert=True)


@router.callback_query(F.data.startswith(CARD_RETRY_PREFIX))
async def on_card_alert_retry(callback: CallbackQuery) -> None:
    await relay_card_retry(callback)


@router.message(CommandStart())
async def on_start(message: Message, analytics_store: AnalyticsStore, admin_chat_id: int | None) -> None:
    offer = None
    if message.from_user:
        await _record_user(analytics_store, message.from_user, started=True)
        try:
            await has_subscription(analytics_store, message.from_user.id)
            if message.chat.type == 'private':
                periods = await asyncio.to_thread(analytics_store.subscriptions.access_periods, message.from_user.id)
                offer = trial_button(periods)
        except Exception:
            logger.warning('Could not look up subscription for keyboard', exc_info=True)
    await message.answer(WELCOME_TEXT, reply_markup=_main_keyboard_for_message(message, admin_chat_id))
    if offer:
        await message.answer('Попробуй все возможности подписки бесплатно в течение недели.',
                             reply_markup=InlineKeyboardMarkup(inline_keyboard=[[offer]]))


@router.message(or_f(Command("help"), F.text == "🆘 Поддержка"))
async def on_help(message: Message, admin_chat_id: int | None) -> None:
    if not message.from_user:
        return
    if admin_chat_id is None:
        await message.answer("Поддержка сейчас недоступна.", reply_markup=_main_keyboard_for_message(message, admin_chat_id))
        return
    _support_pending.pop(message.from_user.id, None)
    _support_waiting.add(message.from_user.id)
    await message.answer(
        "Напиши сообщение для поддержки следующим сообщением. /cancel — отменить.",
        reply_markup=_cancel_keyboard(),
    )


@router.message(or_f(Command("settings"), F.text == "⚙️ Настройки"))
async def on_settings(message: Message, analytics_store: AnalyticsStore, admin_chat_id: int | None) -> None:
    if not message.from_user:
        return
    clear_profile_input(message)
    settings = await _get_user_download_settings(analytics_store, message.from_user.id)
    draft = SettingsDraft(settings.formats, settings.chapter_selection_enabled, settings.cover_enabled, settings.opening_page)
    profiles = False
    if message.chat.type == 'private':
        try:
            profiles = await has_subscription(analytics_store, message.from_user.id)
        except Exception:
            logger.warning('Could not load reader profile eligibility', exc_info=True)
    sent = await message.answer(_settings_menu_text(draft), reply_markup=_settings_menu_keyboard(draft, profiles=profiles))
    _settings_drafts[message.from_user.id] = SettingsSession(
        saved=draft, draft=draft, message_id=sent.message_id, chat_id=sent.chat.id, profiles_enabled=profiles,
    )


@router.message(Command("broadcast"))
async def on_broadcast_command(message: Message, admin_chat_id: int | None) -> None:
    if not _is_admin(message, admin_chat_id):
        await message.answer("Команда доступна только администратору.")
        return
    _broadcast_waiting.add(message.from_user.id)
    await message.answer(
        "Пришли следующим сообщением текст рассылки. /cancel — отменить.",
        reply_markup=_main_keyboard_for_message(message, admin_chat_id),
    )


@router.message(Command("queue"))
async def on_queue_command(
    message: Message,
    admin_chat_id: int | None,
    download_queues: DownloadQueuePool,
) -> None:
    if not _is_admin(message, admin_chat_id):
        await message.answer("Команда доступна только администратору.")
        return
    saved = download_queues.saved_jobs
    counts = await download_queues.counts_by_site()
    phases = {}
    if saved is not None:
        counts = {}
        for entry in saved.entries.values():
            key = site_key(entry.payload['url'])
            active, waiting = counts.get(key, (0, 0))
            job = _jobs.get(entry.payload['token'])
            if job is not None and job.started and not job.waiting_for_site:
                detail = phases.setdefault(key, {'convert': 0, 'upload': 0})
                if job.phase in detail:
                    detail[job.phase] += 1
                active += job.phase != 'upload'
            else:
                waiting += 1
            counts[key] = (active, waiting)
    lines = ['Загрузки на паузе.' if saved and saved.paused else 'Очередь загрузок']
    deferred_sites = ({site_key(saved.entries[entry_id].payload['url']) for entry_id in saved.deferred}
                      if saved is not None else set())
    ao3_retry_in = download_queues.ao3_retry_at - monotonic()
    for key in dict.fromkeys(site_key('https://' + host) for host in SUPPORTED_HOST_MARKERS):
        active, waiting = counts.get(key, (0, 0))
        outage = ' · техработы' if key in deferred_sites or download_queues.is_site_unavailable(key) else ''
        if key == 'ranobelib.me' and download_queues.ranobelib_retry_at > monotonic():
            outage = (' · API недоступен' if download_queues.ranobelib_api_down
                      else ' · ограничение доступа RanobeLIB')
            if not (saved and saved.paused):
                outage += f' · следующая попытка примерно через {ceil((download_queues.ranobelib_retry_at - monotonic()) / 60)} мин.'
        if key == 'archiveofourown.org' and waiting and not (saved and saved.paused):
            interval = download_queues.ao3_next_download - monotonic()
            if interval > 0 and not outage:
                outage = f' · интервал между загрузками, осталось {ceil(interval)} сек.'
        if key == 'archiveofourown.org' and ao3_retry_in > 0:
            outage = ' · пауза после ограничения запросов'
            if waiting and not (saved and saved.paused):
                outage += f' · следующая попытка примерно через {ceil(ao3_retry_in / 60)} мин.'
        cycle = download_queues.rounds.get(key)
        if cycle and (cycle.pending or cycle.failed):
            outage += f' · круг {cycle.number}, проверено {cycle.checked}, отложено {len(cycle.failed)}'
            if cycle.remaining:
                outage += f' · повтор через {ceil(cycle.remaining / 60)} мин.'
        detail = phases.get(key, {})
        converting = detail.get('convert', 0)
        extra = (f' · скачивание {active - converting}, создание файлов {converting}, '
                 f'отправка в Telegram {detail.get("upload", 0)}') if detail else ''
        lines.append(f'{site_display_name("https://" + key)}: выполняется {active}, ждёт {waiting}{extra}{outage}')
    await message.answer('\n'.join(lines))


@router.message(F.chat.type == 'private', or_f(Command('myqueue'), F.text == '📋 Моя очередь'))
async def on_my_queue(message: Message, download_queues: DownloadQueuePool) -> None:
    text, markup = _my_queue_page(download_queues, message.from_user.id, message.chat.id, 0)
    await message.answer(text, reply_markup=markup, link_preview_options=LinkPreviewOptions(is_disabled=True))


@router.message(or_f(Command('resetwait'), F.text == '🔄 Сбросить ожидание'))
async def on_reset_wait(message: Message, admin_chat_id: int | None, download_queues: DownloadQueuePool):
    if not _is_admin(message, admin_chat_id):
        await message.answer('Команда доступна только администратору.')
        return
    protected = download_queues.reset_waits()
    text = 'Внутренние таймеры ожидания сброшены. Заявки сохранены.'
    if protected:
        text += '\nСохраняю обязательный Retry-After для ' + ', '.join(protected) + '.'
    await message.answer(text)


@router.message(Command('stop'))
async def on_stop_queue(message: Message, admin_chat_id: int | None, download_queues: DownloadQueuePool,
                        restore_downloads: Callable[[], None] | None = None) -> None:
    if not _is_admin(message, admin_chat_id):
        await message.answer('Команда доступна только администратору.')
        return
    saved = download_queues.saved_jobs
    if saved is None or saved.paused:
        await message.answer('Загрузки уже на паузе.' if saved else 'Сохранение очереди недоступно.')
        return
    cutoff = saved.pause()
    generation = saved.generation
    await _answer_status_with_retry(
        message, 'Новые заявки сохраню до /resume. Завершаю текущую очередь на доступных сайтах.')
    while saved.paused and saved.generation == generation:
        draining = []
        cancelled = []
        for entry in list(saved.entries.values()):
            if entry.id > cutoff or entry.id in saved.deferred:
                continue
            job = _jobs.get(entry.payload['token'])
            key = site_key(entry.payload['url'])
            unavailable = (download_queues.is_site_unavailable(key)
                           or key == 'archiveofourown.org' and download_queues.ao3_retry_at > monotonic())
            if (job is not None and job.waiting_for_site) or (unavailable and (job is None or not job.started)):
                saved.deferred.add(entry.id)
                if job is not None and job.task is not None and not job.task.done():
                    job.task.cancel()
                    cancelled.append(job.owner or job.task)
            else:
                draining.append(entry.id)
        if cancelled:
            await asyncio.gather(*cancelled, return_exceptions=True)
        if saved.generation != generation:
            if not saved.paused and restore_downloads is not None:
                restore_downloads()
            return
        if not any(entry_id in saved.entries for entry_id in draining):
            saved.cutoff = 0
            remaining = sum(entry_id <= cutoff for entry_id in saved.entries)
            await _answer_status_with_retry(message,
                'Очередь на доступных платформах обработана. Можно перезапускать бота.\n'
                f'Оставлено до восстановления сайтов: {remaining}.')
            return
        await asyncio.sleep(1)


@router.message(Command('resume'))
async def on_resume_queue(message: Message, admin_chat_id: int | None, download_queues: DownloadQueuePool,
                          restore_downloads: Callable[[], None] | None = None,
                          keyboard_refresh: KeyboardRefresh | None = None) -> None:
    if not _is_admin(message, admin_chat_id):
        await message.answer('Команда доступна только администратору.')
        return
    saved = download_queues.saved_jobs
    if saved is not None and keyboard_refresh is not None:
        keyboard_refresh.reset()
    if saved is None or not saved.paused:
        await message.answer('Очередь уже работает.' if saved else 'Сохранение очереди недоступно.')
        return
    saved.resume()
    if restore_downloads is not None:
        restore_downloads()
    await message.answer('Загрузки возобновлены.')


@router.message(Command("cancel"))
async def on_cancel(message: Message, admin_chat_id: int | None) -> None:
    if not message.from_user:
        return
    cancelled = clear_search(message) is not None
    if cancelled:
        await message.answer("Поиск отменён.", reply_markup=_main_keyboard_for_message(message, admin_chat_id))
    if clear_follow_input(message) is not None:
        await message.answer("Настройка отслеживания отменена.",
                             reply_markup=_main_keyboard_for_message(message, admin_chat_id))
        cancelled = True
    if clear_profile_input(message) is not None:
        await message.answer('Настройка профиля отменена.', reply_markup=_main_keyboard_for_message(message, admin_chat_id))
        cancelled = True
    if _is_admin(message, admin_chat_id) and message.from_user.id in _broadcast_waiting:
        _broadcast_waiting.discard(message.from_user.id)
        await message.answer("Рассылка отменена.", reply_markup=_main_keyboard_for_message(message, admin_chat_id))
        cancelled = True
    preparing = _chapter_preparing.pop((message.from_user.id, message.chat.id), None)
    if preparing is not None:
        preparing.cancel()
    if _chapter_waiting.pop(message.from_user.id, None) or preparing is not None:
        await message.answer("Выбор глав отменен.", reply_markup=_main_keyboard_for_message(message, admin_chat_id))
        cancelled = True
    pending_support = _support_pending.pop(message.from_user.id, None)
    if pending_support:
        await _clear_support_confirmation(pending_support.confirmation)
    if message.from_user.id in _support_waiting or pending_support:
        _support_waiting.discard(message.from_user.id)
        await message.answer("Сообщение в поддержку отменено.", reply_markup=_main_keyboard_for_message(message, admin_chat_id))
        cancelled = True
    if _is_admin(message, admin_chat_id) and _reply_waiting.pop(message.from_user.id, None) is not None:
        await message.answer("Ответ пользователю отменен.", reply_markup=_main_keyboard_for_message(message, admin_chat_id))
        cancelled = True
    if not cancelled:
        await message.answer("Сейчас нечего отменять.", reply_markup=_main_keyboard_for_message(message, admin_chat_id))


@router.callback_query(F.data == "support:write")
async def on_support_click(callback: CallbackQuery, admin_chat_id: int | None) -> None:
    if not callback.from_user:
        return
    await callback.answer()
    if admin_chat_id is None:
        await callback.message.answer("Поддержка сейчас недоступна.", reply_markup=_main_keyboard())  # type: ignore[union-attr]
        return
    _support_pending.pop(callback.from_user.id, None)
    _support_waiting.add(callback.from_user.id)
    await callback.message.answer(  # type: ignore[union-attr]
        "Напиши сообщение для поддержки следующим сообщением. /cancel — отменить.",
        reply_markup=_cancel_keyboard(),
    )


@router.callback_query(F.data == "settings:section:formats")
async def on_settings_formats_section(callback: CallbackQuery, analytics_store: AnalyticsStore) -> None:
    session = await _settings_session(callback, analytics_store)
    if not session or not callback.message:
        return
    session.view = "formats"
    await callback.message.edit_text(_settings_formats_text(session.draft), reply_markup=_settings_formats_keyboard(session.draft))
    await callback.answer()


@router.callback_query(F.data == "settings:section:cover")
async def on_settings_cover_section(callback: CallbackQuery, analytics_store: AnalyticsStore) -> None:
    session = await _settings_session(callback, analytics_store)
    if not session or not callback.message:
        return
    session.view = "cover"
    await callback.message.edit_text(_settings_cover_text(session.draft), reply_markup=_settings_cover_keyboard(session.draft))
    await callback.answer()


@router.callback_query(F.data.startswith("settings:toggle:"))
async def on_settings_toggle_format(callback: CallbackQuery, analytics_store: AnalyticsStore) -> None:
    session = await _settings_session(callback, analytics_store)
    if not session or not callback.message:
        return
    fmt = (callback.data or "").rsplit(":", 1)[-1]
    if fmt not in ALLOWED_FORMATS:
        await callback.answer("Неизвестный формат", show_alert=True)
        return
    selected = set(session.draft.formats)
    if fmt in selected:
        if len(selected) == 1:
            await callback.answer("Нельзя убрать все форматы.", show_alert=True)
            return
        selected.remove(fmt)
    else:
        selected.add(fmt)
    session.draft = replace(session.draft, formats=normalize_formats(tuple(selected)))
    session.view = "formats"
    await callback.message.edit_text(_settings_formats_text(session.draft), reply_markup=_settings_formats_keyboard(session.draft))
    await callback.answer()


@router.callback_query(F.data == "settings:select_all")
async def on_settings_select_all(callback: CallbackQuery, analytics_store: AnalyticsStore) -> None:
    session = await _settings_session(callback, analytics_store)
    if not session or not callback.message:
        return
    session.draft = replace(session.draft, formats=ALLOWED_FORMATS)
    session.view = "formats"
    await callback.message.edit_text(_settings_formats_text(session.draft), reply_markup=_settings_formats_keyboard(session.draft))
    await callback.answer("Выбраны все форматы")


@router.callback_query(F.data.startswith("settings:cover:"))
async def on_settings_toggle_cover(callback: CallbackQuery, analytics_store: AnalyticsStore) -> None:
    session = await _settings_session(callback, analytics_store)
    if not session or not callback.message:
        return
    enabled = (callback.data or "").rsplit(":", 1)[-1] == "on"
    session.draft = replace(session.draft, cover_enabled=enabled)
    session.view = "cover"
    await callback.message.edit_text(_settings_cover_text(session.draft), reply_markup=_settings_cover_keyboard(session.draft))
    await callback.answer()


@router.callback_query(F.data.startswith('settings:opening:'))
async def on_settings_opening_page(callback: CallbackQuery, analytics_store: AnalyticsStore) -> None:
    session = await _settings_session(callback, analytics_store)
    if not session or not callback.message:
        return
    opening_page = (callback.data or '').rsplit(':', 1)[-1]
    if opening_page not in OPENING_PAGES:
        await callback.answer('Неизвестный порядок страниц.', show_alert=True)
        return
    session.draft = replace(session.draft, opening_page=opening_page)
    session.view = 'cover'
    await callback.message.edit_text(_settings_cover_text(session.draft), reply_markup=_settings_cover_keyboard(session.draft))
    await callback.answer()


@router.callback_query(F.data == "settings:toggle_chapters")
async def on_settings_toggle_chapters(callback: CallbackQuery, analytics_store: AnalyticsStore) -> None:
    session = await _settings_session(callback, analytics_store)
    if not session or not callback.message:
        return
    session.draft = replace(session.draft, chapter_selection_enabled=not session.draft.chapter_selection_enabled)
    await callback.message.edit_text(_settings_menu_text(session.draft), reply_markup=_settings_menu_keyboard(session.draft, profiles=session.profiles_enabled))
    await callback.answer("Настройка обновлена")


@router.callback_query(F.data.startswith("settings:save:"))
async def on_settings_save(callback: CallbackQuery, analytics_store: AnalyticsStore) -> None:
    session = await _settings_session(callback, analytics_store)
    if not session or not callback.from_user or not callback.message:
        return
    await callback.answer("Сохраняю...")
    if not await _save_settings_session(callback.from_user.id, session, analytics_store):
        await callback.message.edit_text(_settings_save_error_text(session.draft), reply_markup=_settings_back_keyboard())
        return
    if session.view == "cover":
        await callback.message.edit_text(
            _settings_cover_text(session.draft, saved=True),
            reply_markup=_settings_cover_keyboard(session.draft),
        )
    elif session.view == "formats":
        await callback.message.edit_text(
            _settings_formats_text(session.draft, saved=True),
            reply_markup=_settings_formats_keyboard(session.draft),
        )
    else:
        await callback.message.edit_text(_settings_menu_text(session.draft, saved=True), reply_markup=_settings_menu_keyboard(session.draft, profiles=session.profiles_enabled))


@router.callback_query(F.data == "settings:back")
async def on_settings_back(callback: CallbackQuery, analytics_store: AnalyticsStore) -> None:
    session = await _settings_session(callback, analytics_store)
    if not session or not callback.message:
        return
    if _settings_changed(session):
        await callback.message.edit_text(_settings_unsaved_text(), reply_markup=_settings_unsaved_keyboard())
        await callback.answer()
        return
    session.view = "menu"
    await callback.message.edit_text(_settings_menu_text(session.draft), reply_markup=_settings_menu_keyboard(session.draft, profiles=session.profiles_enabled))
    await callback.answer()


@router.callback_query(F.data == "settings:exit_save")
async def on_settings_exit_save(callback: CallbackQuery, analytics_store: AnalyticsStore) -> None:
    session = await _settings_session(callback, analytics_store)
    if not session or not callback.from_user or not callback.message:
        return
    await callback.answer("Сохраняю...")
    if not await _save_settings_session(callback.from_user.id, session, analytics_store):
        await callback.message.edit_text(_settings_save_error_text(session.draft), reply_markup=_settings_unsaved_keyboard())
        return
    session.view = "menu"
    await callback.message.edit_text(_settings_menu_text(session.draft, saved=True), reply_markup=_settings_menu_keyboard(session.draft, profiles=session.profiles_enabled))


@router.callback_query(F.data == "settings:exit_discard")
async def on_settings_exit_discard(callback: CallbackQuery, analytics_store: AnalyticsStore) -> None:
    session = await _settings_session(callback, analytics_store)
    if not session or not callback.message:
        return
    session.draft = session.saved
    session.view = "menu"
    await callback.message.edit_text(_settings_menu_text(session.draft, discarded=True), reply_markup=_settings_menu_keyboard(session.draft, profiles=session.profiles_enabled))
    await callback.answer()


@router.callback_query(F.data.startswith("support:reply:"))
async def on_support_reply_click(callback: CallbackQuery, admin_chat_id: int | None) -> None:
    if not _is_admin_callback(callback, admin_chat_id):
        await callback.answer("Недоступно", show_alert=True)
        return
    user_id = int((callback.data or "").rsplit(":", 1)[-1])
    _reply_waiting[callback.from_user.id] = user_id
    await callback.answer()
    await callback.message.answer(  # type: ignore[union-attr]
        "Напиши ответ пользователю следующим сообщением. /cancel — отменить.",
        reply_markup=_cancel_keyboard(),
    )


register_subscription_handlers(router)
router.message.register(start_search, or_f(Command('search'), F.text == SEARCH_BUTTON))


@router.message(F.chat.type == 'private', lambda message: message.from_user and message.from_user.id in _reply_waiting)
async def on_admin_reply(message: Message, admin_chat_id: int | None) -> None:
    if not _is_admin(message, admin_chat_id):
        return
    user_id = _reply_waiting.pop(message.from_user.id)
    text = (message.text or "").strip()
    if not text:
        await message.answer("Нужен текст ответа.")
        return
    await message.bot.send_message(user_id, f"Ответ поддержки:\n\n{escape(text)}", reply_markup=_main_keyboard())
    await message.answer("Ответ отправлен.", reply_markup=_main_keyboard_for_message(message, admin_chat_id))


@router.message(lambda message: message.from_user and message.from_user.id in _support_waiting)
async def on_support_text(message: Message, admin_chat_id: int | None) -> None:
    _support_waiting.discard(message.from_user.id)
    text = (message.text or "").strip()
    if not text:
        await message.answer("Нужен текст сообщения.", reply_markup=_main_keyboard_for_message(message, admin_chat_id))
        return
    if extract_download_url(text):
        confirmation = await message.answer(
            "Вы уверены, что хотите отправить это сообщение в поддержку, "
            "или вы хотели скачать фанфик?",
            reply_markup=_support_confirmation_keyboard(),
        )
        _support_pending[message.from_user.id] = PendingSupportMessage(message, confirmation)
        return
    await _send_support_message(message, admin_chat_id, "Ficbook Downloader", text)


async def _clear_support_confirmation(message: Message) -> None:
    try:
        await message.edit_reply_markup(reply_markup=None)
    except (TelegramBadRequest, TelegramNetworkError, TelegramForbiddenError, TelegramRetryAfter, TelegramServerError):
        logger.warning("Could not clear support confirmation buttons")


async def _delete_support_confirmation(message: Message) -> None:
    try:
        await message.delete()
    except (TelegramBadRequest, TelegramNetworkError, TelegramForbiddenError, TelegramRetryAfter, TelegramServerError):
        logger.warning("Could not delete support confirmation; clearing buttons")
        await _clear_support_confirmation(message)


@router.callback_query(F.data.in_({"support:download", "support:send"}))
async def on_support_decision(
    callback: CallbackQuery,
    ficbook_client: FicbookClient,
    admin_chat_id: int | None,
    alert_bot: Bot | None,
    analytics_store: AnalyticsStore,
    download_queues: DownloadQueuePool,
    premium_queue_user_ids: frozenset[int],
) -> None:
    pending = _support_pending.get(callback.from_user.id)
    if (
        pending is None or callback.message is None
        or callback.message.chat.id != pending.confirmation.chat.id
        or callback.message.message_id != pending.confirmation.message_id
    ):
        await callback.answer("Этот запрос уже обработан или отменён.", show_alert=True)
        return
    # Consume before any await so concurrent clicks cannot repeat the action.
    _support_pending.pop(callback.from_user.id)
    _support_waiting.discard(callback.from_user.id)
    try:
        await callback.answer()
    except (TelegramBadRequest, TelegramNetworkError, TelegramForbiddenError, TelegramRetryAfter, TelegramServerError):
        logger.warning("Could not acknowledge support confirmation")
    await _delete_support_confirmation(pending.confirmation)
    await pending.message.answer(
        "Отправляю сообщение в поддержку." if callback.data == "support:send" else "Готовлю скачивание.",
        reply_markup=_main_keyboard_for_message(pending.message, admin_chat_id),
    )
    if callback.data == "support:send":
        await _send_support_message(pending.message, admin_chat_id, "Ficbook Downloader", (pending.message.text or "").strip())
    else:
        await on_link(
            pending.message,
            ficbook_client=ficbook_client,
            admin_chat_id=admin_chat_id,
            alert_bot=alert_bot,
            analytics_store=analytics_store,
            download_queues=download_queues,
            premium_queue_user_ids=premium_queue_user_ids,
        )


@router.message(F.chat.type == 'private', lambda message: message.from_user and message.from_user.id in _broadcast_waiting)
async def on_broadcast_text(message: Message, admin_chat_id: int | None, user_store: UserStore) -> None:
    if not _is_admin(message, admin_chat_id):
        return
    _broadcast_waiting.discard(message.from_user.id)
    text = (message.text or "").strip()
    if not text:
        await message.answer("Нужен текст для рассылки.", reply_markup=_main_keyboard_for_message(message, admin_chat_id))
        return
    try:
        sent, failed = await _broadcast(message.bot, user_store, text)
    except (UserStoreError, OSError):
        logger.error('Broadcast registry is unreadable; existing data left intact')
        await message.answer('Список получателей недоступен. Рассылка остановлена, файл пользователей не сброшен.',
                             reply_markup=_main_keyboard_for_message(message, admin_chat_id))
        return
    await message.answer(
        f"Рассылка завершена. Отправлено: {sent}. Ошибок: {failed}.",
        reply_markup=_main_keyboard_for_message(message, admin_chat_id),
    )


async def _download_found_work(message, client, admin_id, alert_bot, analytics, queues, priority_ids, *, work):
    original = getattr(work, 'original', '')
    if original:
        job = _jobs.get(original)
        if (not job or job.user_id != message.from_user.id or job.chat_id != message.chat.id
                or job.cancel_requested or site_key(job.key[2]) != 'ranobelib.me'):
            await message.answer('Исходная заявка уже закрыта. Для новой загрузки отправь ссылку на книгу.')
            return False
    settings = await _get_user_download_settings(analytics, message.from_user.id)
    return await _process_download(message, client, admin_id, alert_bot, analytics, queues, work.url, settings.formats,
                            priority_ids, cover_enabled=settings.cover_enabled, opening_page=settings.opening_page,
                            known_title=work.title, original=original)


register_author_watch(router, _download_found_work)
register_follow_handlers(router)
register_reader_profiles(router, on_settings)


@router.message(F.text, ~F.text.startswith('/'), lambda message: message.from_user and (
    message.from_user.id in _chapter_waiting
    or (message.from_user.id, message.chat.id) in _chapter_preparing
) and not ficbook_author_url(extract_download_url(message.text) or ''))
async def on_chapter_selection_text(
    message: Message,
    ficbook_client: FicbookClient,
    admin_chat_id: int | None,
    alert_bot: Bot | None,
    analytics_store: AnalyticsStore,
    download_queues: DownloadQueuePool,
    premium_queue_user_ids: frozenset[int],
) -> None:
    user_id = message.from_user.id
    if (user_id, message.chat.id) in _chapter_preparing:
        await message.answer(_CHAPTERS_LOADING)
        return
    pending = _chapter_waiting.get(user_id)
    if pending is None:
        return
    if pending.chat_id is not None and pending.chat_id != message.chat.id:
        return
    if pending.prompt_message_id is not None and message.message_id <= pending.prompt_message_id:
        await message.answer('Список глав готов. Отправь номера ещё раз или 0 для всех.')
        return
    text = (message.text or "").strip()
    try:
        parsed_chapters = parse_chapter_selection(text, len(pending.preview.chapters))
    except ChapterSelectionError as exc:
        await message.answer(
            f"{escape(str(exc))}\nФормат: 1,2,5-10,17. Для всех глав отправь 0. /cancel — отменить.",
            reply_markup=_cancel_keyboard(),
        )
        return
    chapter_numbers = set(parsed_chapters) if parsed_chapters is not None else None
    _chapter_waiting.pop(message.from_user.id, None)
    await _submit_chapter_selection(message, pending, chapter_numbers, ficbook_client, admin_chat_id, alert_bot,
                                    analytics_store, download_queues, premium_queue_user_ids)


async def _submit_chapter_selection(message, pending, chapter_numbers, ficbook_client, admin_chat_id, alert_bot,
                                    analytics_store, download_queues, premium_queue_user_ids):
    await message.answer(
        "Главы выбраны.",
        reply_markup=_main_keyboard_for_message(message, admin_chat_id),
    )
    await _process_download(
        message,
        ficbook_client,
        admin_chat_id,
        alert_bot,
        analytics_store,
        download_queues,
        pending.url,
        pending.formats,
        premium_queue_user_ids,
        cover_enabled=pending.cover_enabled,
        opening_page=pending.opening_page,
        chapter_numbers=chapter_numbers,
        known_title=pending.preview.title,
    )


@router.callback_query(F.data.startswith('chapters:'))
async def on_chapter_button(callback, ficbook_client, admin_chat_id, alert_bot, analytics_store,
                            download_queues, premium_queue_user_ids):
    parts = callback.data.split(':')
    pending = _chapter_waiting.get(callback.from_user.id)
    if (len(parts) != 4 or pending is None or parts[1] != pending.token
            or not isinstance(callback.message, Message) or callback.message.chat.id != pending.chat_id
            or callback.message.message_id != pending.prompt_message_id or not re.fullmatch(r'[0-9]{1,6}', parts[3])):
        await callback.answer('Этот выбор глав устарел.', show_alert=True)
        return
    action, number = parts[2], int(parts[3])
    chapters = pending.preview.chapters
    if action in {'begin', 'home', 'page', 'start'}:
        if action in {'begin', 'home'}:
            pending.range_start = None
        if action == 'home':
            await callback.answer()
            await _edit_chapter_options(callback.message, _chapter_selection_prompt(pending.preview), _chapter_buttons(pending))
            return
        page = number if action == 'page' else 0
        if action == 'start':
            if number >= len(chapters) or pending.range_start is not None:
                await callback.answer('Выбери диапазон заново.')
                return
            pending.range_start = number
            page = number // CHAPTER_BUTTON_PAGE
        if page * CHAPTER_BUTTON_PAGE >= len(chapters) or page < (pending.range_start or 0) // CHAPTER_BUTTON_PAGE:
            await callback.answer('Страница недоступна.')
            return
        title = ('Выбери первую главу диапазона.' if pending.range_start is None else
                 f'Первая глава — {chapters[pending.range_start].index}. Выбери последнюю главу диапазона.')
        await callback.answer()
        await _edit_chapter_options(callback.message, title, _chapter_buttons(pending, page=page))
        return
    if action == 'all':
        selected = None
    elif action == 'last':
        selected = {chapters[-1].index}
    elif action == 'end' and pending.range_start is not None and pending.range_start <= number < len(chapters):
        selected = {chapter.index for chapter in chapters[pending.range_start:number + 1]}
    else:
        await callback.answer('Выбери диапазон заново.')
        return
    _chapter_waiting.pop(callback.from_user.id, None)
    await callback.answer()
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except (TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError, TelegramRetryAfter, TelegramServerError):
        pass
    message = callback.message.model_copy(update={'from_user': callback.from_user}).as_(callback.bot)
    await _submit_chapter_selection(message, pending, selected, ficbook_client, admin_chat_id, alert_bot,
                                    analytics_store, download_queues, premium_queue_user_ids)


async def _edit_chapter_options(message, text, markup):
    try:
        await message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as error:
        if 'message is not modified' not in error.message.lower():
            raise


@router.message(F.text.regexp(URL_RE.pattern))
async def on_link(
    message: Message,
    ficbook_client: FicbookClient,
    admin_chat_id: int | None,
    alert_bot: Bot | None,
    analytics_store: AnalyticsStore,
    download_queues: DownloadQueuePool,
    premium_queue_user_ids: frozenset[int],
    initial_status: Message | None = None,
    acknowledgement_attempted: bool = False,
) -> None:
    url = extract_download_url(message.text or "")
    if not url:
        await message.answer(
            "Нужна ссылка на Ficbook, Fikbooks, AO3, Wattpad, Hogwartsnet, RanobeLIB, RanobeHub, Ranobe.me, Взахлёб (zahleb.me) или Litnet.",
            reply_markup=_main_keyboard_for_message(message, admin_chat_id),
        )
        return
    if is_ficbook_url_missing_work_id(url):
        await _replace_status_with_notice(message, initial_status, admin_chat_id, MISSING_FICBOOK_ID_TEXT)
        return
    if initial_status is None and not acknowledgement_attempted:
        initial_status = await _acknowledge_link(message)
    if is_google_share_url(url):
        try:
            url = await resolve_share_url(url)
        except ShareLinkError as exc:
            await _replace_status_with_notice(message, initial_status, admin_chat_id, escape(str(exc)))
            return
    author_url = ficbook_author_url(url)
    if author_url and message.from_user:
        await show_author(message, author_url, analytics_store, download_queues)
        if initial_status is not None:
            await _delete_chapter_status(initial_status)
        return
    settings = (
        await _get_user_download_settings(analytics_store, message.from_user.id)
        if message.from_user
        else UserDownloadSettings()
    )

    async def launch(source, chosen, status):
        await _download_link_with_settings(source, ficbook_client, admin_chat_id, alert_bot, analytics_store,
                                           download_queues, premium_queue_user_ids, url, chosen, status)

    if (is_ficbook_collection_url(url) or is_supported_story_url(url)) and await offer_profile(
            message, url, settings, analytics_store, download_queues, initial_status, launch):
        return
    await launch(message, settings, initial_status)


async def _download_link_with_settings(message, ficbook_client, admin_chat_id, alert_bot, analytics_store,
                                       download_queues, premium_queue_user_ids, url, settings, initial_status):
    formats = settings.formats
    cover_enabled = settings.cover_enabled
    opening_page = settings.opening_page
    chapter_selection_enabled = settings.chapter_selection_enabled
    if is_ficbook_collection_url(url):
        await _process_collection(
            message, ficbook_client, admin_chat_id, alert_bot, analytics_store,
            download_queues, url=url, formats=formats,
            premium_queue_user_ids=premium_queue_user_ids, cover_enabled=cover_enabled,
            opening_page=opening_page,
            initial_status=initial_status,
        )
        return
    if chapter_selection_enabled and message.from_user:
        async def preview():
            await _ask_chapter_selection(
                message, ficbook_client, admin_chat_id, alert_bot, url, formats, cover_enabled, download_queues,
                initial_status=initial_status, retry_store=getattr(analytics_store, 'alert_retries', None),
                opening_page=opening_page,
            )
        saved = getattr(download_queues, 'saved_jobs', None)
        if saved is not None and (saved.paused or site_key(url) in {'archiveofourown.org', 'ranobelib.me'}):
            await _run_tracked(message, url, formats, cover_enabled, None, 'preview', initial_status,
                               preview, saved_jobs=saved, opening_page=opening_page)
        else:
            await preview()
        return
    await _process_download(
        message,
        ficbook_client,
        admin_chat_id,
        alert_bot,
        analytics_store,
        download_queues,
        url,
        formats,
        premium_queue_user_ids,
        cover_enabled=cover_enabled,
        opening_page=opening_page,
        initial_status=initial_status,
    )


async def _download_author_batch(message, client, admin_id, alert_bot, analytics, queues, priority_ids, *, work_list):
    settings = await _get_user_download_settings(analytics, message.from_user.id)
    batch = FicbookCollection(work_list.title, work_list.url,
                              tuple(work.url for work in work_list.works[:current_limits().max_collection_works]))
    await _process_collection(message, client, admin_id, alert_bot, analytics, queues, work_list.url, settings.formats,
                              priority_ids, cover_enabled=settings.cover_enabled, opening_page=settings.opening_page,
                              retry_collection=batch)


register_discovery_handlers(router, _download_found_work, _download_author_batch)


@router.message(F.text)
async def on_unmatched_text(message: Message, admin_chat_id: int | None) -> None:
    await message.answer('Пришли ссылку на произведение. Для обращения в поддержку открой /help.',
                         reply_markup=_main_keyboard_for_message(message, admin_chat_id))


async def _ask_chapter_selection(
    message: Message,
    ficbook_client: FicbookClient,
    admin_chat_id: int | None,
    alert_bot: Bot | None,
    url: str,
    formats: tuple[str, ...],
    cover_enabled: bool,
    download_queues: DownloadQueuePool | None = None,
    *,
    initial_status: Message | None = None,
    retry_store: AlertRetryStore | None = None,
    opening_page: str = 'default',
) -> None:
    user = getattr(message, 'from_user', None)
    key = (user.id, message.chat.id) if user else None
    if key in _chapter_preparing:
        await message.answer(_CHAPTERS_LOADING)
        return
    task = asyncio.current_task()
    if key is not None:
        _chapter_preparing[key] = task
        _chapter_waiting.pop(user.id, None)
    try:
        await _prepare_chapter_prompt(message, ficbook_client, admin_chat_id, alert_bot, url, formats,
                                      cover_enabled, download_queues, initial_status, retry_store, opening_page)
    except asyncio.CancelledError:
        if key is None or _chapter_preparing.get(key) is task:
            raise
    finally:
        if key is not None and _chapter_preparing.get(key) is task:
            _chapter_preparing.pop(key, None)


async def _delete_chapter_status(status: Message) -> None:
    try:
        await status.delete()
    except (TelegramBadRequest, TelegramNetworkError, TelegramServerError,
            TelegramForbiddenError, TelegramRetryAfter):
        logger.debug('Could not delete chapter loading status')


async def _prepare_chapter_prompt(
    message: Message, ficbook_client: FicbookClient, admin_chat_id: int | None, alert_bot: Bot | None,
    url: str, formats: tuple[str, ...], cover_enabled: bool, download_queues: DownloadQueuePool | None,
    initial_status: Message | None, retry_store: AlertRetryStore | None, opening_page: str,
) -> None:
    if initial_status is not None:
        await _delete_chapter_status(initial_status)
    loading = _CHAPTERS_LOADING
    if (site_key(url) == 'archiveofourown.org' and download_queues is not None
            and download_queues.ao3_retry_at > monotonic()):
        loading = _queue_status(formats, 1, 0, ao3_rate_limited=True)
    try:
        status = await _answer_status_with_retry(message,
            loading,
            reply_markup=_cancel_keyboard(),
        )
    except (FicbookError, TelegramDeliveryError, TelegramForbiddenError):
        logger.warning('Telegram preview status could not be created; preview not started')
        return
    progress = ProgressMessage(status)
    try:
        queues = download_queues or DownloadQueuePool()
        alternative = (message, url) if site_key(url) == 'ranobelib.me' else None
        if alternative and queues.ranobelib_retry_at > monotonic():
            from src.bot.discovery import offer_hub
            await offer_hub(*alternative)
            alternative = None
        cycle = queues.rounds.get(site_key(url))
        async def preview_job():
            job = current_job.get()
            if job is not None:
                job.started = True
            while True:
                if site_key(url) == 'archiveofourown.org' and queues.is_site_unavailable('archiveofourown.org'):
                    await _site_wait(_wait_for_ao3_recovery(queues, progress, formats))
                try:
                    async def fetch_preview():
                        return await run_worker(ficbook_client.preview, url, progress.from_thread)
                    if site_key(url) == 'archiveofourown.org':
                        return await _run_site_request(queues, fetch_preview, progress, formats, ao3=True, cyclic=True,
                                                       notify=(alert_bot or message.bot, admin_chat_id))
                    if site_key(url) == 'ranobelib.me':
                        return await _run_site_request(queues, fetch_preview, progress, formats, ao3=False, cyclic=True,
                                                       alternative=alternative,
                                                       notify=(alert_bot or message.bot, admin_chat_id))
                    return await fetch_preview()
                except AO3SiteUnavailableError:
                    queues.mark_site_unavailable('archiveofourown.org')
                    await _site_wait(_wait_for_ao3_recovery(queues, progress, formats))
        job = current_job.get()
        key = job.saved.id if job and job.saved else id(progress)
        if cycle:
            cycle.register(key)
        try:
            while True:
                if cycle and key in cycle.failed:
                    await _site_wait(cycle.wait(key, (alert_bot or message.bot, admin_chat_id)))
                try:
                    preview = await queues.run_preview(
                        preview_job, user_id=message.from_user.id if message.from_user else None)
                    break
                except _RetryWork:
                    cycle.complete(key, retry=True)
                    if job:
                        job.started = False
        finally:
            if cycle:
                _leave_round(cycle, key, job)
    except asyncio.CancelledError:
        await progress.close()
        await _delete_chapter_status(status)
        raise
    except (ResourceLimitError, QueueFullError) as exc:
        await _replace_status_with_notice(message, status, admin_chat_id, _resource_error_text(exc))
        return
    except FicbookSiteUnavailableError:
        await _replace_status_with_error(
            message,
            status,
            admin_chat_id,
            "Ficbook сейчас не работает, поэтому список глав получить не удалось.",
            admin_notified=False,
            support=False,
        )
        return
    except FicbookPaidContentError as exc:
        await _replace_status_with_notice(message, status, admin_chat_id, _user_error_message(exc))
        return
    except FicbookNotFoundError as exc:
        await _replace_status_with_error(
            message,
            status,
            admin_chat_id,
            _user_error_message(exc),
            admin_notified=False,
            support=False,
        )
        return
    except FicbookError as exc:
        await _notify_admin(message, admin_chat_id, alert_bot, url, exc, expected=True,
                            retry_store=retry_store, formats=formats, cover_enabled=cover_enabled, opening_page=opening_page)
        await _replace_status_with_error(
            message,
            status,
            admin_chat_id,
            _user_error_message(exc),
        )
        return
    except Exception as exc:
        logger.exception("Unexpected error while previewing Ficbook chapters")
        await _notify_admin(message, admin_chat_id, alert_bot, url, exc, expected=False,
                            retry_store=retry_store, formats=formats, cover_enabled=cover_enabled, opening_page=opening_page)
        await _replace_status_with_error(message, status, admin_chat_id, _developer_error_text())
        return
    finally:
        await progress.close()
    if not preview.chapters:
        await _replace_status_with_error(message, status, admin_chat_id, "Не удалось получить список глав.")
        return
    await _delete_chapter_status(status)
    pending = PendingChapterSelection(preview.source_url, formats, cover_enabled, preview, opening_page, message.chat.id)
    try:
        prompt = await _answer_status_with_retry(
            message, _chapter_selection_prompt(preview), reply_markup=_chapter_buttons(pending),
        )
    except (FicbookError, TelegramDeliveryError, TelegramForbiddenError, TelegramBadRequest):
        logger.warning('Telegram chapter selection prompt could not be sent')
        return
    pending.prompt_message_id = getattr(prompt, 'message_id', None)
    _chapter_waiting[message.from_user.id] = pending


def _job_markup() -> dict[str, Any]:
    job = current_job.get()
    if job is None:
        return {}
    label = 'Остановить сборник' if job.kind == 'collection' else 'Отменить загрузку'
    return {'reply_markup': InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=label, callback_data=f'download:cancel:{job.token}'),
    ]])}


async def _run_tracked(
    message: Message, url: str, formats: tuple[str, ...], cover_enabled: bool,
    chapter_numbers: set[int] | None, kind: str, initial_status: Message | None,
    operation: Callable[[], Awaitable[bool | None]],
    *, redelivery: Redelivery | None = None, saved_jobs: DownloadJobs | None = None,
    retry_collection: FicbookCollection | None = None,
    opening_page: str = 'default',
    collection_retry_token: str | None = None,
    original: str = '',
) -> bool | None:
    user_id = message.from_user.id if message.from_user else message.chat.id
    key = download_key(user_id, message.chat.id, url, formats, cover_enabled, chapter_numbers, opening_page)
    parent = current_job.get()
    restored = restoring_job.get() if parent is None else None
    entry = saved_jobs.entries.get(restored) if saved_jobs is not None and restored is not None else None
    if restored is not None and entry is None:
        return None
    saved_key = json.dumps(key)
    if saved_jobs is not None and parent is None and entry is None and any(
            item.payload.get('key') == saved_key for item in saved_jobs.entries.values()):
        text = 'Эта работа уже скачивается или ожидает очереди.'
        if redelivery is not None:
            redelivery.failure = text
        else:
            await _replace_status_with_notice(message, initial_status, None, text)
        return None
    try:
        job, created = _jobs.reserve(key, user_id, message.chat.id, kind,
                                     token=entry.payload['token'] if entry else None,
                                     admin_retry=bool(entry and entry.payload.get('alert')))
    except OverflowError:
        if redelivery is not None:
            redelivery.failure = 'Очередь загрузок заполнена. Повтори попытку позже.'
        else:
            await _replace_status_with_notice(message, initial_status, None, 'Сейчас очередь заполнена. Попробуй позже.')
        return None
    if not created:
        if redelivery is not None:
            redelivery.failure = 'Эта работа уже скачивается или ожидает очереди.'
        else:
            await _replace_status_with_notice(
                message, initial_status, None, 'Эта работа уже скачивается или ожидает очереди.\n' + job.text,
            )
        parent = current_job.get()
        if kind == 'work' and parent is not None and parent.kind == 'collection' and job.task is not None:
            try:
                return await asyncio.shield(job.task)
            except asyncio.CancelledError:
                if not asyncio.current_task().cancelling() and job.cancel_requested:
                    return None
                raise
        return None

    job.parent = parent
    job.owner = asyncio.current_task()
    if saved_jobs is not None and parent is None and entry is None:
        payload = dict(token=job.token, key=saved_key, kind=kind, url=normalize_collection_url(url) if is_ficbook_collection_url(url)
                       else normalize_url(url), formats=list(formats), cover_enabled=cover_enabled, opening_page=opening_page,
                       chapters=sorted(chapter_numbers) if chapter_numbers is not None else None,
                       message=message.model_dump(mode='json', exclude_none=True, include={
                           'message_id': True, 'date': True, 'message_thread_id': True, 'is_topic_message': True,
                           'chat': {'id', 'type'}, 'from_user': {'id', 'is_bot', 'first_name', 'last_name', 'username'},
                       }))
        if original:
            payload['alternative_for'] = original
        if retry_collection is not None:
            payload['collection'] = {'title': retry_collection.title, 'urls': retry_collection.urls}
        if redelivery is not None:
            payload['alert'] = redelivery.alert
        try:
            entry = (saved_jobs.add(payload, retry_token=collection_retry_token) if collection_retry_token
                     else saved_jobs.add(payload))
        except CollectionRetryExpired:
            _jobs.release(job)
            await _replace_status_with_notice(message, initial_status, None, 'Повтор уже запущен или срок кнопки истёк.')
            return None
        except (OverflowError, sqlite3.Error) as error:
            _jobs.release(job)
            full = isinstance(error, OverflowError)
            if not full:
                logger.error('Could not persist download job: %s', type(error).__name__)
            text = ('Сейчас очередь заполнена. Попробуй позже.' if full else
                    'Не удалось сохранить заявку. Отправь ссылку ещё раз позже.')
            if redelivery is not None:
                redelivery.failure = text
            else:
                await _replace_status_with_notice(message, initial_status, None, text)
            return None
    job.saved = entry

    async def execute():
        context = current_job.set(job)
        try:
            if entry and kind == 'collection':
                async with saved_jobs.collection_slot(user_id):
                    job.started = True
                    return await operation()
            return await operation()
        finally:
            current_job.reset(context)

    if entry is not None and saved_jobs.paused and (entry.id > saved_jobs.cutoff or entry.id in saved_jobs.deferred):
        _jobs.release(job)
        context = current_job.set(job)
        try:
            if redelivery is not None:
                redelivery.deferred = True
            else:
                text = 'Бот на техническом обслуживании. Ваша работа добавлена в очередь и скачается после возобновления.'
                if initial_status is not None:
                    try:
                        await deliver(initial_status, lambda: initial_status.edit_text(text, **_job_markup()))
                    except (TelegramBadRequest, TelegramNetworkError, TelegramServerError, TelegramRetryAfter,
                            TelegramDeliveryError):
                        await _optional_status(message, text)
                else:
                    await _optional_status(message, text)
            return None
        finally:
            current_job.reset(context)

    job.task = asyncio.create_task(execute())
    try:
        result = await job.task
        original = entry.payload.get('alternative_for', original) if entry else original
        if result is True and original and site_key(url) in {'ranobe.me', 'ranobehub.org'}:
            source = _jobs.get(original)
            if source and site_key(source.key[2]) == 'ranobelib.me':
                if _jobs.cancel(original, user_id, message.chat.id):
                    source.replaced_by_alternative = True
                    if saved_jobs and source.saved:
                        saved_jobs.finish(source.saved)
            elif not source and saved_jobs:
                for pending in list(saved_jobs.entries.values()):
                    data = pending.payload
                    if (data['token'] == original and site_key(data['url']) == 'ranobelib.me'
                            and data['message']['chat']['id'] == message.chat.id
                            and data['message']['from_user']['id'] == user_id):
                        saved_jobs.finish(pending)
                        break
        if entry is not None and not (redelivery and redelivery.alert and redelivery.alert.get('queued')):
            if not entry.payload.get('follow'):
                saved_jobs.finish(entry)
            elif result is not False or not entry.checkpoint.get('sent_formats'):
                saved_jobs.finish(entry, delivered=result is True)
        return result
    except asyncio.CancelledError:
        if not job.cancel_requested:
            raise
        if entry is not None:
            saved_jobs.finish(entry)
        text = ('Сборник остановлен.\n' + job.text if kind == 'collection' else 'Загрузка отменена.')
        if job.replaced_by_alternative:
            text = 'Книга отправлена с другой площадки. Заявка RanobeLIB снята с очереди.'
        if redelivery is not None:
            redelivery.failure = 'Повторная загрузка отменена.'
        else:
            await message.answer(text)
        return None
    finally:
        _jobs.release(job)


@router.callback_query(F.data.startswith('download:cancel:'))
async def on_cancel_download(callback: CallbackQuery, download_queues: DownloadQueuePool | None = None) -> None:
    if callback.message is None or not isinstance(callback.message, Message):
        await callback.answer('Сообщение недоступно.', show_alert=True)
        return
    token = (callback.data or '').removeprefix('download:cancel:')
    result = _cancel_owned_job(download_queues, token, callback.from_user.id, callback.message.chat.id)
    if result is None:
        await callback.answer('Задача уже завершена или недоступна.', show_alert=True)
        return
    await callback.answer(result)


def _cancel_owned_job(download_queues, token, user_id, chat_id):
    saved = download_queues.saved_jobs if download_queues is not None else None
    job = _jobs.get(token)
    if saved is not None:
        if (job is not None and job.saved is not None and job.user_id == user_id
                and job.chat_id == chat_id and job.cancel_allowed
                and job.task is not None and not job.task.done()):
            saved.finish(job.saved)
        elif job is None:
            for entry in saved.entries.values():
                sender = entry.payload['message'].get('from_user') or {}
                chat = entry.payload['message']['chat']
                if entry.payload['token'] == token and chat['id'] == chat_id and sender.get('id', chat_id) == user_id:
                    saved.finish(entry)
                    cycle = download_queues.rounds.get(site_key(entry.payload['url']))
                    if cycle:
                        cycle.complete(entry.id)
                    return 'Загрузка отменена.'
    if _jobs.cancel(token, user_id, chat_id):
        return 'Отмена запрошена. Текущий запрос может завершиться по таймауту.'
    return None


def _my_queue_page(queues, user_id, chat_id, page):
    saved = queues.saved_jobs
    entries = {}
    if saved is not None:
        for entry in saved.entries.values():
            payload = entry.payload
            sender = payload['message'].get('from_user') or {}
            if payload['message']['chat']['id'] == chat_id and sender.get('id', chat_id) == user_id:
                entries[payload['token']] = (payload['url'], payload['kind'], entry)
    for job in _jobs.for_chat(user_id, chat_id):
        entries.setdefault(job.token, (job.key[2], job.kind, job.saved))
    chunk = 6
    page = min(page, max(0, (len(entries) - 1) // chunk))
    start = page * chunk
    lines = [f'<b>Моя очередь</b> · {len(entries)}']
    rows = []
    for number, (token, (url, kind, entry)) in enumerate(list(entries.items())[start:start + chunk], start + 1):
        job = _jobs.get(token)
        key = site_key(url)
        deferred = saved is not None and entry is not None and (
            entry.id in saved.deferred or saved.paused and entry.id > saved.cutoff)
        if deferred:
            state = 'Пауза бота'
        elif job is not None and job.phase == 'upload':
            state = 'Отправка в Telegram'
        elif job is not None and job.phase == 'convert':
            state = 'Создание файлов'
        elif key == 'ranobelib.me' and queues.ranobelib_retry_at > monotonic():
            delay = max(1, ceil((queues.ranobelib_retry_at - monotonic()) / 60))
            reason = 'Сбой API' if queues.ranobelib_api_down else 'Доступ ограничен'
            state = f'{reason}, повтор примерно через {delay} мин'
        elif queues.is_site_unavailable(key):
            state = 'Ждёт восстановления площадки'
        elif key == 'archiveofourown.org' and queues.ao3_retry_at > monotonic():
            delay = max(1, ceil((queues.ao3_retry_at - monotonic()) / 60))
            state = f'Ждёт снятия ограничения AO3, повтор примерно через {delay} мин'
        elif job is not None and job.waiting_for_site:
            state = 'Ждёт ответа площадки'
        elif job is not None and job.started:
            state = 'Выполняется'
        else:
            state = 'В очереди'
        label = {'collection': 'Сборник', 'preview': 'Список глав'}.get(kind, 'Работа')
        identifier = urlsplit(url).path.rstrip('/').rsplit('/', 1)[-1]
        title = (job.title if job else '') or f'{label} · {site_display_name(url)} · {identifier}'
        lines.append(f'{number}. <a href="{escape(url, quote=True)}">{escape(shorten_label(title, 95))}</a> — {state}.')
        if job is None or job.cancel_allowed:
            rows.append([InlineKeyboardButton(text=f'Отменить №{number}', callback_data=f'myqueue:{page}:{token}')])
    if not entries:
        lines.append('Сейчас загрузок нет.')
    nav = [InlineKeyboardButton(text='Обновить', callback_data=f'myqueue:{page}')]
    if page:
        nav.insert(0, InlineKeyboardButton(text=PREVIOUS_PAGE, callback_data=f'myqueue:{page - 1}'))
    if start + chunk < len(entries):
        nav.append(InlineKeyboardButton(text=NEXT_PAGE, callback_data=f'myqueue:{page + 1}'))
    rows.append(nav)
    return '\n'.join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data.startswith('myqueue:'), F.message.chat.type == 'private')
async def on_my_queue_action(callback, download_queues):
    _, page, *tokens = callback.data.split(':')
    if (not isinstance(callback.message, Message) or callback.from_user.id != callback.message.chat.id
            or len(tokens) > 1 or not re.fullmatch(r'[0-9]{1,6}', page)):
        await callback.answer('Недоступно.', show_alert=True)
        return
    user_id = callback.from_user.id
    text = (_cancel_owned_job(download_queues, tokens[0], user_id, user_id) or 'Загрузка уже завершена.') if tokens else None
    await callback.answer(text)
    page_text, markup = _my_queue_page(download_queues, user_id, user_id, int(page))
    try:
        await callback.message.edit_text(page_text, reply_markup=markup, link_preview_options=LinkPreviewOptions(is_disabled=True))
    except TelegramBadRequest as error:
        if 'message is not modified' not in error.message.lower():
            raise


def _collection_retry(callback, download_queues, token):
    if not isinstance(callback.message, Message):
        return None
    user_id, chat_id = callback.from_user.id, callback.message.chat.id
    saved = getattr(download_queues, 'saved_jobs', None)
    if saved is not None:
        item = saved.library.retry(token, user_id, chat_id)
        if item is None:
            return None
        source = callback.message.model_copy(update={'from_user': callback.from_user}).as_(callback.bot)
        return FailedCollection(source, FicbookCollection(item['title'], item['url'], tuple(item['urls'])),
                                tuple(item['formats']), item['cover_enabled'], user_id, chat_id,
                                item['opening_page'], item['summary'])
    item = _failed_collections.get(token)
    return item if item and item.user_id == user_id and item.chat_id == chat_id else None


def _collection_retry_page(summary, urls, token, page=0):
    start = page * 8
    links = [f'{i}. <a href="{escape(url, quote=True)}">Работа {escape(url.rstrip("/").rsplit("/", 1)[-1])}</a>'
             for i, url in enumerate(urls[start:start + 8], start + 1)]
    rows = [[InlineKeyboardButton(text='Повторить пропущенные', callback_data=f'collection:retry:{token}')]]
    arrows = []
    if page:
        arrows.append(InlineKeyboardButton(text=PREVIOUS_PAGE, callback_data=f'collection:failed:{token}:{page - 1}'))
    if start + 8 < len(urls):
        arrows.append(InlineKeyboardButton(text=NEXT_PAGE, callback_data=f'collection:failed:{token}:{page + 1}'))
    if arrows:
        rows.append(arrows)
    return summary + '\n\nНе скачались\n' + '\n'.join(links), InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data.startswith('collection:failed:'))
async def on_collection_failures(callback: CallbackQuery, download_queues: DownloadQueuePool) -> None:
    token, sep, page = (callback.data or '').removeprefix('collection:failed:').partition(':')
    item = _collection_retry(callback, download_queues, token)
    if not item or not sep or not re.fullmatch(r'[0-9]{1,4}', page) or int(page) * 8 >= len(item.collection.urls):
        await callback.answer('Список уже недоступен.', show_alert=True)
        return
    await callback.answer()
    text, markup = _collection_retry_page(item.summary, item.collection.urls, token, int(page))
    await callback.message.edit_text(text, reply_markup=markup, link_preview_options=LinkPreviewOptions(is_disabled=True))


@router.callback_query(F.data.startswith('collection:retry:'))
async def on_retry_collection(
    callback: CallbackQuery, ficbook_client: FicbookClient, admin_chat_id: int | None,
    alert_bot: Bot | None, analytics_store: AnalyticsStore, download_queues: DownloadQueuePool,
    premium_queue_user_ids: frozenset[int],
) -> None:
    token = (callback.data or '').removeprefix('collection:retry:')
    pending = _collection_retry(callback, download_queues, token)
    if pending is None:
        await callback.answer('Повтор недоступен или срок действия кнопки истёк.', show_alert=True)
        return
    if pending.user_id in _collection_users:
        await callback.answer('Сначала дождись завершения текущего сборника.', show_alert=True)
        return
    # Consume before the first await: repeated presses must not start another batch.
    durable = getattr(download_queues, 'saved_jobs', None) is not None
    if not durable:
        _failed_collections.pop(token, None)
    try:
        await callback.answer('Повторяю только неудачные работы.')
    except (TelegramNetworkError, TelegramServerError, TelegramRetryAfter):
        if not durable:
            _failed_collections[token] = pending
        raise
    await _process_collection(
        pending.message, ficbook_client, admin_chat_id, alert_bot, analytics_store, download_queues,
        pending.collection.source_url, pending.formats, premium_queue_user_ids,
        cover_enabled=pending.cover_enabled, retry_collection=pending.collection, opening_page=pending.opening_page,
        collection_retry_token=token if durable else None,
    )


async def _process_collection(
    message: Message, ficbook_client: FicbookClient, admin_chat_id: int | None, alert_bot: Bot | None,
    analytics_store: AnalyticsStore, download_queues: DownloadQueuePool, url: str,
    formats: tuple[str, ...], premium_queue_user_ids: frozenset[int], *, cover_enabled: bool = True,
    initial_status: Message | None = None, retry_collection: FicbookCollection | None = None,
    opening_page: str = 'default',
    collection_retry_token: str | None = None,
) -> None:
    await _run_tracked(
        message, url, formats, cover_enabled, None, 'collection', initial_status,
        lambda: _process_collection_impl(
            message, ficbook_client, admin_chat_id, alert_bot, analytics_store, download_queues,
            url, formats, premium_queue_user_ids, cover_enabled=cover_enabled,
            initial_status=initial_status, retry_collection=retry_collection,
            opening_page=opening_page,
        ), saved_jobs=getattr(download_queues, 'saved_jobs', None), retry_collection=retry_collection,
        opening_page=opening_page,
        collection_retry_token=collection_retry_token,
    )


async def _process_collection_impl(
    message: Message,
    ficbook_client: FicbookClient,
    admin_chat_id: int | None,
    alert_bot: Bot | None,
    analytics_store: AnalyticsStore,
    download_queues: DownloadQueuePool,
    url: str,
    formats: tuple[str, ...],
    premium_queue_user_ids: frozenset[int],
    *,
    cover_enabled: bool = True,
    initial_status: Message | None = None,
    retry_collection: FicbookCollection | None = None,
    opening_page: str = 'default',
) -> None:
    user_id = message.from_user.id if message.from_user else message.chat.id
    if user_id in _collection_users:
        await _replace_status_with_notice(
            message, initial_status, admin_chat_id, 'У тебя уже скачивается сборник. Дождись его завершения.',
        )
        return
    if len(_collection_users) >= current_limits().max_collection_batches:
        await _replace_status_with_notice(
            message, initial_status, admin_chat_id, 'Сейчас очередь сборников заполнена. Попробуй позже.',
        )
        return
    _collection_users.add(user_id)
    job = current_job.get()
    entry = job.saved if job else None
    saved = getattr(download_queues, 'saved_jobs', None)
    checkpoint = entry.checkpoint if entry else {}
    status = initial_status
    progress = None
    try:
        if status is None:
            status = await _answer_status_with_retry(message, 'Получаю список фанфиков из сборника...')
        progress = ProgressMessage(status, min_interval=5.0)
        await progress.set('Получаю список фанфиков из сборника...', force=True)

        def report_discovery(text: str) -> None:
            # Do not let a quick next page overwrite an unread milestone.
            future = progress.from_thread(text, force=True)
            try:
                future.result(timeout=10)
            except Exception:
                future.cancel()
                logger.warning('Could not deliver collection discovery progress')

        if 'collection_urls' in checkpoint:
            collection = FicbookCollection(checkpoint['collection_title'], url, tuple(checkpoint['collection_urls']))
        else:
            if saved is not None and saved.paused and download_queues.is_site_unavailable('ficbook.net'):
                await _site_wait(_wait_for_ficbook_recovery(ficbook_client, download_queues, progress, formats))
            collection = retry_collection or await download_queues.run_preview(
                lambda: run_worker(ficbook_client.collection, url, report_discovery), user_id=user_id,
            )
            if entry is not None:
                saved.save(entry, collection_urls=collection.urls, collection_title=collection.title)
        total = len(collection.urls)
        if not total:
            await progress.close()
            await _replace_status_with_notice(message, status, admin_chat_id, 'Этот сборник пуст.')
            return
        processed = checkpoint.get('processed', 0)
        sent = checkpoint.get('sent', 0)
        cancelled = checkpoint.get('cancelled', 0)
        failed = list(checkpoint.get('failed', []))
        title = escape(collection.title)
        await progress.set(f'Сборник: {title}\nОбработано {processed} из {total}.\nОтправлено: {sent}.', force=True)
        for index, work_url in enumerate(collection.urls[processed:], processed + 1):
            success = await _process_download(
                message, ficbook_client, admin_chat_id, alert_bot, analytics_store,
                download_queues, work_url, formats, premium_queue_user_ids,
                cover_enabled=cover_enabled, raise_forbidden=True, opening_page=opening_page,
            )
            if success is None:
                cancelled += 1
            elif success:
                sent += 1
            else:
                failed.append(work_url)
            if entry is not None:
                saved.save(entry, processed=index, sent=sent, cancelled=cancelled, failed=failed, sent_formats=[])
            await progress.set(
                f'Сборник: {title}\nОбработано {index} из {total}.\nОтправлено: {sent}.', force=True,
            )
        await progress.close()
        summary = (f'Сборник: {title}\nОбработано {total} из {total}.\nОтправлено: {sent}.'
                   f'\nНе удалось: {len(failed)}.\nОтменено: {cancelled}.')
        job = current_job.get()
        if job is not None:
            job.cancel_allowed = False
        if failed:
            token = job.token if saved is not None and job is not None else token_urlsafe(9)
            if saved is not None:
                saved.library.save_retry(token, user_id, message.chat.id, {
                    'title': collection.title, 'url': url, 'urls': failed, 'formats': formats,
                    'cover_enabled': cover_enabled, 'opening_page': opening_page, 'summary': summary,
                }, 30)
            else:
                _failed_collections[token] = FailedCollection(
                    message, FicbookCollection(collection.title, url, tuple(failed)), formats,
                    cover_enabled, user_id, message.chat.id, opening_page, summary,
                )
            try:
                await status.delete()
            except (TelegramBadRequest, TelegramNetworkError, TelegramServerError, TelegramRetryAfter):
                logger.debug('Could not remove completed collection status')
            text, markup = _collection_retry_page(summary, failed, token)
            await message.answer(text, reply_markup=markup)
        else:
            await _replace_status_with_notice(message, status, admin_chat_id, summary)
    except asyncio.CancelledError:
        if progress is not None:
            await progress.close()
        if status is not None:
            try:
                await status.delete()
            except (TelegramBadRequest, TelegramNetworkError, TelegramServerError, TelegramRetryAfter,
                    TelegramForbiddenError):
                logger.debug('Could not remove cancelled collection status')
        raise
    except TelegramForbiddenError:
        logger.info('Collection download stopped because Telegram access was revoked')
    except (CollectionError, ResourceLimitError, QueueFullError, FicbookError, TelegramDeliveryError) as exc:
        if progress is not None:
            await progress.close()
        await _replace_status_with_notice(message, status, admin_chat_id, _resource_error_text(exc))
    except sqlite3.Error:
        logger.exception('Could not checkpoint collection; leaving it in the saved queue')
        raise
    except Exception as exc:
        logger.exception('Unexpected error while processing Ficbook collection')
        await _notify_admin(message, admin_chat_id, alert_bot, url, exc, expected=False,
                            retry_store=getattr(analytics_store, 'alert_retries', None), formats=formats,
                            cover_enabled=cover_enabled, opening_page=opening_page)
        await _replace_status_with_error(message, status, admin_chat_id, _developer_error_text())
    finally:
        if progress is not None:
            await progress.close()
        _collection_users.discard(user_id)


async def _process_download(
    message: Message, ficbook_client: FicbookClient, admin_chat_id: int | None, alert_bot: Bot | None,
    analytics_store: AnalyticsStore, download_queues: DownloadQueuePool, url: str,
    formats: tuple[str, ...], premium_queue_user_ids: frozenset[int], *, cover_enabled: bool = True,
    chapter_numbers: set[int] | None = None, raise_forbidden: bool = False,
    initial_status: Message | None = None,
    known_title: str = '',
    original: str = '',
    redelivery: Redelivery | None = None,
    opening_page: str = 'default',
) -> bool | None:
    return await _run_tracked(
        message, url, formats, cover_enabled, chapter_numbers, 'work', initial_status,
        lambda: _process_download_impl(
            message, ficbook_client, admin_chat_id, alert_bot, analytics_store, download_queues,
            url, formats, premium_queue_user_ids, cover_enabled=cover_enabled, chapter_numbers=chapter_numbers,
            raise_forbidden=raise_forbidden, initial_status=initial_status, known_title=known_title,
            redelivery=redelivery, opening_page=opening_page,
        ),
        redelivery=redelivery,
        saved_jobs=getattr(download_queues, 'saved_jobs', None),
        original=original,
        opening_page=opening_page,
    )


_batch_tasks: dict[tuple[int, int], asyncio.Task] = {}


async def _batch_status(message, key):
    user_id, chat_id = key
    status = None
    previous = ''
    try:
        while True:
            pending = _jobs.for_chat(user_id, chat_id)
            if not pending and status is None:
                return
            uploading = sum(job.phase == 'upload' for job in pending)
            processing = sum(job.started and not job.waiting_for_site for job in pending) - uploading
            text = (f'📚 Массовая загрузка · осталось {len(pending)}\n'
                    f'В очереди {len(pending) - processing - uploading} · обрабатываю {processing} · '
                    f'отправляю {uploading}\nПодробнее в /myqueue' if pending else
                    'Массовая загрузка завершена. В очереди больше нет работ.')
            try:
                if status is None:
                    status = await deliver(message, lambda: message.answer(text), optional=True)
                elif text != previous:
                    await deliver(message, lambda: status.edit_text(text), optional=bool(pending))
                previous = text
            except (DeliveryDeferred, TelegramRetryAfter, TelegramNetworkError, TelegramServerError,
                    TelegramDeliveryError):
                pass
            except (TelegramBadRequest, TelegramForbiddenError):
                return
            if not pending:
                return
            await asyncio.sleep(15)
    finally:
        _batch_tasks.pop(key, None)


def _group_progress(message, job):
    if job is None or job.parent is not None or job.kind != 'work':
        return False
    key = job.user_id, job.chat_id
    if key not in _batch_tasks:
        if len(_jobs.for_chat(*key)) < 3:
            return False
        _batch_tasks[key] = asyncio.create_task(_batch_status(message, key))
    return True


async def _process_download_impl(
    message: Message,
    ficbook_client: FicbookClient,
    admin_chat_id: int | None,
    alert_bot: Bot | None,
    analytics_store: AnalyticsStore,
    download_queues: DownloadQueuePool,
    url: str,
    formats: tuple[str, ...],
    premium_queue_user_ids: frozenset[int],
    *,
    cover_enabled: bool = True,
    chapter_numbers: set[int] | None = None,
    raise_forbidden: bool = False,
    initial_status: Message | None = None,
    known_title: str = '',
    redelivery: Redelivery | None = None,
    opening_page: str = 'default',
) -> bool | None:
    job = current_job.get()
    root_job = (job.parent or job) if job else None
    entry = root_job.saved if root_job else None
    saved = getattr(download_queues, 'saved_jobs', None)
    follow = entry.payload.get('follow') if entry else None
    sent_formats = set(entry.checkpoint.get('sent_formats', ())) if entry else set()
    if redelivery is None and set(formats) <= sent_formats:
        return True
    priority = _is_priority_download_user(message, premium_queue_user_ids)
    if not priority and message.from_user:
        try:
            priority = await has_subscription(analytics_store, message.from_user.id)
        except Exception:
            logger.warning('Could not look up download priority', exc_info=True)
    assignment = download_queues.assign(url)
    status: Message | None = initial_status if redelivery is None else None
    grouped = redelivery is None and initial_status is None and _group_progress(message, job)
    progress = ProgressMessage(status, min_interval=5.0)
    progress_state = DownloadProgressState(source_url=url)
    progress_state.set_title(known_title)
    if job is not None:
        job.title = known_title
    download_id = None
    delivered = False

    async def ensure_follow_is_active() -> None:
        if follow:
            user_id = message.from_user.id
            subscribed = await has_subscription(analytics_store, user_id)
            row = saved.library.follow(follow['id'], user_id)
            if not subscribed or row is None or row['paused']:
                raise FollowDeliveryPaused

    async def report_failure(text: str, *, as_error: bool = False, admin_notified: bool = True,
                             support: bool = True, error: Exception | None = None) -> None:
        if redelivery is not None:
            redelivery.failure = text
            redelivery.error = error
        elif as_error:
            await _replace_status_with_error(message, status, admin_chat_id, text,
                                            admin_notified=admin_notified, support=support)
        else:
            await _replace_status_with_notice(message, status, admin_chat_id, text)

    shared = None
    cycle = download_queues.rounds.get(assignment.key)
    round_key = entry.id if entry and job is root_job else id(progress_state)
    fresh = cycle is not None and restoring_job.get() is None
    if cycle:
        cycle.register(round_key)
    try:
        if assignment.key == 'archiveofourown.org' and isinstance(ficbook_client, FicbookClient):
            accounts = ficbook_client.site_accounts.get(assignment.key, ())
            # Never share a signed-in result across Telegram users or rotating accounts.
            if len(accounts) <= 1:
                scope = ((message.chat.id, message.from_user.id if message.from_user else id(message))
                         if any(a.login or a.password for a in accounts) else None)
                share_key = (id(ficbook_client), scope, normalize_url(url),
                             None if chapter_numbers is None else frozenset(chapter_numbers))
                shared = download_queues.join_work(share_key)
        download_id = await _start_download(analytics_store, message, url)
        attempted_slots: set[int] = set()
        round_notify = (alert_bot or message.bot, admin_chat_id)
        alternative = ((message, url) if assignment.key == 'ranobelib.me'
                       and not (redelivery or follow) else None)
        if alternative and download_queues.ranobelib_retry_at > monotonic():
            from src.bot.discovery import offer_hub
            await offer_hub(*alternative)
            alternative = None
        failover = False
        while True:
            if cycle and round_key in cycle.failed:
                fresh = False
                await _site_wait(cycle.wait(round_key, round_notify))
            current = assignment
            if current.ficbook_slot is not None:
                attempted_slots.add(current.ficbook_slot)

            async def on_queued(estimate: Any) -> None:
                nonlocal status, progress
                if root_job is not None:
                    root_job.started = False
                    root_job.phase = 'queued'
                if redelivery is not None or grouped:
                    return
                text = _queue_status(
                    formats,
                    estimate.position,
                    estimate.estimated_wait_seconds,
                    ficbook_unavailable=(
                        current.ficbook_slot is not None
                        and download_queues.is_site_unavailable("ficbook.net")
                    ),
                    ao3_maintenance=(current.key == 'archiveofourown.org'
                                     and download_queues.is_site_unavailable(current.key)),
                    ao3_rate_limited=(current.key == 'archiveofourown.org'
                                      and download_queues.ao3_retry_at > monotonic()),
                    ranobelib_blocked=(current.key == 'ranobelib.me'
                                       and download_queues.is_site_unavailable(current.key)),
                    ranobelib_api_down=(current.key == 'ranobelib.me' and download_queues.ranobelib_api_down),
                )
                text = progress_state.with_identity(text)
                if status is None or progress is None:
                    status = await _optional_status(message, text)
                    progress = ProgressMessage(status, min_interval=5.0, initial_text=text)
                    return
                await progress.set(text, force=True)

            async def on_started() -> None:
                if root_job is not None:
                    root_job.started = True
                    root_job.phase = 'download'
                progress_state.start_attempt()
                if redelivery is not None or grouped:
                    return
                active_text = progress_state.status(formats)
                await progress.post(active_text)

            @bounded_async_operation
            async def download_job() -> tuple[Story, list[tuple[str, bytes]]] | None:
                if progress is None:
                    raise RuntimeError("Active download status was not created")
                active_progress = progress
                while True:
                    site_unavailable = False
                    ao3_maintenance = False
                    if current.key == 'archiveofourown.org' and download_queues.is_site_unavailable(current.key):
                        await _site_wait(_wait_for_ao3_recovery(download_queues, active_progress, formats, state=progress_state))
                        progress_state.start_attempt()

                    def observe_progress(text: str) -> None:
                        progress_state.observe(text)
                        active_progress.from_thread(
                            progress_state.status(formats)
                        )

                    def observe_title(title: str) -> None:
                        progress_state.set_title(title)
                        if job is not None:
                            job.title = title
                        active_progress.from_thread(progress_state.status(formats), force=True)

                    reporter = ProgressReporter(observe_progress, observe_title)

                    updater = asyncio.create_task(
                        _active_progress_updater(active_progress, progress_state, formats)
                    )
                    try:
                        await ensure_follow_is_active()
                        action = (ChatActionSender.upload_document(bot=message.bot, chat_id=message.chat.id)
                                  if redelivery is None and not grouped else nullcontext())
                        async with action:
                            async def fetch_story():
                                return await run_worker(
                                    ficbook_client.download, url, reporter,
                                    chapter_numbers=chapter_numbers, account=current.account,
                                )
                            if shared is not None and shared.story is not None:
                                story = deepcopy(shared.story)
                                validate_story(story)
                            elif current.key in ('archiveofourown.org', 'ranobelib.me'):
                                story = await _run_site_request(
                                    download_queues, fetch_story, active_progress, formats,
                                    state=progress_state, ao3=current.key == 'archiveofourown.org',
                                    cyclic=True,
                                    alternative=alternative,
                                    notify=(alert_bot or message.bot, admin_chat_id),
                                )
                                if shared is not None:
                                    shared.publish(story)
                            else:
                                story = await fetch_story()
                    except AO3SiteUnavailableError:
                        if current.key != 'archiveofourown.org':
                            raise
                        ao3_maintenance = True
                    except FicbookSiteUnavailableError:
                        if current.ficbook_slot is None:
                            raise
                        site_unavailable = True
                    finally:
                        updater.cancel()
                        await asyncio.gather(updater, return_exceptions=True)
                    if ao3_maintenance:
                        download_queues.mark_site_unavailable(current.key)
                        await _site_wait(_wait_for_ao3_recovery(download_queues, active_progress, formats, state=progress_state))
                        progress_state.start_attempt()
                        continue
                    if not site_unavailable:
                        if current.ficbook_slot is not None:
                            download_queues.mark_site_available("ficbook.net")
                        break
                    download_queues.mark_site_unavailable("ficbook.net")
                    await _site_wait(_wait_for_ficbook_recovery(
                        ficbook_client,
                        download_queues,
                        active_progress,
                        formats,
                        state=progress_state,
                    ))
                    progress_state.start_attempt()
                await ensure_follow_is_active()
                if not cover_enabled:
                    story.cover = None
                story = replace(story, opening_page=opening_page)
                progress_state.set_title(story.title)
                progress_state.set_stage('Создаю файлы')
                if root_job is not None:
                    root_job.phase = 'convert'
                await active_progress.post(progress_state.status(formats))
                updater = asyncio.create_task(_active_progress_updater(active_progress, progress_state, formats))
                try:
                    files = await _build_selected_files(story, formats, progress_state, status=active_progress,
                                                        cover_enabled=cover_enabled)
                finally:
                    updater.cancel()
                    await asyncio.gather(updater, return_exceptions=True)
                if entry is not None:
                    # Stage before releasing the slot. Only the next upload reads the bytes back.
                    saved.save_files(entry, story.title, files)
                    return None
                return story, files

            async def send_completed(result=None) -> None:
                if root_job is not None:
                    root_job.started = True
                    root_job.phase = 'upload'
                async with telegram_delivery.upload_lock(getattr(message.bot, 'id', 0), message.chat.id):
                    await ensure_follow_is_active()
                    if entry is not None:
                        staged = saved.load_files(entry)
                        if staged is None:
                            raise sqlite3.Error('Missing staged delivery')
                        title, files = staged
                        result = Story(title=title, author='', source_url=url), files
                    await upload(result)

            async def upload(result: tuple[Story, list[tuple[str, bytes]]]) -> None:
                nonlocal delivered
                story, files = result
                file_stem = _safe_name(story.title)
                if progress is None:
                    raise RuntimeError('Download status message is missing')
                if not await progress.set_required(progress_state.with_identity(_sending_status(formats)), wait_for_throttle=False):
                    logger.debug('Sending completed download without a final status edit')
                await progress.close()
                pending_files = [(fmt, payload) for fmt, payload in files
                                 if fmt not in (redelivery.sent_formats if redelivery else sent_formats)]
                for index, (fmt, payload) in enumerate(pending_files, 1):
                    caption = f'{escape(story.title)} ({fmt.upper()})'
                    if redelivery is not None and index == len(pending_files):
                        caption = redelivery.notice
                    await _answer_document_with_retry(
                        message, payload, filename=f'{file_stem}.{fmt}',
                        caption=caption,
                        reply_markup=(_main_keyboard_for_message(message, admin_chat_id)
                                      if index == len(pending_files) else None),
                    )
                    if redelivery is not None:
                        await redelivery.record_sent(fmt)
                    elif entry is not None:
                        sent_formats.add(fmt)
                        saved.save(entry, sent_formats=sorted(sent_formats))
                delivered = True
                job = current_job.get()
                if job is not None:
                    job.cancel_allowed = False
                finish = asyncio.create_task(_finish_download(
                    analytics_store, download_id, success=True, url=story.source_url, title=story.title,
                ))
                try:
                    await asyncio.shield(finish)
                except asyncio.CancelledError:
                    await finish
                    raise
                try:
                    if status is not None:
                        await deliver(status, status.delete)
                except (TelegramNetworkError, TelegramServerError, TelegramRetryAfter, TelegramForbiddenError,
                        TelegramDeliveryError):
                    logger.warning('Telegram transient error while deleting completed progress message')
                except TelegramBadRequest:
                    logger.debug('Failed to delete completed progress message')

            level = PREMIUM_PRIORITY if priority else FAILOVER_PRIORITY if failover else 0
            try:
                if entry is not None and saved.has_files(entry):
                    await send_completed()
                    break
                await current.queue.run(
                    download_job,
                    on_queued=on_queued,
                    on_started=on_started,
                    queue_update_interval=60.0,
                    priority_level=level,
                    user_id=message.from_user.id if message.from_user else None,
                    continuation=failover,
                    fresh=fresh,
                    on_completed=send_completed,
                    admin_retry=bool(redelivery and redelivery.alert and redelivery.alert.get('queued')),
                )
                break
            except _RetryWork:
                cycle.complete(round_key, retry=True)
                # The scheduler has released the site ticket. Other books can start now.
                if root_job is not None:
                    root_job.started = False
                    root_job.phase = 'queued'
                continue
            except (FicbookRateLimitError, FicbookLoginError) as exc:
                if current.ficbook_slot is None:
                    raise
                next_assignment = download_queues.failover(
                    current,
                    frozenset(attempted_slots),
                    permanent=isinstance(exc, FicbookLoginError),
                    retry_after=getattr(exc, "retry_after", None),
                )
                if next_assignment is None:
                    raise FicbookError(
                        "Все аккаунты Ficbook сейчас недоступны. Попробуй повторить позже.",
                        technical=getattr(exc, "technical", "") or repr(exc),
                        user_message=(
                            "Авторизация через Ficbook временно недоступна. "
                            "Попробуй повторить позже."
                        ),
                    ) from exc
                assignment = next_assignment
                failover = True
        return True

    except FollowDeliveryPaused:
        await _discard_download(analytics_store, download_id)
        if status is not None:
            try:
                await status.delete()
            except (TelegramBadRequest, TelegramNetworkError, TelegramServerError, TelegramRetryAfter,
                    TelegramForbiddenError):
                logger.debug('Could not remove paused follow download status')
        return None
    except asyncio.CancelledError:
        if not delivered:
            await _discard_download(analytics_store, download_id)
        if status is not None:
            try:
                await status.delete()
            except (TelegramBadRequest, TelegramNetworkError, TelegramServerError, TelegramRetryAfter,
                    TelegramForbiddenError):
                logger.debug('Could not remove cancelled download status')
        raise
    except TelegramForbiddenError as exc:
        await _finish_download(analytics_store, download_id, success=False, url=url, error='Telegram access revoked')
        if redelivery is not None:
            redelivery.failure = 'Пользователь заблокировал бота или чат больше недоступен.'
            redelivery.error = exc
        if raise_forbidden:
            raise
    except TelegramDeliveryError as exc:
        logger.warning('Telegram file delivery failed: %s', exc)
        await _finish_download(analytics_store, download_id, success=False, url=url, error=str(exc))
        await report_failure('Не удалось отправить готовый файл из-за сбоя Telegram. Попробуй позже.', error=exc)
    except (ResourceLimitError, QueueFullError) as exc:
        await _finish_download(analytics_store, download_id, success=False, url=url, error=str(exc))
        await report_failure(_resource_error_text(exc), error=exc)
    except FicbookPaidContentError as exc:
        await _finish_download(analytics_store, download_id, success=False, url=url, error=str(exc))
        await report_failure(_user_error_message(exc), error=exc)
    except FicbookNotFoundError as exc:
        await _discard_download(analytics_store, download_id)
        await report_failure(
            _user_error_message(exc), as_error=True,
            admin_notified=False,
            support=False,
            error=exc,
        )
    except FicbookError as exc:
        await _finish_download(analytics_store, download_id, success=False, url=url, error=str(exc))
        if redelivery is None:
            await _notify_admin(message, admin_chat_id, alert_bot, url, exc, expected=True,
                                retry_store=getattr(analytics_store, 'alert_retries', None),
                                formats=formats, cover_enabled=cover_enabled, chapter_numbers=chapter_numbers,
                                opening_page=opening_page)
        await report_failure(_user_error_message(exc), as_error=True, error=exc)
    except sqlite3.Error:
        logger.exception('Could not checkpoint file delivery; leaving it in the saved queue')
        raise
    except Exception as exc:
        if redelivery is None:
            logger.exception("Unexpected error while processing Ficbook link")
        await _finish_download(analytics_store, download_id, success=False, url=url, error=str(exc))
        if redelivery is None:
            await _notify_admin(message, admin_chat_id, alert_bot, url, exc, expected=False,
                                retry_store=getattr(analytics_store, 'alert_retries', None),
                                formats=formats, cover_enabled=cover_enabled, chapter_numbers=chapter_numbers,
                                opening_page=opening_page)
        await report_failure(_developer_error_text(), as_error=True, error=exc)
    finally:
        if cycle:
            _leave_round(cycle, round_key, root_job)
        if shared is not None:
            download_queues.leave_work(share_key, shared)
        if progress is not None:
            await progress.close()
        if site_key(url) == 'archiveofourown.org':
            await download_queues.clear_idle_ao3_outage()
    return False


def _resource_error_text(error: Exception) -> str:
    return ('Сейчас очередь заполнена. Попробуй отправить ссылку немного позже.'
            if isinstance(error, QueueFullError) else escape(str(error)))


async def _answer_status_with_retry(message: Message, text: str, *, wait_for_cooldown=False, **kwargs: Any) -> Message:
    job = current_job.get()
    if job is not None:
        job.text = text
        if 'reply_markup' not in kwargs:
            kwargs.update(_job_markup())
    for attempt in range(TELEGRAM_SEND_ATTEMPTS):
        try:
            return await deliver(message, lambda: message.answer(text, **kwargs),
                                 wait_for_cooldown=wait_for_cooldown)
        except (TelegramNetworkError, TelegramServerError, TelegramRetryAfter) as exc:
            delay = exc.retry_after + 1 if isinstance(exc, TelegramRetryAfter) else TELEGRAM_SEND_RETRY_DELAY_SECONDS
            if attempt + 1 == TELEGRAM_SEND_ATTEMPTS:
                raise TelegramDeliveryError('Telegram status send attempts exhausted') from None
            logger.warning('Telegram status send failed; retrying (%s/%s)', attempt + 2, TELEGRAM_SEND_ATTEMPTS)
            if not isinstance(exc, TelegramRetryAfter):
                await asyncio.sleep(delay)
    raise RuntimeError('Unreachable Telegram retry state')


async def _acknowledge_link(message: Message) -> Message | None:
    if message.from_user and len(_jobs.for_chat(message.from_user.id, message.chat.id)) >= 2:
        return None
    identity = _download_identity(url=extract_download_url(message.text or '') or '')
    text = 'Ссылка получена. Подготавливаю загрузку...'
    return await _optional_status(message, text + '\n' + identity if identity else text)


async def _optional_status(message: Message, text: str) -> Message | None:
    job = current_job.get()
    if job is not None:
        job.text = text
    try:
        return await deliver(message, lambda: message.answer(text, **_job_markup()), optional=True)
    except (DeliveryDeferred, TelegramNetworkError, TelegramServerError, TelegramRetryAfter,
            TelegramForbiddenError, TelegramBadRequest, TelegramDeliveryError):
        return None


async def _active_progress_updater(
    progress: ProgressMessage,
    state: DownloadProgressState,
    formats: tuple[str, ...],
) -> None:
    while True:
        await asyncio.sleep(ACTIVE_PROGRESS_UPDATE_SECONDS)
        await progress.set(state.status(formats), _phase=progress._thread_phase)


async def _answer_document_with_retry(
    message: Message,
    payload: bytes,
    *,
    filename: str,
    caption: str,
    reply_markup: Any,
) -> None:
    attempt = 1
    while True:
        try:
            await deliver(message, lambda: message.answer_document(
                BufferedInputFile(payload, filename=filename),
                caption=caption,
                reply_markup=reply_markup,
            ), wait_for_cooldown=True)
            return
        except TelegramRetryAfter:
            # A rejected request has no receipt. The gate waits the full RetryAfter on re-entry.
            continue
        except (TelegramNetworkError, TelegramServerError) as exc:
            if attempt >= TELEGRAM_SEND_ATTEMPTS:
                raise TelegramDeliveryError('Telegram file send attempts exhausted: ' + type(exc).__name__) from None
            logger.warning(
                "Telegram %s while sending file, retrying attempt %s/%s",
                type(exc).__name__,
                attempt + 1,
                TELEGRAM_SEND_ATTEMPTS,
            )
            attempt += 1
            await asyncio.sleep(TELEGRAM_SEND_RETRY_DELAY_SECONDS)


async def _site_wait(operation: Awaitable[Any]) -> Any:
    job = current_job.get()
    root_job = (job.parent or job) if job else None
    if root_job is not None:
        root_job.waiting_for_site = True
    try:
        async with suspend_download_slot():
            return await operation
    finally:
        if root_job is not None:
            root_job.waiting_for_site = False


async def _run_ao3_request(queues, operation, progress, formats, *, state=None):
    return await _run_site_request(queues, operation, progress, formats, state=state, ao3=True)


def _leave_round(cycle, key, job):
    if job and job.saved and not job.cancel_requested and asyncio.current_task().cancelling():
        # /stop and shutdown keep durable jobs for resume.
        cycle.pending.discard(key)
        return
    cycle.complete(key)


async def _report_site_delay(queues, site, notify, *, after_hour=False):
    now = monotonic()
    elapsed = now - queues.outage_started.setdefault(site, now)
    if after_hour and site not in queues.outage_reported and notify and notify[1]:
        sender, admin = notify
        reason = ('HTTP 429' if site == 'AO3' else
                  'API недоступен' if queues.ranobelib_api_down else 'площадка ограничила доступ')
        try:
            await sender.send_message(admin, f'{site} · после часовой паузы площадка всё ещё недоступна. '
                                      f'Причина — {reason}. Заявки в очереди. Подробности в /queue.')
        except Exception as exc:
            logger.warning('site_delay_notice_failed site=%s error=%s', site, type(exc).__name__)
        else:
            queues.outage_reported.add(site)
    return elapsed


class _RetryWork(Exception):
    pass


async def _run_site_request(queues, operation, progress, formats, *, ao3, state=None, notify=None,
                            cyclic=False, alternative=None):
    from src.sources.ao3_browser import BrowserTransientError
    from src.sources.ao3_http import is_transient_ao3_error

    lock = queues.ao3_request_lock if ao3 else queues.ranobelib_request_lock
    site = 'AO3' if ao3 else 'RanobeLIB'

    def waiting_text():
        return _queue_status(formats, 1, 0, ao3_rate_limited=ao3, ranobelib_blocked=not ao3,
                             ranobelib_api_down=not ao3 and queues.ranobelib_api_down)

    async def show_wait(text):
        await progress.start_phase(state.with_identity(text) if state else text, thread_updates=False)

    from src.sources.ranobelib import RanobelibAccessError, RanobelibNotFoundError
    retries = iter((60, 120))
    waited_hour = False
    acquired = False

    def remaining():
        return (queues.ao3_retry_at if ao3 else queues.ranobelib_retry_at) - monotonic()

    async def wait_turn():
        nonlocal acquired
        shown = False
        while True:
            if remaining() > 0 and not shown:
                await show_wait(waiting_text())
                shown = True
            try:
                acquired = await asyncio.wait_for(lock.acquire(), timeout=5)
                return
            except TimeoutError:
                continue

    try:
        with suspend_deadline():
            await _site_wait(wait_turn())
        while True:
            while remaining() > 0:
                if not ao3 and alternative:
                    from src.bot.discovery import offer_hub
                    await offer_hub(*alternative)
                    alternative = None
                event = queues.reset_event
                elapsed = await _report_site_delay(queues, site, notify, after_hour=waited_hour)
                delay = remaining()
                if delay <= 0:
                    break
                await show_wait(waiting_text() + f'\nСледующая проверка через {ceil(delay / 60)} мин.'
                                + (f'\nПлощадка недоступна уже {int(elapsed // 3600)} ч. Заявка сохранена.'
                                   if elapsed >= 3600 else ''))
                with suspend_deadline():
                    completed = await _site_wait(interruptible(event, delay, asyncio.sleep))
                    waited_hour = completed and delay >= 3599
            if ao3 and state is not None:
                event = queues.reset_event
                interval = queues.ao3_next_download - monotonic()
                if interval > 0:
                    await show_wait(f'Соблюдаю интервал между загрузками AO3. Осталось {ceil(interval)} сек.')
                    with suspend_deadline():
                        await _site_wait(interruptible(event, interval, asyncio.sleep))
            active = state.status(formats) if state else _CHAPTERS_LOADING
            await progress.start_phase(active)
            try:
                try:
                    result = await operation()
                finally:
                    if ao3 and state is not None:
                        queues.ao3_next_download = monotonic() + queues.ao3_download_interval
            except FicbookRateLimitError as error:
                if not ao3:
                    raise
                queues.record_ao3_rate_limit(error.retry_after, now=monotonic())
                continue
            except RanobelibSiteUnavailableError as error:
                if ao3:
                    raise
                queues.record_ranobelib_failure(error, now=monotonic())
                continue
            except FicbookError as error:
                cause = error.__cause__
                if ao3:
                    if not (isinstance(cause, BrowserTransientError) or is_transient_ao3_error(cause)):
                        raise
                elif isinstance(cause, (RanobelibAccessError, RanobelibNotFoundError)):
                    missing = (isinstance(cause, RanobelibNotFoundError) or
                               getattr(cause.__cause__, 'code', None) in (401, 403))
                    if alternative:
                        from src.bot.discovery import offer_hub
                        await offer_hub(*alternative, standalone=missing)
                    if missing:
                        raise
                else:
                    raise
                if cyclic:
                    queues.outage_started.pop(site, None)
                    queues.outage_reported.discard(site)
                    if ao3:
                        queues.clear_ao3_rate_limit()
                    else:
                        queues.clear_ranobelib_pause()
                    await show_wait(f'{site} не отдал работу. Проверю её снова после остальных заявок.')
                    raise _RetryWork from error
                pause = next(retries, None)
                if pause is None:
                    raise
                logger.warning('temporary_failure site=%s cause=%s retry_seconds=%d', site, type(cause).__name__, pause)
                text = f'Соединение с {site} прервалось. Заявка в очереди. Повторю через {pause // 60} мин.'
                await progress.start_phase(state.with_identity(text) if state else text, thread_updates=False)
                acquired = False
                lock.release()
                with suspend_deadline():
                    await _site_wait(interruptible(queues.reset_event, pause, asyncio.sleep))
                    await _site_wait(wait_turn())
                continue
            queues.outage_started.pop(site, None)
            queues.outage_reported.discard(site)
            if ao3:
                queues.clear_ao3_rate_limit()
            else:
                queues.clear_ranobelib_pause()
            return result
    finally:
        if acquired:
            lock.release()


async def _wait_for_ao3_recovery(queues, progress, formats, *, state=None):
    waiting = _queue_status(formats, 1, 0, ao3_maintenance=True)
    await progress.start_phase(state.with_identity(waiting) if state else waiting, thread_updates=False)

    async def probe():
        try:
            result = await queues.run_ao3_read(lambda: run_worker(probe_ao3_status, propagate_rate_limit=True),
                                               probing=True)
        except AO3ReadPausedError:
            return False
        logger.info('ao3_recovery_probe status=%s', result.value)
        if result is AO3SiteStatus.AVAILABLE:
            queues.mark_site_available('archiveofourown.org')
            return True
        return False

    try:
        await queues.ao3_recovery.wait(probe)
    finally:
        await queues.clear_idle_ao3_outage()
    active = _active_download_status(formats, 0)
    await progress.start_phase(state.with_identity(active) if state else active)


async def _wait_for_ficbook_recovery(
    client: FicbookClient,
    queues: DownloadQueuePool,
    progress: ProgressMessage,
    formats: tuple[str, ...],
    *, state: DownloadProgressState | None = None,
) -> None:
    waiting_text = _queue_status(formats, 1, 0, ficbook_unavailable=True)
    await progress.set(
        state.with_identity(waiting_text) if state is not None else waiting_text,
        force=True,
    )
    while True:
        await interruptible(queues.reset_event, FICBOOK_SITE_RECHECK_SECONDS, asyncio.sleep)
        check_deadline()
        status = await run_worker(client.ficbook_site_status)
        if status is FicbookSiteStatus.UNAVAILABLE:
            continue
        queues.mark_site_available("ficbook.net")
        if status is FicbookSiteStatus.CHALLENGED:
            raise FicbookError(
                "Cloudflare заблокировал проверку доступности Ficbook. "
                "Не удалось подтвердить восстановление сайта. Попробуй повторить позже.",
                technical="Ficbook recovery probe received a Cloudflare challenge",
            )
        if status is not FicbookSiteStatus.AVAILABLE:
            raise FicbookError(
                "Не удалось проверить доступность Ficbook. Это не подтверждает сбой сайта. "
                "Попробуй повторить скачивание позже.",
                technical="Ficbook recovery probe returned an unknown status",
            )
        active_text = _active_download_status(formats, 0)
        await progress.set(state.with_identity(active_text) if state is not None else active_text, force=True)
        return


async def _replace_status_with_error(
    message: Message,
    status: Message | None,
    admin_chat_id: int | None,
    error: str,
    *,
    admin_notified: bool = True,
    support: bool = True,
) -> None:
    if status is not None:
        try:
            await status.delete()
        except (TelegramNetworkError, TelegramServerError, TelegramRetryAfter, TelegramForbiddenError):
            logger.warning(
                "Telegram transient error while deleting progress message before error response",
                exc_info=True,
            )
        except TelegramBadRequest:
            logger.debug("Failed to delete progress message before error response", exc_info=True)
    reply_markup = _support_keyboard() if support else _main_keyboard_for_message(message, admin_chat_id)
    await _answer_notice_safely(message, _download_error_text(error, admin_notified=admin_notified),
                                reply_markup=reply_markup)


async def _replace_status_with_notice(
    message: Message,
    status: Message | None,
    admin_chat_id: int | None,
    text: str,
) -> None:
    if status is not None:
        try:
            await status.delete()
        except (TelegramNetworkError, TelegramServerError, TelegramRetryAfter, TelegramForbiddenError):
            logger.warning(
                "Telegram transient error while deleting progress message before notice",
                exc_info=True,
            )
        except TelegramBadRequest:
            logger.debug("Failed to delete progress message before notice", exc_info=True)
    await _answer_notice_safely(message, text, reply_markup=_main_keyboard_for_message(message, admin_chat_id))


async def _answer_notice_safely(message: Message, text: str, **kwargs: Any) -> None:
    try:
        await _answer_status_with_retry(message, text, wait_for_cooldown=True, **kwargs)
    except (FicbookError, TelegramDeliveryError, TelegramForbiddenError, TelegramBadRequest) as exc:
        logger.warning('Telegram error notice could not be delivered (%s)', type(exc).__name__)


def _user_error_message(error: Exception) -> str:
    message = str(getattr(error, "user_message", "") or error)
    lowered = message.lower()
    private_markers = (".env", "_login", "_password", "логин и пароль", "login and password")
    if any(marker in lowered for marker in private_markers):
        return "Авторизация на сайте не сработала."
    return message


def _safe_name(title: str) -> str:
    cleaned = "".join(char if char.isalnum() or char in "._- " else "_" for char in title).strip()
    return cleaned[:96] or "ficbook"


def _ficbook_accounts(settings: Settings) -> tuple[FicbookAccount, ...]:
    pairs = (
        (settings.ficbook_login, settings.ficbook_password, "FICBOOK_LOGIN"),
        (settings.ficbook_backup_login, settings.ficbook_backup_password, "FICBOOK_ACCOUNT_2_LOGIN"),
        (settings.ficbook_account_3_login, settings.ficbook_account_3_password, "FICBOOK_ACCOUNT_3_LOGIN"),
        (settings.ficbook_account_4_login, settings.ficbook_account_4_password, "FICBOOK_ACCOUNT_4_LOGIN"),
        (settings.ficbook_account_5_login, settings.ficbook_account_5_password, "FICBOOK_ACCOUNT_5_LOGIN"),
    )
    accounts = [
        account
        for login, password, label in pairs
        if (account := _account_pair(login, password, label)) is not None
    ]
    return tuple(accounts) or (FicbookAccount(),)


def _account_pair(login: str, password: str, label: str) -> FicbookAccount | None:
    if bool(login) != bool(password):
        raise RuntimeError(f"{label} and its password must be filled together")
    return FicbookAccount(login, password) if login else None


def _optional_account(login: str, password: str, label: str) -> tuple[FicbookAccount, ...]:
    account = _account_pair(login, password, label)
    return (account,) if account else (FicbookAccount(),)


def _site_accounts(settings: Settings) -> dict[str, tuple[FicbookAccount, ...]]:
    return {
        "archiveofourown.org": _optional_account(settings.ao3_login, settings.ao3_password, "AO3_LOGIN"),
        "www.wattpad.com": _optional_account(settings.wattpad_login, settings.wattpad_password, "WATTPAD_LOGIN"),
        "hogwartsnet.ru": _optional_account(
            settings.hogwartsnet_login,
            settings.hogwartsnet_password,
            "HOGWARTSNET_LOGIN",
        ),
    }


async def run_bot(settings: Settings) -> None:
    limits = ResourceLimits.from_environment()
    for store in _session_stores:
        values = store._values if isinstance(store, ExpiringSet) else store
        values.ttl_seconds = limits.session_ttl_seconds
        values.max_entries = limits.max_sessions
    session = AiohttpSession(api=TEST) if getattr(settings, 'telegram_test_mode', False) else AiohttpSession()
    bot = Bot(settings.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML), session=session)
    alert_bot = (
        Bot(settings.alert_bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
        if settings.alert_bot_token
        else None
    )
    analytics_store = await asyncio.to_thread(
        AnalyticsStore, settings.database_url, history_retention_days=settings.history_retention_days
    )
    keyboard_refresh = KeyboardRefresh(analytics_store, settings.admin_chat_id)
    session.middleware.register(keyboard_refresh)
    ficbook_accounts = _ficbook_accounts(settings)
    _account_pair(settings.litnet_login, settings.litnet_password, "LITNET_LOGIN")
    _account_pair(settings.ranobelib_login, settings.ranobelib_password, "RANOBELIB_LOGIN")
    queues = DownloadQueuePool(
        ficbook_accounts=ficbook_accounts,
        min_start_interval=settings.ficbook_download_interval_seconds,
        account_cooldown_seconds=settings.ficbook_retry_max_delay_seconds or 60.0,
        max_jobs=limits.max_queue_jobs,
        max_active=limits.max_active_jobs,
    )
    client = FicbookClient(
        accounts=ficbook_accounts,
        ao3_browser_first=settings.ao3_browser_first,
        site_accounts=_site_accounts(settings),
        request_delay=settings.ficbook_request_delay_seconds,
        retry_attempts=settings.ficbook_retry_attempts,
        retry_base_delay=settings.ficbook_retry_base_delay_seconds,
        retry_max_delay=settings.ficbook_retry_max_delay_seconds,
        litnet_login=settings.litnet_login,
        litnet_password=settings.litnet_password,
        ranobelib_login=settings.ranobelib_login,
        ranobelib_password=settings.ranobelib_password,
    )
    dispatcher = create_dispatcher(
        client,
        settings.admin_chat_id,
        alert_bot,
        UserStore(settings.data_dir / "users.json"),
        analytics_store,
        queues,
        settings.premium_queue_user_ids,
    )
    metrics_task = asyncio.create_task(
        run_metrics_server(analytics_store, settings.metrics_host, settings.metrics_port)
    )
    retention_task = asyncio.create_task(run_history_retention(analytics_store))

    async def redownload(message: Message, request: AlertRetry, delivery: Redelivery) -> bool | None:
        return await _process_download(
            message, dispatcher['ficbook_client'], settings.admin_chat_id, alert_bot,
            analytics_store, dispatcher['download_queues'], request.url, request.formats,
            settings.premium_queue_user_ids, cover_enabled=request.cover_enabled,
            chapter_numbers=set(request.chapter_numbers) if request.chapter_numbers is not None else None,
            redelivery=delivery, opening_page=request.opening_page,
        )

    saved = DownloadJobs(settings.data_dir / 'download-queue.sqlite3', bot.id,
                         limits.max_queue_jobs, limits.max_collection_batches)
    queues.restore_site_pauses(saved)
    sessions_task = asyncio.create_task(_expire_sessions(saved))
    redelivery = AlertRedelivery(bot, settings.admin_chat_id, analytics_store.alert_retries, redownload, saved_jobs=saved)
    dispatcher['alert_redelivery'] = redelivery
    restore_tasks: dict[int, asyncio.Task] = {}
    failed_alert_restores: set[int] = set()
    shutting_down = False

    async def restore(entry):
        context = restoring_job.set(entry.id)
        try:
            if entry.id not in saved.entries:
                return
            payload = entry.payload
            if follow := payload.get('follow'):
                user_id = payload['message']['from_user']['id']
                subscription = saved.library.follow(follow['id'], user_id)
                if subscription is None or subscription['paused'] or not await has_subscription(analytics_store, user_id):
                    saved.finish(entry)
                    return
            url, formats = payload['url'], tuple(payload['formats'])
            opening_page = payload.get('opening_page', 'default')
            message = Message.model_validate(payload['message']).as_(bot)
            if alert := payload.get('alert'):
                source = alert_bot or bot
                admin_message = Message.model_validate(alert['message']).as_(source)
                if source.id != alert['bot_id'] or admin_message.chat.id != settings.admin_chat_id:
                    logger.error('Cannot restore alert retry %s: alert bot or admin chat changed', entry.id)
                    failed_alert_restores.add(entry.id)
                    saved.deferred.add(entry.id)
                    return
                while entry.id in saved.entries:
                    if await redelivery.retry(admin_message, alert['token']):
                        saved.finish(entry)
                        break
                    if saved.paused:
                        saved.deferred.add(entry.id)
                        break
                    await asyncio.sleep(30)
            elif payload['kind'] == 'collection':
                selection = payload.get('collection')
                await _process_collection(message, client, settings.admin_chat_id, alert_bot, analytics_store,
                    queues, url, formats, settings.premium_queue_user_ids, cover_enabled=payload['cover_enabled'],
                    opening_page=opening_page,
                    retry_collection=(FicbookCollection(selection['title'], url, tuple(selection['urls']))
                                      if selection is not None else None))
            elif payload['kind'] == 'preview':
                await _run_tracked(message, url, formats, payload['cover_enabled'], None, 'preview', None,
                    lambda: _ask_chapter_selection(message, client, settings.admin_chat_id, alert_bot, url,
                        formats, payload['cover_enabled'], queues, retry_store=analytics_store.alert_retries,
                        opening_page=opening_page),
                    saved_jobs=saved, opening_page=opening_page)
            else:
                chapters = payload['chapters']
                await _process_download(message, client, settings.admin_chat_id, alert_bot, analytics_store,
                    queues, url, formats, settings.premium_queue_user_ids, cover_enabled=payload['cover_enabled'],
                    chapter_numbers=set(chapters) if chapters is not None else None, opening_page=opening_page)
        except Exception as error:
            logger.error('Could not restore download job %s: %s', entry.id, type(error).__name__)
            if entry.payload.get('alert'):
                failed_alert_restores.add(entry.id)
                saved.deferred.add(entry.id)
        finally:
            restoring_job.reset(context)
            restore_tasks.pop(entry.id, None)
            cycle = queues.rounds.get(site_key(entry.payload['url']))
            if cycle and not asyncio.current_task().cancelling() and entry.id in cycle.pending:
                cycle.complete(entry.id)
            if entry.payload.get('alert') and not asyncio.current_task().cancelling():
                restore_downloads()

    def restore_downloads():
        if shutting_down:
            return
        for entry in saved.restore_candidates(restore_tasks, failed_alert_restores, parallel_sites=queues.rounds):
            if _jobs.get(entry.payload['token']) is None:
                cycle = queues.rounds.get(site_key(entry.payload['url']))
                if cycle and entry.payload['kind'] != 'collection':
                    # Count jobs still loading settings before closing a restored pass.
                    cycle.register(entry.id)
                restore_tasks[entry.id] = asyncio.create_task(restore(entry))

    dispatcher['restore_downloads'] = restore_downloads
    saved.resume_pending = restore_downloads
    dispatcher['keyboard_refresh'] = keyboard_refresh
    dispatcher.message.outer_middleware(keyboard_refresh.incoming)
    dispatcher.callback_query.outer_middleware(keyboard_refresh.incoming)
    redelivery.schedule = restore_downloads

    def enqueue_follow(row, indexes, identities, completed):
        user_id, url, options = row['user_id'], row['url'], row['options']
        formats = tuple(options['formats'])
        cover, opening_page = options['cover_enabled'], options['opening_page']
        key = json.dumps(download_key(user_id, user_id, url, formats, cover, indexes, opening_page))
        if any(entry.payload.get('key') == key for entry in saved.entries.values()):
            return False
        try:
            saved.add(dict(token=token_urlsafe(9), key=key, kind='work', url=url, formats=formats,
                           cover_enabled=cover, opening_page=opening_page,
                           chapters=sorted(indexes) if indexes is not None else None,
                           follow=dict(id=row['id'], chapters=identities, completed=completed,
                                       initial=bool(options.get('initial_pending'))),
                           message=dict(message_id=0, date=int(time()), chat=dict(id=user_id, type='private'),
                                        from_user=dict(id=user_id, is_bot=False, first_name=''))))
        except (OverflowError, sqlite3.Error):
            return False
        restore_downloads()
        return True

    dispatcher['enqueue_follow'] = enqueue_follow
    following_task = asyncio.create_task(
        follow_loop(saved, queues, client, analytics_store, enqueue_follow, restore_downloads))
    reminder_task = asyncio.create_task(subscription_reminder_loop(bot, analytics_store.subscriptions))
    author_task = asyncio.create_task(author_watch_loop(bot, saved, queues, analytics_store))
    try:
        await _set_bot_commands(bot, settings.admin_chat_id)
        restore_downloads()
        await poll_bots(dispatcher, bot, redelivery, alert_bot,
                        tasks_concurrency_limit=limits.max_queue_jobs + 64)
    finally:
        shutting_down = True
        following_task.cancel()
        sessions_task.cancel()
        reminder_task.cancel()
        author_task.cancel()
        await asyncio.gather(following_task, sessions_task, reminder_task, author_task, return_exceptions=True)
        tasks = (*restore_tasks.values(), *_batch_tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await redelivery.close()
        saved.db.close()
        metrics_task.cancel()
        retention_task.cancel()
        await asyncio.gather(metrics_task, retention_task, return_exceptions=True)
        await asyncio.to_thread(close_download_workers)
        await asyncio.to_thread(analytics_store.close)
        await bot.session.close()
        if alert_bot:
            await alert_bot.session.close()


def _is_admin(message: Message, admin_chat_id: int | None) -> bool:
    return bool(admin_chat_id and message.from_user and message.from_user.id == message.chat.id == admin_chat_id)


async def _set_bot_commands(bot: Bot, admin_chat_id: int | None) -> None:
    commands = [
        BotCommand(command="start", description="Начать работу"),
        BotCommand(command="settings", description="Настройки скачивания"),
        BotCommand(command="help", description="Написать в поддержку"),
        BotCommand(command="subscribe", description="Подписка"),
        BotCommand(command="donate", description="Поддержать автора"),
        BotCommand(command="paysupport", description="Помощь с оплатой"),
        BotCommand(command="following", description="Отслеживаемые работы"),
        BotCommand(command="authors", description="Отслеживаемые авторы Ficbook"),
        BotCommand(command="followauthor", description="Отслеживать автора Ficbook"),
        BotCommand(command="myqueue", description="Мои загрузки в очереди"),
        BotCommand(command="cancel", description="Отменить текущее действие"),
    ]
    await bot.set_my_commands(commands)
    if admin_chat_id:
        try:
            await bot.set_my_commands(
                [
                    *commands,
                    BotCommand(command="broadcast", description="Рассылка пользователям"),
                    BotCommand(command="queue", description="Очередь по платформам"),
                    BotCommand(command="stop", description="Подготовить бота к перезапуску"),
                    BotCommand(command="resume", description="Возобновить скачивания"),
                    BotCommand(command="resetwait", description="Сбросить ожидание"),
                    BotCommand(command="subhelp", description="Управление подписками"),
                    BotCommand(command="substats", description="Статистика подписок"),
                    BotCommand(command="grant", description="Выдать доступ пользователю"),
                    BotCommand(command="revoke", description="Отозвать ручной доступ"),
                    BotCommand(command="starcheck", description="Сверить платежи Stars"),
                    BotCommand(command="starrefund", description="Запросить возврат Stars"),
                ],
                scope=BotCommandScopeChat(chat_id=admin_chat_id),
            )
        except TelegramBadRequest as exc:
            logger.warning("Failed to set admin bot commands for chat %s: %s", admin_chat_id, exc)


def _is_admin_callback(callback: CallbackQuery, admin_chat_id: int | None) -> bool:
    return bool(admin_chat_id and callback.message and callback.from_user.id == callback.message.chat.id == admin_chat_id)


def _is_priority_download_user(message: Message, premium_queue_user_ids: frozenset[int]) -> bool:
    return bool(message.from_user and message.from_user.id in premium_queue_user_ids)


async def _send_support_message(message: Message, admin_chat_id: int | None, bot_name: str, text: str) -> None:
    if admin_chat_id is None or not message.from_user:
        await message.answer(
            "Поддержка сейчас недоступна.",
            reply_markup=_main_keyboard_for_message(message, admin_chat_id),
        )
        return
    user = message.from_user
    username = f"@{user.username}" if user.username else user.full_name
    payload = (
        f"<b>Сообщение в поддержку: {escape(bot_name)}</b>\n"
        f"<b>User:</b> {escape(username)}\n"
        f"<b>User ID:</b> {user.id}\n\n"
        f"{escape(text)}"
    )
    await message.bot.send_message(admin_chat_id, payload, reply_markup=_reply_keyboard(user.id))
    await message.answer(
        "Сообщение отправлено. Я пришлю ответ здесь.",
        reply_markup=_main_keyboard_for_message(message, admin_chat_id),
    )


async def _get_user_download_settings(analytics_store: AnalyticsStore, user_id: int) -> UserDownloadSettings:
    try:
        return await asyncio.to_thread(analytics_store.get_user_download_settings, user_id)
    except Exception:
        logger.exception("Failed to load user download settings")
        return UserDownloadSettings()


async def _settings_session(callback: CallbackQuery, analytics_store: AnalyticsStore) -> SettingsSession | None:
    if not callback.from_user:
        return None
    session = _settings_drafts.get(callback.from_user.id)
    if session and (session.message_id is None or (callback.message is not None
            and callback.message.message_id == session.message_id
            and callback.message.chat.id == session.chat_id)):
        return session
    await callback.answer('Эти настройки устарели. Открой /settings заново.', show_alert=True)
    return None


async def _save_settings_session(user_id: int, session: SettingsSession, analytics_store: AnalyticsStore) -> bool:
    try:
        await asyncio.to_thread(
            analytics_store.save_user_download_settings,
            user_id,
            UserDownloadSettings(
                session.draft.formats,
                session.draft.chapter_selection_enabled,
                session.draft.cover_enabled,
                session.draft.opening_page,
            ),
        )
    except Exception:
        logger.exception("Failed to save user settings")
        return False
    session.saved = session.draft
    return True


def _chapter_selection_prompt(preview: StoryPreview) -> str:
    lines = [
        f"<b>{escape(shorten_label(preview.title, 160))}</b>",
        f"Всего глав в работе: {len(preview.chapters)}.",
        _chapter_selection_input_text(),
        "",
    ]
    visible = preview.chapters[:12]
    lines.extend(f"{chapter.index}. {escape(shorten_label(chapter.title, 100))}" for chapter in visible)
    if len(preview.chapters) > len(visible):
        lines.append(f"...и еще {len(preview.chapters) - len(visible)} глав.")
    return "\n".join(lines)


@bounded_async_operation
async def _build_selected_files(
    story: Story,
    formats: tuple[str, ...],
    progress: DownloadProgressState,
    *, status: ProgressMessage | None = None, cover_enabled: bool = True,
) -> list[tuple[str, bytes]]:
    builders = {
        "fb2": build_fb2,
        "epub": build_epub,
        "txt": build_txt,
        "docx": build_docx,
        "pdf": build_pdf,
    }
    files: list[tuple[str, bytes]] = []
    validate_story(story)
    if any(fmt != 'txt' for fmt in formats):
        cover = await run_worker(cover_for_story, story, enabled=cover_enabled)
        story = replace(story, cover=cover)
        validate_story(story)
    limits = current_limits()
    output_size = 0
    total = max(1, len(formats))
    for index, fmt in enumerate(formats, 1):
        progress.set_stage(f'Создаю {fmt.upper()} ({index}/{len(formats)})')
        if status is not None:
            await status.post(progress.status(formats))
        progress.set_actual(80 + round(index / total * 15))
        check_deadline()
        payload = await run_worker(builders[fmt], story)
        check_deadline()
        output_size += len(payload)
        if len(payload) > limits.max_file_bytes or output_size > limits.max_output_bytes:
            raise ResourceLimitError('Готовые файлы слишком большие. Выбери меньше глав или форматов.')
        files.append((fmt, payload))
    return files


async def _broadcast(bot: Bot, user_store: UserStore, text: str) -> tuple[int, int]:
    sent = 0
    failed = 0
    payload = escape(text)
    for user_id in await asyncio.to_thread(user_store.list_user_ids):
        try:
            await bot.send_message(user_id, payload)
            sent += 1
        except (TelegramForbiddenError, TelegramBadRequest):
            try:
                await asyncio.to_thread(user_store.remove, user_id)
            except (UserStoreError, OSError):
                logger.error('Could not update broadcast registry; existing data left intact')
            failed += 1
        except Exception:
            logger.exception("Failed to send broadcast to user %s", user_id)
            failed += 1
        await asyncio.sleep(0.05)
    return sent, failed


async def _record_user(analytics_store: AnalyticsStore, user: Any, *, started: bool = False) -> None:
    try:
        await asyncio.to_thread(analytics_store.record_user, user, started=started)
    except Exception:
        logger.exception("Failed to record user analytics")


async def _start_download(analytics_store: AnalyticsStore, message: Message, url: str) -> int | None:
    if not message.from_user:
        return None
    insert = asyncio.create_task(asyncio.to_thread(analytics_store.start_download, message.from_user.id, url))
    try:
        return await asyncio.shield(insert)
    except asyncio.CancelledError:
        # The INSERT can commit after its awaiting task is cancelled.
        try:
            download_id = await insert
        except Exception:
            logger.exception('Failed to settle cancelled download attempt')
        else:
            await _discard_download(analytics_store, download_id)
        raise
    except Exception:
        logger.exception("Failed to record download attempt")
        return None


async def _finish_download(
    analytics_store: AnalyticsStore,
    download_id: int | None,
    *,
    success: bool,
    url: str,
    title: str = "",
    error: str = "",
) -> None:
    if download_id is None:
        return
    try:
        await asyncio.to_thread(
            analytics_store.finish_download,
            download_id,
            success=success,
            url=url,
            title=title,
            error=error,
        )
    except Exception:
        logger.exception("Failed to finish download analytics")


async def _discard_download(analytics_store: AnalyticsStore, download_id: int | None) -> None:
    if download_id is None:
        return
    try:
        await asyncio.to_thread(analytics_store.discard_download, download_id)
    except Exception:
        logger.exception("Failed to discard download analytics")


async def _notify_admin(
    message: Message,
    admin_chat_id: int | None,
    alert_bot: Bot | None,
    url: str,
    error: Exception,
    *,
    expected: bool,
    retry_store: AlertRetryStore | None = None,
    formats: tuple[str, ...] | None = None,
    cover_enabled: bool = True,
    chapter_numbers: set[int] | None = None,
    opening_page: str = 'default',
) -> None:
    if admin_chat_id is None or isinstance(error, FicbookNotFoundError):
        return
    user = message.from_user
    user_name = (f'@{user.username}' if user.username else user.full_name) if user else "unknown"
    error_kind = "Handled Ficbook error" if expected else "Unhandled bot error"
    technical = getattr(error, "technical", "")
    if technical:
        cause = error.__cause__
        status_code = getattr(cause, 'status_code', None)
        if isinstance(status_code, int):
            technical = f'{type(cause).__name__}: HTTP {status_code}'
        logger.warning("Handled user error details: %s", technical[:500])
    text = (
        f"<b>{error_kind}</b>\n"
        f"<b>User:</b> {escape(user_name)}\n"
        f"<b>User ID:</b> {user.id if user else 'unknown'}\n"
        f"<b>Chat ID:</b> {message.chat.id}\n"
        f"<b>URL:</b> {escape(url)}\n"
        f"<b>Error:</b> {escape(str(error))}"
    )
    sender = alert_bot or message.bot
    token = None
    collection = is_ficbook_collection_url(url)
    if retry_store is not None and formats and user:
        try:
            token = await asyncio.to_thread(
                retry_store.create, user_id=user.id, chat_id=message.chat.id,
                url=normalize_collection_url(url) if collection else _public_story_url(url),
                formats=formats, cover_enabled=cover_enabled, chapter_numbers=chapter_numbers,
                bot_id=sender.id, admin_chat_id=admin_chat_id,
                username=user.username or '', full_name=user.full_name or '', opening_page=opening_page,
            )
            if token is None:
                return
        except Exception as snapshot_error:
            logger.warning('Could not save admin redelivery request; sending alert without button type=%s',
                           type(snapshot_error).__name__)
            if not collection:
                text += '\n\nПовторная отправка недоступна: не удалось сохранить задание. Проверь логи бота.'
    try:
        kwargs = {'reply_markup': retry_keyboard(token)} if token and not collection else {}
        alert = await sender.send_message(admin_chat_id, text, **kwargs)
        if token is not None:
            await asyncio.to_thread(retry_store.bind_message, token, alert.message_id)
    except Exception:
        logger.exception("Failed to notify admin about user error")
