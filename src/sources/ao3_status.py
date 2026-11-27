"""Recognize AO3's maintenance page, not generic failures or story content."""

from enum import Enum
import logging
import os
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

AO3_REQUEST_STAGES = ('status', 'full_work', 'work_page', 'chapter_index', 'chapter',
                      'html_export', 'login', 'search', 'other')


def ao3_request_stage(url: str) -> str:
    parts = urlsplit(url)
    path = parts.path.rstrip('/')
    if not path:
        return 'status'
    if path.startswith('/downloads/'):
        return 'html_export'
    if path.endswith('/navigate'):
        return 'chapter_index'
    if '/chapters/' in path:
        return 'chapter'
    if path.startswith('/works/'):
        return 'full_work' if 'view_full_work=true' in parts.query.split('&') else 'work_page'
    if path == '/users/login':
        return 'login'
    return 'other'


class AO3RateLimitError(Exception):
    def __init__(self, headers, *, stage=None, transport=None):
        super().__init__('AO3 HTTP 429: запросы временно ограничены.')
        value = headers.get('Retry-After', '')
        try:
            delay = float(value) if value.strip().isdigit() else (
                parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
            self.retry_after = max(1, delay)
        except (ValueError, TypeError, OverflowError):
            self.retry_after = None
        if transport is not None:
            stage = stage if stage in AO3_REQUEST_STAGES else 'unknown'
            logger.warning('ao3_rate_limit_request stage=%s transport=%s retry_after_seconds=%s',
                           stage, transport, self.retry_after)


class AO3MaintenanceError(Exception):
    pass


class AO3SiteStatus(Enum):
    AVAILABLE = 'available'
    MAINTENANCE = 'maintenance'
    CHALLENGED = 'challenged'
    UNKNOWN = 'unknown'


def is_maintenance(html: bytes | str) -> bool:
    if isinstance(html, bytes):
        html = html.decode('utf-8', 'replace')
    if 'maintenance' not in html.lower():
        return False
    soup = BeautifulSoup(html, 'lxml')
    # A chapter or a future-maintenance banner is still a usable page.
    if soup.select_one('#workskin, #chapters'):
        return False
    title = soup.title.get_text(' ', strip=True).lower() if soup.title else ''
    headings = ' '.join(node.get_text(' ', strip=True) for node in soup.select('h1, h2')).lower()
    main = soup.select_one('#main') or soup.body or soup
    text = ' '.join(main.get_text(' ', strip=True).lower().split())
    return bool(('maintenance' in title or 'maintenance' in headings)
                and ('archive of our own' in title or 'ao3' in text)
                and re.search(r'(?:ao3|the archive|archive of our own) (?:is )?(?:temporarily |currently )?'
                              r'down for (?:scheduled )?maintenance', text))


def require_no_maintenance(html: bytes | str) -> None:
    if is_maintenance(html):
        raise AO3MaintenanceError('AO3 сейчас на техническом обслуживании.')


def _probe_http_status() -> AO3SiteStatus:
    # No account, browser, credentials or nested per-page recovery for this one probe.
    from src.sources.ao3_http import AO3Adapter, AO3Session
    try:
        with AO3Session() as session:
            session.trust_env = False
            session.mount('https://', AO3Adapter(max_retries=0))
            response = session.get('https://archiveofourown.org/', timeout=(8, 20))
            try:
                if response.status_code == 429:
                    raise AO3RateLimitError(response.headers, stage='status', transport='http')
                if is_maintenance(response.content):
                    return AO3SiteStatus.MAINTENANCE
                soup = BeautifulSoup(response.content, 'lxml')
                title = soup.title.get_text(' ', strip=True).lower() if soup.title else ''
                if (response.headers.get('cf-mitigated') == 'challenge'
                        or any(value in title for value in ('just a moment', 'shields are up', 'not a robot'))):
                    return AO3SiteStatus.CHALLENGED
                if (response.status_code == 200 and title.startswith('home | archive of our own')
                        and soup.select_one('#main')):
                    return AO3SiteStatus.AVAILABLE
                return AO3SiteStatus.UNKNOWN
            finally:
                response.close()
    except AO3RateLimitError:
        raise
    except Exception as error:
        logger.warning('ao3_status_probe_failed type=%s', type(error).__name__)
        return AO3SiteStatus.UNKNOWN


def probe_status(*, propagate_rate_limit: bool = False) -> AO3SiteStatus:
    try:
        result = _probe_http_status()
        if result in {AO3SiteStatus.UNKNOWN, AO3SiteStatus.CHALLENGED} and os.getenv('AO3_BROWSER_URL'):
            from src.sources.ao3_browser import probe_browser_status
            browser_result = probe_browser_status(propagate_rate_limit=True)
            if browser_result is not AO3SiteStatus.UNKNOWN:
                return browser_result
    except AO3RateLimitError:
        if propagate_rate_limit:
            raise
        return AO3SiteStatus.UNKNOWN
    return result
