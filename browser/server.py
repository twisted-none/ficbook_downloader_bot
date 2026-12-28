"""Private bounded work-ID API. No credentials, arbitrary URLs or shared profiles."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
from urllib.parse import parse_qs, urlsplit

MAX_BYTES = 16 * 1024 * 1024
SLOT = threading.BoundedSemaphore(1)
SEARCH_SLOT = threading.BoundedSemaphore(1)


def download(identifier, *, search=False, fikbooks=False):
    script = 'fikbooks.py' if fikbooks else 'ficbook_search.py' if search else 'run.py'
    with tempfile.TemporaryDirectory(prefix='ao3-') as home, tempfile.TemporaryFile() as output:
        environment = {'PATH': '/opt/browser/bin:/usr/local/bin:/usr/bin:/bin', 'HOME': home,
                       'XDG_CACHE_HOME': home + '/cache', 'XDG_CONFIG_HOME': home + '/config',
                       'TMPDIR': home, 'PYTHONUNBUFFERED': '1', 'PYTHONDONTWRITEBYTECODE': '1'}
        process = subprocess.Popen([
            '/usr/bin/xvfb-run', '-a', '-s', '-screen 0 1440x1100x24 -nolisten tcp',
            '/opt/browser/bin/python', '-I', '/app/browser/' + script, identifier,
        ], stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL,
            env=environment, start_new_session=True)
        try:
            exit_code = process.wait(timeout=165)
            if exit_code or output.tell() > MAX_BYTES:
                reason = 'response_too_large' if exit_code == 3 or not exit_code else 'worker_exit'
                return json.dumps({'work_id': identifier, 'error': reason}).encode()
            output.seek(0)
            payload = output.read(MAX_BYTES + 1)
            result = json.loads(payload)
            for event in result.pop('cloudflare', [])[:40]:
                if (not isinstance(event, dict) or event.get('stage') not in {
                        'search', 'status', 'full_work', 'work_page', 'chapter_index', 'html_export'}
                        or event.get('event') not in {'started', 'clicked', 'completed', 'timeout'}):
                    continue
                diagnostic = {key: event[key] for key in ('stage', 'event')}
                for key in ('http_status', 'clicks', 'duration_ms'):
                    if type(event.get(key)) is int:
                        diagnostic[key] = event[key]
                print(json.dumps({'event': 'cloudflare', 'detail': diagnostic}), flush=True)
            if result.get('work_id') != identifier:
                raise ValueError('Unexpected work')
            return payload
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()


class Handler(BaseHTTPRequestHandler):
    search_only = False

    def setup(self):
        super().setup()
        self.connection.settimeout(180)

    def log_message(self, *args):
        pass  # No URL, user data, browser output or request headers in access logs.

    def respond(self, code, body):
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        if code == 429:
            limit = json.loads(body)
            retry_after = limit.get('retry_after')
            if isinstance(retry_after, str) and len(retry_after) <= 128 and '\r' not in retry_after and '\n' not in retry_after:
                self.send_header('Retry-After', retry_after)
            stage = limit.get('stage')
            if stage in ('status', 'full_work', 'work_page', 'chapter_index', 'html_export'):
                self.send_header('X-AO3-Stage', stage)
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == '/health':
            return self.respond(200, b'{"ok":true}')
        parts = urlsplit(self.path)
        fikbooks = parts.path == '/render/fikbooks'
        search = parts.path == '/search/ficbook' or fikbooks
        if search != self.search_only:
            return self.respond(404, b'{}')
        search_target = ''
        if search:
            query = parse_qs(parts.query)
            if set(query) != {'url'} or len(query['url']) != 1:
                return self.respond(400, b'{}')
            search_target = query['url'][0]
            if fikbooks:
                from browser.fikbooks import valid_target
                if not valid_target(search_target):
                    return self.respond(400, b'{}')
            target = urlsplit(search_target)
            if not fikbooks and (len(search_target) > 8192 or target.scheme != 'https'
                    or target.netloc not in {'ficbook.net', 'www.ficbook.net'}
                    or not re.fullmatch(r'/find(?:-fanfics-[0-9]{1,20})?/?', target.path)):
                return self.respond(400, b'{}')
        match = re.fullmatch(r'/works/([1-9][0-9]{0,15})', self.path)
        if not search and match is None and self.path != '/status':
            return self.respond(404, b'{}')
        slot = SEARCH_SLOT if search else SLOT
        if not slot.acquire(timeout=15 if fikbooks else 0):
            return self.respond(503, b'{"error":"busy"}')
        try:
            if fikbooks:
                payload = download(search_target, fikbooks=True)
            elif search:
                payload = download(search_target, search=True)
            else:
                payload = download('status' if self.path == '/status' else match[1])
            result = json.loads(payload)
            if search and not fikbooks:
                print(json.dumps({'event': 'ficbook_search_browser', 'stage': 'results',
                                  'reason': result.get('error', 'completed'),
                                  'http_status': result.get('http_status', 0),
                                  'duration_ms': result.get('duration_ms', 0),
                                  'results': len(result.get('items', [])), 'error_type': result.get('error_type', '')}), flush=True)
            code = 409 if result.get('maintenance') is True else 200
            if result.get('rate_limited') is True or search and result.get('error') == 'rate_limited':
                code = 429
            elif result.get('error'):
                code = 502
            self.respond(code, payload)
        except subprocess.TimeoutExpired:
            try:
                self.respond(502, b'{"error":"timeout"}')
                self.wfile.flush()
            finally:
                # Firefox may create a separate process group. Ending PID 1's child
                # lets Docker reap the whole cgroup before restart, including those processes.
                os._exit(1)
        except ValueError:
            self.respond(502, b'{"error":"invalid_worker_response"}')
        except OSError:
            self.respond(502, b'{"error":"worker_start_error"}')
        finally:
            slot.release()


class SearchHandler(Handler):
    search_only = True


if __name__ == '__main__':
    sys.path.insert(0, '/app')
    handler = SearchHandler if os.getenv('BROWSER_SERVICE') == 'ficbook-search' else Handler
    ThreadingHTTPServer(('0.0.0.0', 8000), handler).serve_forever()
