from __future__ import annotations

from datetime import datetime, timezone
from html import escape
from src.core.limits import LimitedBytesIO as BytesIO
import re
from uuid import NAMESPACE_URL, uuid5
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from bs4 import BeautifulSoup, NavigableString, Tag

from src.core.models import Chapter, Story
from src.exporters.navigation import chapter_id, prepare_chapters
from src.exporters.xml_text import xml_safe_story

SKIP_TAGS = {"audio", "iframe", "img", "script", "style", "video"}
CONTAINER_TAGS = {"article", "div", "section"}
INLINE_TAGS = {"b": "strong", "strong": "strong", "i": "em", "em": "em"}

CSS = """
body { font-family: serif; line-height: 1.45; margin: 5%; }
p { margin: 0 0 0.8em; text-indent: 1.2em; }
h1, h2 { line-height: 1.2; text-indent: 0; }
blockquote { margin: 1em 1.5em; font-style: italic; }
ul, ol { margin: 0.8em 0 0.8em 1.5em; padding: 0; }
li { margin: 0.25em 0; }
.meta p, .note-title { text-indent: 0; }
.note-title { font-weight: bold; margin-top: 1.2em; }
hr { border: 0; border-top: 1px solid currentColor; margin: 1em 0; opacity: 0.55; }
body.cover-page { margin: 0; padding: 0; text-align: center; }
.cover { margin: 0; padding: 0; }
.cover img { display: block; width: auto; height: auto; max-width: 100%; max-height: 95vh; margin: 0 auto; }
.illustration { display: block; max-width: 100%; max-height: 90vh; margin: 0 auto; }
""".strip()


def build_epub(story: Story) -> bytes:
    story = xml_safe_story(story)
    book_id = str(uuid5(NAMESPACE_URL, story.source_url))
    prepared = prepare_chapters(story)
    illustrations = {name: image for chapter in prepared for name, image in chapter.illustrations.items()}
    chapters = [_chapter_page(index, chapter) for index, chapter in enumerate(prepared, 1)]
    intro = _page("intro.xhtml", "Аннотация", _intro_body(story))
    files = [intro, *chapters]
    if story.cover:
        files.insert(0, _cover_page(story))
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip", compress_type=ZIP_STORED)
        archive.writestr("META-INF/container.xml", _container_xml(), compress_type=ZIP_DEFLATED)
        archive.writestr("OEBPS/styles/book.css", CSS, compress_type=ZIP_DEFLATED)
        archive.writestr("OEBPS/content.opf", _opf(story, book_id, files, illustrations), compress_type=ZIP_DEFLATED)
        archive.writestr("OEBPS/toc.ncx", _ncx(story, book_id, files), compress_type=ZIP_DEFLATED)
        archive.writestr("OEBPS/nav.xhtml", _nav(story, files), compress_type=ZIP_DEFLATED)
        if story.cover:
            archive.writestr(_cover_archive_path(story), story.cover.data, compress_type=ZIP_DEFLATED)
        for name, image in illustrations.items():
            archive.writestr(f'OEBPS/images/{name}', image.data, compress_type=ZIP_STORED)
        for page in files:
            archive.writestr(f"OEBPS/{page['href']}", page["content"], compress_type=ZIP_DEFLATED)
    return buffer.getvalue()


def _chapter_page(index: int, chapter: Chapter) -> dict[str, str]:
    soup = BeautifulSoup(chapter.html, 'lxml')
    for link in soup.select('a[href^="#"]'):
        destination = str(link['href'])[1:]
        match = re.match(r'(?:c(\d+)-|chapter-(\d+)$)', destination)
        if match:
            target_index = int(match.group(1) or match.group(2))
            link['href'] = f'chapter-{target_index:04d}.xhtml#{destination}'
    body = _clean_blocks((soup.body or soup).decode_contents(), images=chapter.illustrations.keys()) or "<p></p>"
    return _page(f"chapter-{index:04}.xhtml", chapter.title or f"Глава {index}", body, chapter_id(index))


def _cover_page(story: Story) -> dict[str, str]:
    href = escape(_cover_href(story), quote=True)
    title = escape(story.title, quote=True)
    content = f'''<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="ru">
<head><title>{title}</title><link rel="stylesheet" href="styles/book.css" type="text/css"/></head>
<body class="cover-page" epub:type="cover"><section class="cover"><img src="{href}" alt="{title}"/></section></body></html>'''
    return {'href': 'cover.xhtml', 'title': 'Обложка', 'content': content}


