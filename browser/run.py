"""Fresh anonymous browser for one public work with bounded challenge handling."""

import json
from pathlib import Path
import re
import sys
import time
from urllib.parse import urlsplit

sys.path.insert(0, '/app')

from camoufox import DefaultAddons
from camoufox.sync_api import Camoufox
from playwright.sync_api import Error, TimeoutError as BrowserTimeout

from browser.transport import HOSTS, allowed_url, native_transport
from browser.cloudflare import CloudflareGuard

MAX_BYTES = 16 * 1024 * 1024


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
    with native_transport() as proxy, Camoufox(
        executable_path='/opt/camoufox/camoufox-bin', headless=False, geoip=False,
        block_webrtc=True, exclude_addons=list(DefaultAddons), timeout=60000,
        proxy={'server': proxy}, firefox_user_prefs={
            'network.trr.mode': 5, 'network.dns.disablePrefetch': True,
            'network.prefetch-next': False, 'network.http.http3.enable': False},
    ) as browser:
        context = browser.new_context(service_workers='block', accept_downloads=True)
        count = 0
        def route(handler):
            nonlocal count
            request = handler.request
            count += 1
            if count > 200 or not allowed_url(request.url):
                return handler.abort()
            parts = urlsplit(request.url)
            if request.is_navigation_request() and request.frame == page.main_frame:
                target_allowed = (parts.path == '/' if status_probe else bool(
                    re.fullmatch(rf'/works/{identifier}(?:/navigate)?/?', parts.path)
                    or parts.path.startswith(f'/downloads/{identifier}/') and parts.path.endswith('.html')))
                if (parts.hostname not in HOSTS - {'challenges.cloudflare.com'}
                        or not (target_allowed or parts.path.startswith('/cdn-cgi/'))):
                    return handler.abort()
            if request.method not in {'GET', 'HEAD'} and not (
                    parts.hostname == 'challenges.cloudflare.com' or parts.path.startswith('/cdn-cgi/')):
                return handler.abort()
            handler.continue_()
        context.route('**/*', route)
        context.route_web_socket('**/*', lambda websocket: websocket.close())
        page = context.new_page()
        page.set_default_timeout(12000)
        page_status = 0
        def record_status(response):
            nonlocal page_status
            if response.request.is_navigation_request() and response.request.frame == page.main_frame:
                page_status = response.status
        page.on('response', record_status)
        guard = CloudflareGuard(page, deadline, events)
        downloads = []
        page.on('download', lambda download: downloads.append(download))
        navigation_failure = None

        def navigate(url, stage):
            nonlocal navigation_failure, page_status
            navigation_failure = None
            page_status = 0
            try:
                remaining_ms = int((deadline - time.monotonic()) * 1000)
                if remaining_ms <= 0:
                    raise BrowserFailure('navigation_timeout', stage)
                response = page.goto(url, wait_until='domcontentloaded', timeout=min(60000, remaining_ms))
                if not guard.wait(stage, complete=lambda: bool(downloads)):
                    raise BrowserFailure('browser_challenge', stage)
                status = guard.status or (response.status if response else 0)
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
                if status == 429:
                    raise RateLimited(guard.retry_after or (response.headers.get('retry-after', '') if response else ''), stage)
                if status in {401, 404}:
                    raise BrowserFailure(f'http_{status}', stage)
                if status == 403:
                    if not guard.challenged:
                        raise BrowserFailure('http_403', stage)
                    navigation_failure = 'browser_challenge'
            except Error as error:
                # A file download interrupts navigation by design; the download event owns the result.
                if not downloads:
                    navigation_failure = ('navigation_timeout' if isinstance(error, BrowserTimeout)
                                          else 'navigation_error')
                    return False
            return True

        if status_probe:
            navigate(origin, 'status')
            try:
                page.wait_for_function("document.title.toLowerCase().startsWith('home | archive of our own') && !!document.querySelector('#main')",
                                       timeout=12000)
            except BrowserTimeout:
                pass
            available = page.evaluate("document.title.toLowerCase().startsWith('home | archive of our own') && !!document.querySelector('#main')")
            return {'work_id': 'status', 'status': 'available' if available and page_status == 200 else 'unknown'}

        navigate(origin + '?view_full_work=true&view_adult=true', 'full_work')
        try:
            page.locator('#workskin h2.title').wait_for(timeout=12000)
        except BrowserTimeout:
            pass
        document = work_document(page)
        if document and complete(page):
            return {'work_id': identifier, 'page': document, 'download': ''}
        # Reuse the public work metadata for the HTML export, even if the text is incomplete.
        if not document or not page.locator('dd.chapters').count():
            navigate(origin + '?view_adult=true', 'work_page')
            try:
                page.locator('#workskin h2.title').wait_for(timeout=12000)
            except BrowserTimeout:
                raise BrowserFailure(navigation_failure or 'work_page_incomplete', 'work_page') from None
            document = work_document(page)
            if document and complete(page):
                return {'work_id': identifier, 'page': document, 'download': ''}
        # No work metadata means login/private/mystery/challenge, never a reason to request a file.
        if not document or not page.locator('dd.chapters').count():
            raise BrowserFailure('missing_work_metadata', 'work_page')
        links = page.locator('li.download a[href]').evaluate_all('(links) => links.map(link => link.href)')
        target = next((link for link in links if allowed_url(link)
                       and urlsplit(link).path.startswith(f'/downloads/{identifier}/')
                       and urlsplit(link).path.endswith('.html')), None)
        if target is None:
            # Official routes identify a work by ID; the filename is cosmetic.
            target = f'https://archiveofourown.org/downloads/{identifier}/work.html'
        navigate(target, 'html_export')
        if not downloads:
            # Some responses are inline HTML, rather than attachments.
            if page_status == 200 and urlsplit(page.url).path.startswith(f'/downloads/{identifier}/'):
                html = page.content()
                return {'work_id': identifier, 'page': document, 'download': html}
            raise BrowserFailure(navigation_failure or 'html_export_unavailable', 'html_export')
        download = downloads[-1]
        parts = urlsplit(download.url)
        if (not allowed_url(download.url) or not parts.path.startswith(f'/downloads/{identifier}/')
                or not parts.path.endswith('.html')):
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
