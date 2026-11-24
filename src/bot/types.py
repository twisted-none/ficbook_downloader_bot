from __future__ import annotations

from dataclasses import dataclass, field
from secrets import token_urlsafe

from aiogram.types import Message

from src.core.models import StoryPreview


@dataclass(slots=True)
class SettingsDraft:
    formats: tuple[str, ...]
    chapter_selection_enabled: bool = False
    cover_enabled: bool = True
    opening_page: str = 'default'


@dataclass(slots=True)
class SettingsSession:
    saved: SettingsDraft
    draft: SettingsDraft
    view: str = "menu"
    message_id: int | None = None
    chat_id: int | None = None
    profiles_enabled: bool = False


@dataclass(slots=True)
class PendingChapterSelection:
    url: str
    formats: tuple[str, ...]
    cover_enabled: bool
    preview: StoryPreview
    opening_page: str = 'default'
    chat_id: int | None = None
    prompt_message_id: int | None = None
    token: str = field(default_factory=lambda: token_urlsafe(8))
    range_start: int | None = None


@dataclass(slots=True)
class PendingSupportMessage:
    message: Message
    confirmation: Message