def _intro_body(story: Story) -> str:
    if story.annotation_complete:
        return _clean_blocks(story.annotation_html or story.description, "meta")
    meta = []
    if story.page_count:
        meta.append(f"<p>Страниц: {escape(story.page_count)}</p>")
    if story.word_count:
        meta.append(f"<p>Слов: {escape(story.word_count)}</p>")
    if story.pairings:
        meta.append(f"<p>Пейринг и персонажи: {escape(', '.join(story.pairings))}</p>")
    annotation = _clean_blocks(story.annotation_html or story.description, "meta")
    return f'<section class="meta">{"".join(meta)}</section>{annotation}' if meta else annotation


def _page(href: str, title: str, body: str, anchor: str = '') -> dict[str, str]:
    safe_title = escape(title)
    heading_id = f' id="{escape(anchor, quote=True)}"' if anchor else ''
    content = f"""<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" lang="ru">
<head><title>{safe_title}</title><link rel="stylesheet" href="styles/book.css" type="text/css"/></head>
<body><h1{heading_id}>{safe_title}</h1>{body}</body></html>"""
    return {"href": href, "title": title, "content": content}


def _clean_blocks(html: str, css_class: str = "", *, images=()) -> str:
    if not html.strip():
        return ""
    soup = BeautifulSoup(html, "lxml")
    blocks = "".join(_render_block(child, images) for child in (soup.body or soup).children)
    if css_class and blocks:
        return f'<section class="{css_class}">{blocks}</section>'
    return blocks


def _render_block(node: Tag | NavigableString, images=()) -> str:
    anchor = _anchor(node)
    return anchor + _render_block_content(node, images)


def _render_block_content(node: Tag | NavigableString, images) -> str:
    if isinstance(node, NavigableString):
        text = _normalize_text(str(node))
        return f"<p>{escape(text)}</p>" if text else ""
    if node.name in SKIP_TAGS and node.name != 'img':
        return ""
    if node.name in CONTAINER_TAGS:
        return "".join(_render_block(child, images) for child in node.children)
    if node.name in {"ul", "ol"}:
        items = "".join(_render_list_item(child, images) for child in node.children)
        return f"<{node.name}>{items}</{node.name}>" if items else ""
    if node.name == "blockquote":
        content = "".join(_render_block(child, images) for child in node.children) or _render_inline_children(node, images)
        return f"<blockquote>{content}</blockquote>" if content else ""
    if node.name == "p":
        content = _render_inline_children(node, images)
        css_class = ' class="note-title"' if _is_note_heading(node) else ""
        return f"<p{css_class}>{content}</p>" if content else ""
    if node.name == "br":
        return ""
    if node.name == "hr":
        return "<hr />"
    content = _render_inline(node, images)
    return f"<p>{content}</p>" if content else ""


def _render_list_item(node: Tag | NavigableString, images) -> str:
    anchor = _anchor(node)
    if isinstance(node, NavigableString):
        text = escape(_normalize_text(str(node)))
        return f"<li>{anchor}{text}</li>" if text else ""
    if node.name != "li":
        return anchor + _render_block(node, images)
    content = _render_inline_children(node, images) or "".join(_render_block(child, images) for child in node.children)
    return f"<li>{anchor}{content}</li>" if content or anchor else ""


def _render_inline_children(node: Tag, images) -> str:
    return "".join(_render_inline(child, images) for child in node.children)


def _render_inline(node: Tag | NavigableString, images) -> str:
    anchor = _anchor(node)
    return anchor + _render_inline_content(node, images)


def _anchor(node: Tag | NavigableString) -> str:
    value = node.attrs.pop('id', '') if isinstance(node, Tag) else ''
    return f'<a id="{escape(str(value), quote=True)}"></a>' if value else ''


def _render_inline_content(node: Tag | NavigableString, images) -> str:
    if isinstance(node, NavigableString):
        return escape(re.sub(r"[ \t\r\n]+", " ", str(node)))
    if node.name == 'img' and node.get('src') in images:
        src = escape(str(node['src']), quote=True)
        alt = escape(str(node.get('alt') or 'Иллюстрация'), quote=True)
        return f'<img class="illustration" src="images/{src}" alt="{alt}"/>'
    if node.name in SKIP_TAGS:
        return ""
    if node.name == "br":
        return "<br />"
    content = _render_inline_children(node, images)
    mapped = INLINE_TAGS.get(node.name)
    if node.name in {'sup', 'sub'}:
        return f'<{node.name}>{content}</{node.name}>'
    if mapped and content:
        return f"<{mapped}>{content}</{mapped}>"
    if node.name == "a" and content:
        href = escape(str(node.get("href", "")).strip(), quote=True)
        return f'<a href="{href}">{content}</a>' if href.startswith(("http://", "https://", "#", "chapter-")) else content
    return content


def _normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip()


def _container_xml() -> str:
    return """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>"""


