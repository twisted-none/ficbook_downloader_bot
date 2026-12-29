"""Fresh anonymous browser for one public work with bounded challenge handling."""

from contextlib import closing
import json
from pathlib import Path
import re
import sys
import time
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, '/app')

from playwright.sync_api import Error, TimeoutError as BrowserTimeout, sync_playwright

from browser.transport import HOSTS, allowed_url, native_transport

MAX_BYTES = 16 * 1024 * 1024


def adult_prompt(page, identifier):
    # Ignore links in the work itself. Only follow AO3's own consent action for this work.
    target = page.evaluate(r"""() => {
        const main = document.querySelector('#main');
        if (!main || main.querySelector('#workskin, #chapters') ||
            !main.textContent.includes('This work could have adult content')) return null;
        const link = [...main.querySelectorAll('a[href]')].find(a =>
            !a.closest('.userstuff') && /^yes,\s*continue$/i.test(a.textContent.trim()));
        return link ? link.href : '';
    }""")
    if target is None:
        return False
    parts = urlsplit(target)
    if (parts.scheme != 'https' or parts.netloc not in {'archiveofourown.org', 'www.archiveofourown.org'}
            or parts.path.rstrip('/') != f'/works/{identifier}'
            or parse_qs(parts.query).get('view_adult') != ['true']):
        raise BrowserFailure('invalid_adult_prompt', 'adult_consent')
    return True


class Maintenance(Exception):
    pass


class RateLimited(Exception):
    def __init__(self, retry_after, stage):
        self.retry_after = retry_after
        self.stage = stage


class BrowserFailure(Exception):
    def __init__(self, reason, stage):
        self.reason = reason
        self.stage = stage


def work_document(page):
    return page.evaluate('''() => {
      const root = document.querySelector('#main');
      if (!root || !root.querySelector('#workskin h2.title')) return '';
      const copy = root.cloneNode(true);
      copy.querySelectorAll('script, style, iframe, form, input, button, img, video, audio, svg, link')
          .forEach(node => node.remove());
      return copy.outerHTML;
    }''')


def complete(page):
    return page.evaluate('''() => {
      const text = document.querySelector('dd.chapters')?.textContent.trim() || '';
      const match = text.match(/^([\\d,]+)\\/([\\d,]+|\\?)$/);
      const root = document.querySelector('#chapters');
      if (!root || !match) return false;
      const expected = Number(match[1].replaceAll(',', ''));
      let groups = [...root.querySelectorAll(':scope > .chapter')];
      if (!groups.length && expected === 1) groups = [root];
      return groups.length === expected && groups.every(group => {
        const bodies = group.querySelectorAll(':scope > .userstuff');
        return bodies.length === 1 && bodies[0].textContent.trim();
      });
    }''')


