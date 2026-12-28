"""Render a public Fikbooks page in a disposable browser context."""
import json
import sys
from urllib.parse import urlsplit

if __name__ == '__main__':
    sys.path.insert(0, '/app')

from browser.transport import allowed_url, native_transport
from src.sources.registry import FIKBOOKS_HOSTS, FIKBOOKS_PATH


def valid_target(url):
    if len(url) > 8192 or not allowed_url(url, FIKBOOKS_HOSTS) or '#' in url:
        return False
    parts = urlsplit(url)
    return parts.path == '/advanced' or bool(FIKBOOKS_PATH.fullmatch(parts.path) and not parts.query)


def render(browser, url):
    if not valid_target(url):
        raise ValueError('invalid_target')
    context = browser.new_context(service_workers='block', accept_downloads=False)
    page = context.new_page()
    status = navigations = 0

    def route(handler):
        nonlocal navigations
        request = handler.request
        if request.resource_type == 'document':
            navigations += 1
        if (request.method == 'GET' and navigations <= 3
                and allowed_url(request.url, FIKBOOKS_HOSTS)
                and (request.resource_type == 'script' or
                     request.resource_type == 'document' and request.url == url)):
            handler.continue_()
        else:
            handler.abort()

    def observe(response):
        nonlocal status
        if response.request.is_navigation_request() and response.frame == page.main_frame:
            status = response.status

    context.route('**/*', route)
    context.route_web_socket('**/*', lambda socket: socket.close())
    page.on('response', observe)
    try:
        page.goto(url, wait_until='commit', timeout=30000)
        if status == 200:
            page.locator('body').wait_for(state='visible', timeout=20000)
            page.wait_for_load_state('domcontentloaded', timeout=10000)
        if page.url != url or not valid_target(page.url):
            raise ValueError('unexpected_redirect')
        if status != 200:
            return {'http_status': status, 'error': 'rate_limited' if status == 429 else 'http_error'}
        return {'url': page.url, 'http_status': status, 'html': page.content()}
    finally:
        context.close()


def run(url):
    from playwright.sync_api import sync_playwright
    with native_transport(FIKBOOKS_HOSTS) as proxy, sync_playwright() as pw:
        with pw.firefox.launch(
            executable_path='/opt/camoufox/camoufox-bin', headless=False, proxy={'server': proxy},
            firefox_user_prefs={'network.trr.mode': 5, 'network.dns.disablePrefetch': True,
                                'network.prefetch-next': False, 'network.http.http3.enable': False,
                                'media.peerconnection.enabled': False},
        ) as browser:
            return render(browser, url)


if __name__ == '__main__':
    target = sys.argv[1]
    try:
        result = run(target)
    except Exception:
        result = {'error': 'browser_failed'}
    print(json.dumps({'work_id': target, **result}, ensure_ascii=False))
