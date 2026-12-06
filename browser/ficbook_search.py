"""Public Ficbook search in an ephemeral Docker browser."""
import json
import re
import sys
import time
from urllib.error import URLError
sys.path.insert(0, '/app')
from camoufox import DefaultAddons
from camoufox.sync_api import Camoufox
from playwright.sync_api import Error as BrowserError
from browser.transport import allowed_url, native_transport
from browser.cloudflare import CloudflareGuard
from src.sources.safe_http import require_https_url

HOSTS = frozenset({'ficbook.net', 'www.ficbook.net'})
SEARCH_RESOURCE_HOSTS = HOSTS | {'static.ficbook.net', 'challenges.cloudflare.com'}
SELECTOR = '.fanfic-inline-title a[href], a.fanfic-inline-title[href], .fanfic-block h3 a[href], article h3 a[href]'


def search_url(url):
    parts = require_https_url(url, HOSTS)
    if len(url) > 8192 or not re.fullmatch(r'/find(?:-fanfics-[0-9]{1,20})?/?', parts.path):
        raise ValueError('invalid_search_url')
    return url


def run(url, events=None):
    search_url(url)
    started = time.monotonic()
    status = 0
    with native_transport(SEARCH_RESOURCE_HOSTS) as proxy, Camoufox(
        executable_path='/opt/camoufox/camoufox-bin', headless=False, geoip=False,
        block_webrtc=True, exclude_addons=list(DefaultAddons), timeout=60000,
        proxy={'server': proxy}, firefox_user_prefs={
            'network.trr.mode': 5, 'network.dns.disablePrefetch': True,
            'network.prefetch-next': False, 'network.http.http3.enable': False},
    ) as browser:
        context = browser.new_context(service_workers='block', accept_downloads=False)
        requests = 0

        def route(handler):
            nonlocal requests
            requests += 1
            if requests > 250 or not allowed_url(handler.request.url, SEARCH_RESOURCE_HOSTS):
                handler.abort()
            else:
                handler.continue_()

        context.route('**/*', route)
        context.route_web_socket('**/*', lambda socket: socket.close())

        def observe(response):
            nonlocal status
            if response.frame == page.main_frame and response.request.is_navigation_request():
                status = response.status

        page = context.new_page()
        page.on('response', observe)
        guard = CloudflareGuard(page, started + 135, events)
        page.goto(url, wait_until='domcontentloaded', timeout=45000)
        if not guard.wait('search'):
            return {'error': 'browser_challenge', 'http_status': guard.status}
        deadline = started + 135
        while time.monotonic() < deadline:
            try:
                search_url(page.url)
                if status == 429:
                    return {'error': 'rate_limited', 'http_status': status}
                if guard.active():
                    if not guard.wait('search'):
                        return {'error': 'browser_challenge', 'http_status': guard.status}
                    continue
                if status in {401, 403, 404}:
                    return {'error': 'http_error', 'http_status': status}
                data = page.evaluate(r"""selector => {
                    const root = document.querySelector('#result') || document.querySelector('main') || document;
                    const items = [...root.querySelectorAll(selector)].filter(a => !a.closest('header, footer, aside, .recommendations, .recommended-fanfics')).map(a => ({title: a.textContent.trim().slice(0,240), url: a.href}));
                    const pages = [...root.querySelectorAll('.pagination a[href], a[rel="next"]')].map(a => a.href);
                    const empty = /ничего не найдено|работы не найдены|по (?:вашему|твоему) запросу.{0,60}не найден[оы]|0\s+(?:работ|фанфиков)/i.test(root.textContent || '');
                    return {items: items.slice(0,500), pages: pages.slice(0,50), empty};
                }""", SELECTOR)
                items = {}
                for item in data['items']:
                    try:
                        parts = require_https_url(item['url'], HOSTS)
                        if re.fullmatch(r'/readfic/(?:[0-9]+|[0-9a-fA-F-]{36})/?', parts.path) and item['title']:
                            items[item['url']] = item
                    except (ValueError, URLError):
                        continue
                if status == 200 and (items or data['empty']):
                    return {'items': list(items.values()), 'pages': data['pages'], 'empty': not items,
                            'url': page.url, 'http_status': status}
                page.wait_for_timeout(1000)
            except BrowserError as error:
                if 'Execution context was destroyed' not in str(error):
                    raise
                # A page navigation can replace the DOM while it is being read.
                time.sleep(.5)
        return {'error': 'unrecognized_results', 'http_status': status}


if __name__ == '__main__':
    started = time.monotonic()
    events = []
    try:
        result = run(sys.argv[1], events)
    except Exception as error:
        result = {'error': 'timeout' if type(error).__name__ == 'TimeoutError' else 'browser_failed',
                  'error_type': type(error).__name__}
    result['cloudflare'] = events
    result['work_id'] = sys.argv[1]
    result['duration_ms'] = round((time.monotonic() - started) * 1000)
    sys.stdout.write(json.dumps(result, ensure_ascii=False))