def run(identifier, events=None):
    deadline = time.monotonic() + 140
    status_probe = identifier == 'status'
    origin = 'https://archiveofourown.org/' if status_probe else f'https://archiveofourown.org/works/{identifier}'
    with native_transport() as proxy, sync_playwright() as playwright, closing(playwright.firefox.launch(
        executable_path='/opt/camoufox/camoufox-bin', headless=False, timeout=60000,
        proxy={'server': proxy}, firefox_user_prefs={
            'network.trr.mode': 5, 'network.dns.disablePrefetch': True,
            'network.prefetch-next': False, 'network.http.http3.enable': False},
    )) as browser:
        context = browser.new_context(service_workers='block', accept_downloads=True, java_script_enabled=False)
        count = 0
        retry_after = None
        challenged = False

        def login_url(url):
            parts = urlsplit(url)
            return (parts.scheme == 'https' and parts.netloc.lower() in {'archiveofourown.org', 'www.archiveofourown.org'}
                    and parts.path.rstrip('/') == '/users/login')

        def export_url(url):
            parts = urlsplit(url)
            return (allowed_url(url) and parts.hostname in {'archiveofourown.org', 'download.archiveofourown.org'}
                    and re.fullmatch(rf'/downloads/{identifier}/[^/]+\.html', parts.path, re.I)
                    and not re.search(r'%2f|%5c', parts.path, re.I))

        def route(handler):
            nonlocal count
            request = handler.request
            if (request.resource_type != 'document' or request.method != 'GET'
                    or not request.is_navigation_request() or request.frame != page.main_frame):
                return handler.abort()
            count += 1
            if retry_after is not None or challenged or count > 8 or not allowed_url(request.url):
                return handler.abort()
            parts = urlsplit(request.url)
            target_allowed = (parts.path == '/' if status_probe else
                              parts.path.rstrip('/') == f'/works/{identifier}'
                              or export_url(request.url) or login_url(request.url))
            if parts.hostname not in HOSTS - {'challenges.cloudflare.com'} or not target_allowed:
                return handler.abort()
            handler.continue_()
        context.route('**/*', route)
        context.route_web_socket('**/*', lambda websocket: websocket.close())
        page = context.new_page()
        page.set_default_timeout(12000)
        page_status = 0
        def record_status(response):
            nonlocal page_status, retry_after, challenged
            if response.status == 429 and retry_after is None:
                retry_after = response.headers.get('retry-after', '')[:128]
            if response.request.is_navigation_request() and response.request.frame == page.main_frame:
                page_status = response.status
                challenged |= response.headers.get('cf-mitigated', '').lower() == 'challenge'
        page.on('response', record_status)
        downloads = []
        page.on('download', lambda download: downloads.append(download))
        navigation_failure = None

        def check_response(stage):
            if retry_after is not None:
                raise RateLimited(retry_after, stage)
            if challenged:
                raise BrowserFailure('browser_challenge', stage)

        def navigate(url, stage):
            nonlocal navigation_failure, page_status
            check_response(stage)
            navigation_failure = None
            page_status = 0
            try:
                remaining_ms = int((deadline - time.monotonic()) * 1000)
                if remaining_ms <= 0:
                    raise BrowserFailure('navigation_timeout', stage)
                response = page.goto(url, wait_until='domcontentloaded', timeout=min(60000, remaining_ms))
                check_response(stage)
                if page.title().strip().lower().startswith(('just a moment', 'attention required! | cloudflare',
                                                            'shields are up', 'not a robot', 'подождите...')):
                    raise BrowserFailure('browser_challenge', stage)
                status = page_status or (response.status if response else 0)
                if page.evaluate('''() => {
                  if (document.querySelector('#workskin, #chapters')) return false;
                  const title = document.title.toLowerCase();
                  const headings = [...document.querySelectorAll('h1,h2')].map(n => n.textContent).join(' ').toLowerCase();
                  const text = (document.querySelector('#main') || document.body)?.textContent.toLowerCase().replace(/\\s+/g,' ') || '';
                  return (title.includes('maintenance') || headings.includes('maintenance')) &&
                    (title.includes('archive of our own') || text.includes('ao3')) &&
                    /(?:ao3|the archive|archive of our own) (?:is )?(?:temporarily |currently )?down for (?:scheduled )?maintenance/.test(text);
                }'''):
                    raise Maintenance()
                if status in {401, 403, 404, 410}:
                    raise BrowserFailure(f'http_{status}', stage)
                if status != 200:
                    raise BrowserFailure('navigation_error', stage)
                check_response(stage)
                if not status_probe and login_url(page.url):
                    raise BrowserFailure('login_required', stage)
            except Error as error:
                check_response(stage)
                if page_status in {401, 403, 404, 410}:
                    raise BrowserFailure(f'http_{page_status}', stage) from None
                # A file download interrupts navigation by design; the download event owns the result.
                if not downloads:
                    navigation_failure = ('navigation_timeout' if isinstance(error, BrowserTimeout)
                                          else 'navigation_error')
                    raise BrowserFailure(navigation_failure, stage) from None
            return True

        if status_probe:
            navigate(origin, 'status')
            available = page.evaluate("document.title.toLowerCase().startsWith('home | archive of our own') && !!document.querySelector('#main')")
            check_response('status')
            return {'work_id': 'status', 'status': 'available' if available and page_status == 200 else 'unknown'}

        confirmed = False

        def open_work(url, stage):
            nonlocal confirmed
            navigate(url, stage)
            if adult_prompt(page, identifier):
                if confirmed:
                    raise BrowserFailure('repeated_adult_prompt', 'adult_consent')
                confirmed = True
                # Use the same context and the validated GET action, dropping unrelated parameters.
                navigate(origin + '?view_adult=true', 'adult_consent')
                if adult_prompt(page, identifier):
                    raise BrowserFailure('repeated_adult_prompt', 'adult_consent')

        open_work(origin + '?view_adult=true&view_full_work=true', 'full_work')
        document = work_document(page)
        check_response('full_work')
        if document and complete(page):
            return {'work_id': identifier, 'page': document, 'download': ''}
        # Reuse the public work metadata for the HTML export, even if the text is incomplete.
        if not document or not page.locator('dd.chapters').count():
            open_work(origin + '?view_adult=true', 'work_page')
            document = work_document(page)
            check_response('work_page')
            if document and complete(page):
                return {'work_id': identifier, 'page': document, 'download': ''}
        # No work metadata means login/private/mystery/challenge, never a reason to request a file.
        if not document or not page.locator('dd.chapters').count():
            raise BrowserFailure('missing_work_metadata', 'work_page')
        links = page.locator('li.download a[href]').evaluate_all(
            "(links) => links.filter(link => !link.closest('.userstuff')).map(link => link.href)")
        target = next((link for link in links if export_url(link)), None)
        if target is None:
            raise BrowserFailure('html_export_unavailable', 'html_export')
        navigate(target, 'html_export')
        if not downloads:
            # Some responses are inline HTML, rather than attachments.
            if page_status == 200 and export_url(page.url):
                html = page.content()
                return {'work_id': identifier, 'page': document, 'download': html}
            raise BrowserFailure(navigation_failure or 'html_export_unavailable', 'html_export')
        download = downloads[-1]
        if not export_url(download.url):
            download.cancel()
            raise BrowserFailure('unexpected_download', 'html_export')
        path = Path(download.path())
        if path.stat().st_size > MAX_BYTES:
            raise BrowserFailure('response_too_large', 'html_export')
        return {'work_id': identifier, 'page': document, 'download': path.read_text(encoding='utf-8')}


if __name__ == '__main__':
    identifier = sys.argv[1] if len(sys.argv) == 2 else ''
    if identifier != 'status' and not re.fullmatch(r'[1-9][0-9]{0,15}', identifier):
        raise SystemExit(2)
    events = []
    try:
        bundle = run(identifier, events)
    except Maintenance:
        bundle = {'work_id': identifier, 'maintenance': True}
    except RateLimited as error:
        bundle = {'work_id': identifier, 'rate_limited': True, 'retry_after': error.retry_after, 'stage': error.stage}
    except BrowserFailure as error:
        bundle = {'work_id': identifier, 'error': error.reason, 'stage': error.stage}
    bundle['cloudflare'] = events
    result = json.dumps(bundle, ensure_ascii=False).encode('utf-8')
    if len(result) > MAX_BYTES:
        raise SystemExit(3)
    sys.stdout.buffer.write(result)
