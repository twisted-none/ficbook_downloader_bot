from __future__ import annotations

from dataclasses import dataclass, field

from src.core.limits import account_chapter

OPENING_PAGES = ('default', 'annotation', 'contents')


@dataclass(slots=True)
class Chapter:
    title: str
    html: str
    source_url: str = ""
    illustrations: dict[str, CoverImage] = field(default_factory=dict)

    @classmethod
    def from_download(cls, title: str, html: str, source_url: str = '', *,
                      illustrations: dict[str, CoverImage] | None = None) -> 'Chapter':
        images = illustrations or {}
        account_chapter(html, image_bytes=sum(len(image.data) for image in images.values()))
        return cls(title, html, source_url, images)


@dataclass(slots=True)
class ChapterPreview:
    index: int
    title: str
    source_id: str = field(default='', compare=False)


@dataclass(slots=True)
class CoverImage:
    data: bytes
    mime: str
    extension: str


@dataclass(slots=True)
class StoryPreview:
    title: str
    author: str
    source_url: str
    chapters: list[ChapterPreview] = field(default_factory=list)
    status: str = field(default='', compare=False)


@dataclass(slots=True)
class Story:
    title: str
    author: str
    source_url: str
    description: str = ""
    annotation_html: str = ""
    language: str = "ru"
    published: str = ""
    updated: str = ""
    start_date: str = ""
    finish_date: str = ""
    status: str = ""
    fandoms: list[str] = field(default_factory=list)
    genres: list[str] = field(default_factory=list)
    pairings: list[str] = field(default_factory=list)
    rating: str = ""
    page_count: str = ""
    word_count: str = ""
    cover: CoverImage | None = None
    chapters: list[Chapter] = field(default_factory=list)
    translator: str = ""
    # Full frontmatter already includes title, credits and size.
    annotation_complete: bool = False
    opening_page: str = 'default'