def _opf(story: Story, book_id: str, pages: list[dict[str, str]], illustrations) -> str:
    items = "".join(f'<item id="p{i}" href="{p["href"]}" media-type="application/xhtml+xml"/>' for i, p in enumerate(pages))
    items += ''.join(f'<item id="illustration-{index}" href="images/{escape(name, quote=True)}" '
                     f'media-type="{escape(image.mime, quote=True)}"/>'
                     for index, (name, image) in enumerate(illustrations.items(), 1))
    order = [f'p{i}' for i, _ in enumerate(pages)]
    order.insert(int(bool(story.cover)) + int(story.opening_page == 'annotation'), 'nav')
    spine = ''.join(f'<itemref idref="{item}"/>' for item in order)
    modified = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    subjects = "".join(
        f"<dc:subject>{escape(item)}</dc:subject>"
        for item in [*story.fandoms, *story.genres, *story.pairings]
    )
    description = _description_xml(story.annotation_html or story.description)
    dates = _date_xml("created", story.published) + _date_xml("modified", story.updated)
    cover_item = ""
    cover_meta = ""
    guide = ""
    if story.cover:
        cover_item = (
            f'<item id="cover-image" href="{escape(_cover_href(story), quote=True)}" '
            f'media-type="{escape(story.cover.mime, quote=True)}" properties="cover-image"/>'
        )
        cover_meta = '<meta name="cover" content="cover-image"/>'
        guide = '<guide><reference type="cover" title="Обложка" href="cover.xhtml"/></guide>'
    pages_meta = f'<meta name="ficbook:pages" content="{escape(story.page_count, quote=True)}"/>' if story.page_count else ""
    return f"""<?xml version="1.0" encoding="utf-8"?>
<package version="3.0" unique-identifier="bookid" xmlns="http://www.idpf.org/2007/opf">
<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="bookid">{book_id}</dc:identifier>
<dc:title>{escape(story.title)}</dc:title><dc:creator>{escape(story.author)}</dc:creator>
{f'<dc:contributor>{escape(story.translator)}</dc:contributor>' if story.translator else ''}
<dc:language>{escape(_normalize_language(story.language))}</dc:language><dc:source>{escape(story.source_url)}</dc:source>
{subjects}{description}{dates}{cover_meta}{pages_meta}<meta property="dcterms:modified">{modified}</meta></metadata>
<manifest><item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>
<item id="css" href="styles/book.css" media-type="text/css"/>{cover_item}{items}</manifest>
<spine toc="ncx">{spine}</spine>{guide}</package>"""


def _ncx(story: Story, book_id: str, pages: list[dict[str, str]]) -> str:
    nav = "".join(
        f'<navPoint id="nav-{i}" playOrder="{i}"><navLabel><text>{escape(p["title"])}</text></navLabel>'
        f'<content src="{p["href"]}"/></navPoint>'
        for i, p in enumerate(pages, 1)
    )
    return f"""<?xml version="1.0" encoding="utf-8"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
<head><meta name="dtb:uid" content="{book_id}"/></head><docTitle><text>{escape(story.title)}</text></docTitle>
<navMap>{nav}</navMap></ncx>"""


def _nav(story: Story, pages: list[dict[str, str]]) -> str:
    links = "".join(f'<li><a href="{p["href"]}">{escape(p["title"])}</a></li>' for p in pages)
    landmarks = (
        '<nav epub:type="landmarks" hidden="hidden"><h2>Разделы</h2><ol>'
        '<li><a epub:type="cover" href="cover.xhtml">Обложка</a></li></ol></nav>'
        if story.cover else ''
    )
    return f"""<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="ru"><head><title>Оглавление</title></head>
<body><nav epub:type="toc"><h1>{escape(story.title)}</h1><ol>{links}</ol></nav>{landmarks}</body></html>"""


def _normalize_language(language: str) -> str:
    value = language.strip().lower()
    return "ru" if value in {"russian", "ru", "русский"} else value or "ru"


def _is_note_heading(node: Tag) -> bool:
    text = _normalize_text(node.get_text(" ", strip=True)).rstrip(":").lower()
    return text in {"примечания", "примечание автора", "примечания автора"}


def _description_xml(html: str) -> str:
    if not html.strip():
        return ""
    text = BeautifulSoup(html, "lxml").get_text(" ", strip=True)
    return f"<dc:description>{escape(_normalize_text(text))}</dc:description>" if text else ""


def _date_xml(kind: str, value: str) -> str:
    text = value.strip()
    return f"<dc:date>{escape(text)}</dc:date>" if text else ""


def _cover_href(story: Story) -> str:
    extension = story.cover.extension if story.cover else "jpg"
    return f"images/cover.{extension}"


def _cover_archive_path(story: Story) -> str:
    return f"OEBPS/{_cover_href(story)}"
