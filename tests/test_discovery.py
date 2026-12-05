import unittest
import json
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qsl, urlencode, urlsplit

from bs4 import BeautifulSoup

from src.bot.discovery import ResultsView, _page
from src.bot.ficbook_search import Form, _edit, _render
from src.sources.catalog_filters import CATALOG_GROUPS, catalog_params
from src.sources.discovery import (FicbookSearchChallenge, SEARCH_SOURCES, WorkList, WorkResult, _wattpad_matches,
                                   load_author, search_works)
from src.sources.ficbook_search import GROUPS, FicbookSearch, FicbookSearchError, Option, Pairing, lookup, parse_value
from src.sources.share_links import extract_download_url


AUTHOR = 'https://ficbook.net/authors/83326'


class DiscoveryTests(unittest.TestCase):
    def test_cloudflare_challenge_keeps_the_full_ficbook_search_url(self):
        source = SEARCH_SOURCES['ficbook']
        filters = FicbookSearch({'title': (Option('Гарри & Джинни', 'Гарри & Джинни'),)})
        opener = MagicMock()
        opener.open.side_effect = HTTPError(source.url, 403, 'Forbidden', {'CF-Mitigated': 'challenge'}, None)
        with patch('src.sources.discovery.build_safe_opener', return_value=opener), \
                self.assertRaises(FicbookSearchChallenge) as caught:
            search_works(source, '', filters)
        self.assertEqual(caught.exception.url, opener.open.call_args.args[0].full_url)
        self.assertIn(('title', 'Гарри & Джинни'), parse_qsl(urlsplit(caught.exception.url).query))
    def test_all_download_platforms_have_search(self):
        self.assertEqual(set(SEARCH_SOURCES), {'ficbook', *CATALOG_GROUPS})
        self.assertTrue({'fikbooks', 'wattpad', 'hogwartsnet', 'zahleb', 'litnet', 'ranobelib', 'ao3'}
                        <= CATALOG_GROUPS.keys())

    def test_native_ao3_filters_keep_multiple_values_and_escape_main_tag(self):
        entries = {
            'tag_id': (Option('A/B', 'A/B'),),
            'exclude_work_search[category_ids][]': (Option('22', 'F/M'), Option('23', 'M/M')),
            'work_search[excluded_tag_names]': (Option('Tag 1', 'Tag 1'), Option('Tag 2', 'Tag 2')),
        }

        def read(opener, url, allowed):
            self.assertTrue(allowed(url))
            params = parse_qsl(urlsplit(url).query)
            self.assertIn(('tag_id', 'A*s*B'), params)
            self.assertIn(('work_search[excluded_tag_names]', 'Tag 1, Tag 2'), params)
            self.assertEqual([value for key, value in params if key == 'exclude_work_search[category_ids][]'],
                             ['22', '23'])
            return BeautifulSoup('<li class="work blurb"><h4 class="heading"><a href="/works/123">A</a>'
                                 '</h4></li>', 'lxml'), url

        with patch('src.sources.discovery._read', side_effect=read):
            works = search_works(SEARCH_SOURCES['ao3_tags'], 'A/B', catalog_params('ao3_tags', entries))
        self.assertEqual(works.works, (WorkResult('A', 'https://archiveofourown.org/works/123'),))

    def test_hogwartsnet_rebuilds_filter_query_from_incomplete_page_links(self):
        source = SEARCH_SOURCES['hogwartsnet']
        filters = [('partition', '1'), ('fandoms', '1'), ('status[]', '1'), ('status[]', '2')]

        def read(opener, url, allowed):
            self.assertTrue(allowed(url))
            params = parse_qsl(urlsplit(url).query)
            self.assertEqual([value for key, value in params if key == 'status[]'], ['1', '2'])
            if ('page', '2') in params:
                return BeautifulSoup('<a href="ffshowfic.php?fid=2">Вторая</a>', 'lxml'), url
            html = ('<a href="ffshowfic.php?fid=1">Первая</a>'
                    '<a href="findex.php?page=2&amp;fandoms=1&amp;patition=1">Дальше</a>')
            return BeautifulSoup(html, 'lxml'), url

        with patch('src.sources.discovery._read', side_effect=read):
            works = search_works(source, '', filters)
        self.assertEqual([work.url for work in works.works],
                         [f'https://hogwartsnet.ru/mfanf/ffshowfic.php?fid={i}' for i in (1, 2)])

    def test_litnet_catalog_accepts_only_canonical_paths_with_selected_filter(self):
        def read(opener, url, allowed):
            canonical = 'https://litnet.com/ru/top/o-onlyFinished'
            self.assertTrue(allowed(canonical))
            self.assertFalse(allowed('https://litnet.com/ru/top/o-onlyBrandNew'))
            html = ('<div class="book-item"><h3 class="book-title"><a href="/ru/book/free-b1">Бесплатная</a>'
                    '</h3><span class="item-price">Бесплатно</span></div>'
                    '<div class="book-item"><h3 class="book-title"><a href="/ru/book/paid-b2">Платная</a>'
                    '</h3><span class="item-price">Цена 100 RUB</span></div>')
            return BeautifulSoup(html, 'lxml'), canonical

        with patch('src.sources.discovery._read', side_effect=read):
            works = search_works(SEARCH_SOURCES['litnet'], '', [('onlyFinished', 'on')])
        self.assertEqual(works.works, (WorkResult('Бесплатная', 'https://litnet.com/ru/reader/free-b1'),))

    def test_wattpad_match_checks_length_completed_and_rolling_week(self):
        now = datetime(2026, 11, 22, tzinfo=timezone.utc)
        story = {'numParts': 8, 'modifyDate': '2026-11-21T12:00:00Z', 'completed': True,
                 'isPaywalled': False, 'paidModel': ''}
        filters = {'length': ('oneToTen', 'moreThanFifty'), 'lastUpdated': ('week',), 'content': ('complete',)}
        self.assertTrue(_wattpad_matches(story, filters, now))
        self.assertFalse(_wattpad_matches({**story, 'numParts': 25}, filters, now))
        self.assertFalse(_wattpad_matches({**story, 'modifyDate': '2026-10-01T12:00:00Z'}, filters, now))
        self.assertFalse(_wattpad_matches({**story, 'completed': False}, filters, now))
        self.assertFalse(_wattpad_matches({**story, 'modifyDate': '2026-11-14T23:59:59Z'}, filters, now))
        self.assertTrue(_wattpad_matches({**story, 'modifyDate': '2026-11-15T00:00:00Z'}, filters, now))

    def test_wattpad_uses_v4_and_keeps_native_filters_on_all_pages_and_ranges(self):
        requested = []

        def response(request, **kwargs):
            parsed = urlsplit(request.full_url)
            self.assertEqual(parsed.path, '/v4/search/stories/')
            self.assertNotIn('Authorization', dict(request.header_items()))
            self.assertNotIn('Cookie', dict(request.header_items()))
            query = dict(parse_qsl(parsed.query))
            requested.append(query)
            self.assertEqual({key: query[key] for key in ('query', 'filter', 'updateYoungerThan', 'free', 'paid')},
                             {'query': 'harry', 'filter': 'complete', 'updateYoungerThan': '168',
                              'free': '1', 'paid': '1'})
            if query['minParts'] == '50':
                self.assertNotIn('maxParts', query)
                stories = [{'id': '30', 'title': 'Long', 'numParts': 100, 'completed': True}]
                next_url = None
            elif query.get('offset') == '15':
                self.assertEqual(query['maxParts'], '10')
                stories = [{'id': '20', 'title': 'Later', 'numParts': 5, 'completed': True}]
                next_url = None
            else:
                self.assertEqual((query['minParts'], query['maxParts']), ('1', '10'))
                stories = [{'id': '10', 'title': 'Short', 'numParts': 7, 'completed': True},
                           {'id': '99', 'title': 'In the gap', 'numParts': 30, 'completed': True}]
                next_url = '?offset=15&query=incorrect&minParts=25'
            body = json.dumps({'stories': stories, 'nextUrl': next_url}).encode()
            result = MagicMock()
            result.__enter__.return_value = result
            result.geturl.return_value = request.full_url
            result.read.return_value = body
            return result

        opener = MagicMock()
        opener.open.side_effect = response
        filters = [('length', 'oneToTen'), ('length', 'moreThanFifty'), ('lastUpdated', 'week'),
                   ('content', 'complete'), ('content', 'free'), ('content', 'paid')]
        with (patch('src.sources.discovery.build_safe_opener', return_value=opener),
              patch('src.sources.discovery.read_bounded', side_effect=lambda result: result.read())):
            found = search_works(SEARCH_SOURCES['wattpad'], 'harry', filters)
        self.assertEqual([work.title for work in found.works], ['Short', 'Long', 'Later'])
        self.assertEqual(len(requested), 3)
        self.assertTrue(found.complete)

    def test_wattpad_ignores_external_pagination_and_marks_results_incomplete(self):
        opener = MagicMock()
        response = opener.open.return_value.__enter__.return_value
        response.geturl.return_value = 'https://www.wattpad.com/api/v3/stories?query=harry'
        payload = b'{"stories":[{"id":"9","title":"Book"}],"nextUrl":"https://example.com/api/v3/stories?offset=20"}'
        with (patch('src.sources.discovery.build_safe_opener', return_value=opener),
              patch('src.sources.discovery.read_bounded', return_value=payload)):
            found = search_works(SEARCH_SOURCES['wattpad'], 'harry', [])
        self.assertEqual([work.title for work in found.works], ['Book'])
        self.assertFalse(found.complete)
        opener.open.assert_called_once()

    def test_wattpad_translates_content_switches_individually(self):
        for selected, expected, omitted in (('free', 'paid', 'free'), ('paid', 'free', 'paid')):
            with self.subTest(selected=selected):
                opener = MagicMock()

                def response(request, **kwargs):
                    query = dict(parse_qsl(urlsplit(request.full_url).query))
                    self.assertEqual(query[expected], '1')
                    self.assertNotIn(omitted, query)
                    result = MagicMock()
                    result.__enter__.return_value = result
                    result.geturl.return_value = request.full_url
                    return result

                opener.open.side_effect = response
                with (patch('src.sources.discovery.build_safe_opener', return_value=opener),
                      patch('src.sources.discovery.read_bounded', return_value=b'{"stories":[],"nextUrl":null}')):
                    found = search_works(SEARCH_SOURCES['wattpad'], 'harry', [('content', selected)])
                self.assertTrue(found.complete)

    def test_profile_loads_other_pages_and_ignores_foreign_work_links(self):
        def read(opener, url, allowed):
            self.assertTrue(allowed(url))
            self.assertFalse(allowed('http://ficbook.net/authors/83326'))
            html = ('<main><h1>Автор &amp; имя</h1>'
                    '<h3><a class="fanfic-inline-title" href="/readfic/101">Первая</a></h3>'
                    '<a class="fanfic-inline-title" href="https://example.org/readfic/77">Другая</a>'
                    '<a rel="next" href="?p=2">Дальше</a></main>' if '?' not in url else
                    '<main><a class="fanfic-inline-title" href="/readfic/102">Вторая</a></main>')
            return BeautifulSoup(html, 'lxml'), url

        for link in (AUTHOR, 'http://ficbook.net/authors/83326', 'http://www.ficbook.net:80/authors/83326/'):
            with self.subTest(link=link):
                self.assertEqual(extract_download_url(f'Профиль {link}'), link)
                with patch('src.sources.discovery._read', side_effect=read) as fetch:
                    works = load_author(link)
                self.assertEqual(fetch.call_args_list[0].args[1], AUTHOR)
                self.assertEqual(works.title, 'Автор & имя')
                self.assertEqual([work.title for work in works.works], ['Первая', 'Вторая'])
                self.assertTrue(works.complete)

    def test_http_profile_link_requires_the_ficbook_host_and_default_port(self):
        for link in ('http://ficbook.net.example.org/authors/83326', 'http://ficbook.net:8080/authors/83326',
                     'http://reader@ficbook.net/authors/83326'):
            with self.subTest(link=link):
                self.assertIsNone(extract_download_url(link))

    def test_ao3_search_builds_encoded_native_filters(self):
        def read(opener, url, allowed):
            self.assertIn('work_search%5Btitle%5D=A%26B', url)
            self.assertIn('work_search%5Bfandom_names%5D=Fandom', url)
            html = '<li class="work blurb"><h4 class="heading"><a href="/works/101">A&amp;B</a><a href="/users/name">Author</a></h4></li>'
            return BeautifulSoup(html, 'lxml'), url
        with patch('src.sources.discovery._read', side_effect=read):
            results = search_works(SEARCH_SOURCES['ao3'], 'A&B', {'Фэндом': 'Fandom'})
        self.assertEqual(results.works, (WorkResult('A&B', 'https://archiveofourown.org/works/101'),))

    def test_litnet_only_shows_free_books_and_can_filter_completed_works(self):
        html = (
            '<div class="book-item"><h4 class="book-title"><a href="/ru/book/paid-b1">Paid</a></h4>'
            '<span class="item-price">Цена 100 RUB</span><span class="book-status-full"></span></div>'
            '<div class="book-item"><h4 class="book-title"><a href="/ru/book/finished-b2">Finished</a></h4>'
            '<span class="item-price">Бесплатно</span><span class="book-status-full"></span></div>'
            '<div class="book-item"><h4 class="book-title"><a href="/ru/book/ongoing-b3">Ongoing</a></h4>'
            '<span class="item-price">Бесплатно</span></div>'
        )
        with patch('src.sources.discovery._read', return_value=(BeautifulSoup(html, 'lxml'), 'https://litnet.com/ru/search')):
            results = search_works(SEARCH_SOURCES['litnet'], 'Book', {'Только завершённые': 'да'})
        self.assertEqual(results.works, (WorkResult('Finished', 'https://litnet.com/ru/reader/finished-b2'),))

    def test_author_keyboard_paginates_and_only_offers_search_to_subscribers(self):
        works = WorkList('<Author>', AUTHOR, tuple(WorkResult(f'Book {i}', f'https://ficbook.net/readfic/{i}')
                                                   for i in range(1, 12)), True)
        view = ResultsView(1, 1, works, True, False)
        text, keyboard = _page(view, 'token', 0, False)
        self.assertIn('&lt;Author&gt;', text)
        self.assertEqual(len(keyboard.inline_keyboard), 7)
        self.assertEqual(keyboard.inline_keyboard[-1][0].text, 'Вперёд →')
        _, keyboard = _page(view, 'token', 1, True)
        self.assertEqual([button.text for button in keyboard.inline_keyboard[-3]], ['← Назад', 'Вперёд →'])
        self.assertIn('Поиск по работам автора', keyboard.inline_keyboard[-2][0].text)
        self.assertIn('Отслеживать автора', keyboard.inline_keyboard[-1][0].text)

    def test_ficbook_sends_native_filters_and_preserves_them_on_bare_page_links(self):
        primary = Option('688', 'Гарри Поттер')
        secondary = Option('442', 'Лили Поттер')
        filters = FicbookSearch({
            'fandom_ids[]': (Option('3276', 'Гарри Поттер (Harry Potter)'),),
            'fandom_exclude_ids[]': (Option('98', 'Наруто'),),
            'pairings': (Pairing((primary, secondary)),),
            'pairings_exclude': (Pairing((secondary,)),),
            'statuses[]': (Option('1', 'В процессе'), Option('2', 'Завершён')),
            'tags_exclude[]': (Option('1692', 'Метка'),),
            'author_id': (Option('83326', 'Автор'),),
            'sort': (Option('3', 'Сначала новые'),),
        })
        requested = []

        def read(opener, url, allowed):
            requested.append(parse_qsl(urlsplit(url).query, keep_blank_values=True))
            self.assertTrue(allowed(url))
            if len(requested) == 1:
                indexed = [('statuses[0]' if name == 'statuses[]' and value == '1' else
                            'statuses[1]' if name == 'statuses[]' else name, value)
                           for name, value in requested[0]]
                canonical = [(name, 'on' if name == 'add_tags_exclude' else value) for name, value in indexed]
                self.assertTrue(allowed('https://ficbook.net/find-fanfics-846555?' + urlencode(canonical)))
                self.assertFalse(allowed('https://ficbook.net/find?' + urlencode(indexed[:-1])))
                return BeautifulSoup(
                    '<main><h3 class="fanfic-inline-title"><a href="/readfic/99">Вне выдачи</a></h3>'
                    '<div id="result"><h3 class="fanfic-inline-title"><a href="/readfic/101">Первая</a></h3>'
                    '<div class="pagination"><a href="/find?p=2#result">2</a></div></div></main>', 'lxml'), url
            return BeautifulSoup(
                '<div id="result"><h3 class="fanfic-inline-title"><a href="/readfic/102">Вторая</a></h3></div>',
                'lxml'), url

        with patch('src.sources.discovery._read', side_effect=read):
            works = search_works(SEARCH_SOURCES['ficbook'], '', filters)
        self.assertEqual([work.title for work in works.works], ['Первая', 'Вторая'])
        self.assertEqual(requested[1], [*requested[0], ('p', '2')])
        self.assertEqual([v for k, v in requested[0] if k == 'statuses[]'], ['1', '2'])
        self.assertEqual([v for k, v in requested[0] if k == 'pairings[0][chars][]'], ['688', '442'])
        self.assertEqual(dict(requested[0])['pairings[0][pairing]'], 'Гарри Поттер---Лили Поттер')
        self.assertEqual(dict(requested[0])['author_id'], '83326')
        self.assertEqual(dict(requested[0])['add_tags_exclude'], '1')
        self.assertNotIn('title', dict(requested[0]))

    def test_ficbook_menu_supports_several_values_and_resets_section(self):
        form = Form(token='sample')
        text, keyboard = _render(form)
        self.assertIn('Расширенный поиск Ficbook', text)
        self.assertEqual([row[0].text for row in keyboard.inline_keyboard if ':group:' in row[0].callback_data],
                         [label for label, _ in GROUPS])
        group = next(i for i, (label, _) in enumerate(GROUPS) if label == 'Рейтинг')
        _edit(form, 'group', group)
        _edit(form, 'field', 0)
        _edit(form, 'toggle', 0)
        _edit(form, 'toggle', 1)
        self.assertEqual([v for k, v in form.filters.params() if k == 'ratings[]'], ['5', '6'])
        _edit(form, 'up', 0)
        _edit(form, 'reset', 0)
        self.assertNotIn('ratings[]', dict(form.filters.params()))

    def test_ficbook_rejects_invalid_dates_and_reversed_ranges(self):
        items = {item.key: item for _, fields in GROUPS for item in fields}
        with self.assertRaises(FicbookSearchError):
            parse_value(items['date_create_min'], '2025-02-30')
        form = FicbookSearch({key: (parse_value(items[key], value),)
                              for key, value in [('pages_min', '12'), ('pages_max', '5')]})
        with self.assertRaises(FicbookSearchError):
            form.params()

    def test_ficbook_character_suggestions_use_native_ids_and_aliases(self):
        response = MagicMock()
        response.geturl.return_value = 'https://ficbook.net/ajax/fandoms/characters'
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value = response
        content = b'{"result": true, "data": [{"id": 12, "title": "Fandom", "chars": [{"id": 99, "name": "Alice", "aliases": ["Al"]}]}]}'
        with (patch('src.sources.ficbook_search.build_safe_opener', return_value=opener),
              patch('src.sources.ficbook_search.read_bounded', return_value=content)):
            options, more = lookup('pairing', 'Al', ('12', '15'))
        self.assertEqual(options, (Option('99', 'Alice', 'Fandom', '12'),))
        self.assertFalse(more)
        request = opener.open.call_args.args[0]
        self.assertEqual(request.get_method(), 'POST')
        self.assertEqual(parse_qsl(request.data.decode()), [('fandomIds[]', '12'), ('fandomIds[]', '15')])
