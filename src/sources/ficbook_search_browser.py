"""Search recovery using the private Ficbook browser service."""
import json
import logging
import os
from html import escape
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import build_opener, ProxyHandler, HTTPRedirectHandler
from bs4 import BeautifulSoup
from src.core.limits import read_bounded, request_timeout

logger = logging.getLogger(__name__)


class SearchBrowserError(Exception):
    def __init__(self, reason):
        self.reason = reason
        messages = {
            'rate_limited': 'Ficbook временно ограничил частоту поиска. Повтори запрос позже. Фильтры сохранены.',
            'unrecognized_results': 'Страница Ficbook открылась, но выдача не распознана. Фильтры сохранены.',
        }
        super().__init__(messages.get(reason, 'Браузерный поиск Ficbook не завершился. Фильтры сохранены.'))


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise SearchBrowserError('unexpected_redirect')


def read_search(url, allowed):
    endpoint = os.getenv('FICBOOK_SEARCH_BROWSER_URL', '').rstrip('/')
    if endpoint not in {'http://ficbook-search-browser:8000', 'http://127.0.0.1:18081'}:
        raise SearchBrowserError('browser_unavailable')
    try:
        try:
            response = build_opener(ProxyHandler({}), NoRedirect()).open(
                endpoint + '/search/ficbook?' + urlencode({'url': url}), timeout=request_timeout(160))
        except HTTPError as error:
            if error.code == 503:
                error.close()
                raise SearchBrowserError('busy') from None
            response = error
        with response:
            data = json.loads(read_bounded(response, max_bytes=1024 * 1024))
    except (OSError, URLError, ValueError):
        raise SearchBrowserError('browser_unavailable') from None
    if not isinstance(data, dict) or data.get('work_id') != url:
        raise SearchBrowserError('invalid_worker_response')
    reason = data.get('error')
    known = {'rate_limited', 'http_error', 'browser_challenge', 'unrecognized_results', 'timeout', 'browser_failed', 'busy'}
    logger.info('ficbook_search_browser stage=results reason=%s http_status=%s duration_ms=%s',
                reason if reason in known else 'completed' if not reason else 'unknown',
                data.get('http_status') if type(data.get('http_status')) is int else 0,
                data.get('duration_ms') if type(data.get('duration_ms')) is int else 0)
    if reason:
        raise SearchBrowserError(reason if reason in known else 'browser_failed')
    effective = data.get('url', '')
    if not isinstance(effective, str) or not allowed(effective):
        raise SearchBrowserError('unexpected_redirect')
    if not isinstance(data.get('items'), list) or not isinstance(data.get('pages'), list):
        raise SearchBrowserError('invalid_worker_response')
    fragments = ['<main>']
    for item in data['items'][:500]:
        if not isinstance(item, dict) or not all(isinstance(item.get(key), str) for key in ('title', 'url')):
            raise SearchBrowserError('invalid_worker_response')
        fragments.append('<a class="fanfic-inline-title" href="' + escape(item['url'], quote=True) + '">' +
                         escape(item['title']) + '</a>')
    if not data['items']:
        if data.get('empty') is not True:
            raise SearchBrowserError('unrecognized_results')
        fragments.append('<p>Ничего не найдено</p>')
    fragments.append('<ul class="pagination">')
    for page in data['pages'][:50]:
        if isinstance(page, str) and allowed(page):
            fragments.append('<li><a href="' + escape(page, quote=True) + '">Следующая</a></li>')
    fragments.append('</ul></main>')
    return BeautifulSoup(''.join(fragments), 'lxml'), effective
