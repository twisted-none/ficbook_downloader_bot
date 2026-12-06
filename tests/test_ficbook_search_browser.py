import json
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit
from bs4 import BeautifulSoup
from src.sources.ficbook_search_browser import read_search, SearchBrowserError
from src.sources.discovery import _results, _FICBOOK_WORK, _WORK_SELECTORS, FICBOOK_HOSTS

URL = 'https://ficbook.net/find?title=Test'


class SearchBrowserTests(unittest.TestCase):
    def read(self, data, allowed=lambda url: url == URL):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read = Mock(side_effect=[json.dumps(data).encode(), b''])
        with (patch.dict('os.environ', {'FICBOOK_SEARCH_BROWSER_URL': 'http://ficbook-search-browser:8000'}),
              patch('src.sources.ficbook_search_browser.build_opener') as opener,
              patch('src.sources.ficbook_search_browser.read_bounded', return_value=json.dumps(data).encode())):
            opener.return_value.open.return_value = response
            return read_search(URL, allowed)

    def test_browser_results_use_existing_work_validation(self):
        data = dict(work_id=URL, url=URL, items=[
            dict(title='Work', url='https://ficbook.net/readfic/123'),
            dict(title='Bad', url='https://evil.invalid/readfic/123'),
            dict(title='Duplicate', url='https://ficbook.net/readfic/123')],
            pages=[], empty=False)
        soup, effective = self.read(data)
        works = list(_results(soup, effective, FICBOOK_HOSTS, _FICBOOK_WORK, _WORK_SELECTORS))
        self.assertEqual(len({work.url for work in works}), 1)
        self.assertEqual(works[0].title, 'Work')

    def test_empty_requires_explicit_confirmation(self):
        with self.assertRaises(SearchBrowserError):
            self.read(dict(work_id=URL, url=URL, items=[], pages=[], empty=False))
        soup, _ = self.read(dict(work_id=URL, url=URL, items=[], pages=[], empty=True))
        self.assertIn('Ничего не найдено', soup.get_text())

    def test_challenge_and_unknown_worker_are_rejected(self):
        with self.assertRaises(SearchBrowserError) as caught:
            self.read(dict(work_id=URL, error='browser_challenge'))
        self.assertEqual(caught.exception.reason, 'browser_challenge')
        with self.assertRaises(SearchBrowserError):
            self.read(dict(work_id='different', items=[], pages=[]))

    def test_redirect_must_preserve_search(self):
        with self.assertRaises(SearchBrowserError):
            self.read(dict(work_id=URL, url='https://ficbook.net/login', items=[], pages=[], empty=True))


class SearchGatewayTests(unittest.TestCase):
    def test_gateway_only_accepts_supported_search_urls(self):
        import threading
        from http.server import ThreadingHTTPServer
        from urllib.request import urlopen
        from urllib.error import HTTPError
        from urllib.parse import urlencode
        from browser.server import SearchHandler

        server = ThreadingHTTPServer(('127.0.0.1', 18081), SearchHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        bundle = dict(work_id=URL, url=URL, items=[dict(title='Work', url='https://ficbook.net/readfic/123')],
                      pages=[], empty=False)
        with (patch('browser.server.download', return_value=json.dumps(bundle).encode()) as download,
              patch.dict('os.environ', {'FICBOOK_SEARCH_BROWSER_URL': 'http://127.0.0.1:18081'})):
            soup, effective = read_search(URL, lambda url: url == URL)
            self.assertEqual(effective, URL)
            self.assertEqual(soup.select_one('a')['href'], 'https://ficbook.net/readfic/123')
            download.assert_called_once_with(URL, search=True)
            for url in ('https://evil.invalid/find', 'https://ficbook.net/login', 'http://ficbook.net/find'):
                with self.assertRaises(HTTPError) as caught:
                    urlopen('http://127.0.0.1:18081/search/ficbook?' + urlencode({'url': url}))
                self.assertEqual(caught.exception.code, 400)
            download.assert_called_once()

    def test_ao3_starts_while_ficbook_search_slot_is_busy(self):
        from browser.server import Handler, SearchHandler, SEARCH_SLOT

        def handler(cls, path):
            instance = object.__new__(cls)
            instance.path = path
            instance.respond = Mock()
            return instance

        ao3 = handler(Handler, '/works/123')
        foreign_search = handler(Handler, '/search/ficbook')
        foreign_work = handler(SearchHandler, '/works/123')
        with SEARCH_SLOT, patch('browser.server.download', return_value=b'{"work_id":"123"}') as download:
            ao3.do_GET()
            foreign_search.do_GET()
            foreign_work.do_GET()
        ao3.respond.assert_called_once_with(200, b'{"work_id":"123"}')
        foreign_search.respond.assert_called_once_with(404, b'{}')
        foreign_work.respond.assert_called_once_with(404, b'{}')
        download.assert_called_once_with('123')


class SearchNavigationTests(unittest.TestCase):
    def test_navigation_during_dom_read_is_retried(self):
        import ast
        import contextlib
        from pathlib import Path
        import re
        import time
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        tree = ast.parse(Path('browser/ficbook_search.py').read_text(encoding='utf-8-sig'))
        run = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'run')
        page = MagicMock()
        page.url = URL
        page.main_frame = object()
        response = SimpleNamespace(frame=page.main_frame, status=200, headers={},
                                   request=SimpleNamespace(is_navigation_request=lambda: True))
        events = {}
        page.on.side_effect = lambda name, callback: events.update({name: callback})
        page.goto.side_effect = lambda *args, **kwargs: events['response'](response)

        class BrowserError(Exception):
            pass

        page.evaluate.side_effect = [
            BrowserError('Execution context was destroyed, most likely because of a navigation'),
            dict(items=[dict(title='Work', url='https://ficbook.net/readfic/123')], pages=[], empty=False),
        ]
        browser = MagicMock()
        browser.new_context.return_value.new_page.return_value = page
        manager = MagicMock()
        manager.__enter__.return_value = browser
        clock = SimpleNamespace(monotonic=time.monotonic, sleep=Mock())
        from urllib.error import URLError
        scope = dict(time=clock, search_url=lambda url: url, native_transport=lambda hosts: contextlib.nullcontext('proxy'),
                     Camoufox=Mock(return_value=manager), DefaultAddons=[], allowed_url=lambda url, hosts: True,
                     SELECTOR='a', require_https_url=lambda url, hosts: urlsplit(url), HOSTS=FICBOOK_HOSTS,
                     SEARCH_RESOURCE_HOSTS=FICBOOK_HOSTS, re=re, BrowserError=BrowserError, URLError=URLError)
        scope['CloudflareGuard'] = Mock(return_value=SimpleNamespace(wait=lambda stage: True, active=lambda: False))
        exec(compile(ast.Module(body=[run], type_ignores=[]), 'browser-test', 'exec'), scope)
        result = scope['run'](URL)
        self.assertEqual(len(result['items']), 1)
        self.assertEqual(page.evaluate.call_count, 2)
        clock.sleep.assert_called_once_with(.5)
