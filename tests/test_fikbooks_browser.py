import json
from io import BytesIO
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from bs4 import BeautifulSoup

from browser.fikbooks import valid_target
from browser.server import Handler, SearchHandler
from src.sources import fikbooks
from src.sources.discovery import SEARCH_SOURCES, search_works


ROOT = 'https://fikbooks.ru/readfic/277320'
SEARCH = 'https://fikbooks.ru/advanced?filter_name=Title'
STUB = '<script>/* document.cookie location.reload */</script><body></body>'


def response(html, url=ROOT):
    result = BytesIO(html.encode())
    result.status = 200
    result.geturl = lambda: url
    return result


@patch.dict('os.environ', FICBOOK_SEARCH_BROWSER_URL='http://ficbook-search-browser:8000')
class FikbooksRenderingTests(TestCase):
    def test_gateway_only_dispatches_valid_fikbooks_requests_to_search_worker(self):
        with patch('browser.server.download', return_value=b'{}') as download:
            for handler, url, status in ((Handler, ROOT, 404), (SearchHandler, ROOT + '/login', 400),
                                         (SearchHandler, SEARCH, 200)):
                request = object.__new__(handler)
                request.path = '/render/fikbooks?' + urlencode({'url': url})
                request.respond = Mock()
                request.do_GET()
                request.respond.assert_called_once_with(status, b'{}')
            download.assert_called_once_with(SEARCH, fikbooks=True)

    def test_worker_targets(self):
        for url in (ROOT, ROOT + '/1235609', SEARCH):
            self.assertTrue(valid_target(url))
        for url in ('http://fikbooks.ru/advanced', 'https://fikbooks.ru.example/advanced',
                    'https://ficbook.net/advanced', ROOT + '?url=x', ROOT + '/login',
                    'https://fikbooks.ru:444/advanced', 'https://user@fikbooks.ru/advanced'):
            self.assertFalse(valid_target(url))

    def test_only_empty_reload_document_on_success(self):
        with patch.object(fikbooks, '_render') as render:
            for html, status in ((STUB, 403), (STUB, 429), (STUB + '<p>Title</p>', 200),
                                 ('<body></body>', 200), ('<script>reload</script>', 200)):
                soup = BeautifulSoup(html, 'lxml')
                self.assertIs(fikbooks.render_if_needed(soup, ROOT, status), soup)
            render.assert_not_called()

    def test_download_renders_index_and_chapter(self):
        client = fikbooks.FikbooksClient(0)
        index = ('<h1 class="article-header__name">Title</h1>'
                 '<div id="parts"><a class="part-item__link" href="/readfic/277320/1">One</a></div>')
        chapter = '<div class="article-parts"><div class="article-parts__description">Text</div></div>'
        with patch.object(client._opener, 'open', side_effect=[response(STUB), response(STUB)]), \
                patch.object(fikbooks, 'build_opener') as opener:
            opener.return_value.open.side_effect = [
                response(json.dumps(dict(work_id=url, url=url, html=html, http_status=200)))
                for url, html in ((ROOT, index), (ROOT + '/1', chapter))]
            story = client.download(ROOT)
            self.assertEqual(story.title, 'Title')
            self.assertIn('Text', story.chapters[0].html)

    def test_search_preserves_query(self):
        html = '<div class="card-item__name"><a href="/readfic/405475">Title</a></div>'
        with patch('src.sources.discovery.build_safe_opener') as opener, patch.object(fikbooks, '_render') as render:
            opener.return_value.open.return_value = response(STUB, SEARCH)
            render.return_value = BeautifulSoup(html, 'lxml')
            result = search_works(SEARCH_SOURCES['fikbooks'], 'Title', {})
            render.assert_called_once_with(SEARCH)
            self.assertEqual(result.works[0].url, 'https://fikbooks.ru/readfic/405475')

    def test_repeated_stub_or_unexpected_url_fails_without_retry(self):
        client = fikbooks.FikbooksClient(0)
        valid = ('<h1 class="article-header__name">Title</h1>'
                 '<div class="article-parts__description">Text</div>')
        for url, html in ((ROOT, STUB), ('https://example.org/', valid)):
            with patch.object(client._opener, 'open', return_value=response(STUB)), \
                    patch.object(fikbooks, 'build_opener') as opener:
                opener.return_value.open.return_value = response(json.dumps(
                    dict(work_id=ROOT, url=url, http_status=200, html=html)))
                with self.assertRaises(fikbooks.FikbooksError):
                    client.preview(ROOT)
                opener.return_value.open.assert_called_once()
