"""Offline search editor and native parameter matrix."""

import unittest
from unittest.mock import patch

from src.bot.ficbook_search import Form, _edit, _render
from src.sources.catalog_filters import catalog_options, catalog_params
from src.sources.discovery import SEARCH_SOURCES
from src.sources.ficbook_search import FicbookSearchError, Option, parse_value


def params(form):
    if form.source == 'ficbook':
        return [(k, v) for k, v in form.filters.params() if k != 'rnd']
    return catalog_params(form.source, form.filters.entries)


def select(form, key, index=0, value='42'):
    group, field, item = next((g, i, f) for g, (_, items) in enumerate(form.groups)
                              for i, f in enumerate(items) if f.key == key)
    form.open(group)
    _edit(form, 'field', field)
    if item.options:
        if item.kind != 'flag':
            _edit(form, 'toggle', index)
        return item.options[index][0]
    if item.kind in {'text', 'number', 'date', 'decimal'}:
        form.filters.entries[key] = (parse_value(item, value),)
        return value.replace(',', '.')
    form.options = (Option(value, 'Example', fandom_id='42'),)
    _edit(form, 'pick', 0)
    if item.kind == 'pairing':
        _edit(form, 'save', 0)
    return value


class SearchFilterMatrix(unittest.TestCase):
    def test_every_field_and_static_choice(self):
        samples = {'text': 'A & Б', 'date': '2024-02-29', 'decimal': '7,5'}
        for source in SEARCH_SOURCES:
            groups = Form(source).groups
            keys = [item.key for _, items in groups for item in items]
            self.assertEqual(len(keys), len(set(keys)), source)
            for group, (_, items) in enumerate(groups):
                for item in items:
                    for index in range(len(item.options) or 1):
                        with self.subTest(source=source, field=item.key, choice=index):
                            form = Form(source)
                            if item.kind == 'pairing':
                                select(form, 'fandom_ids[]')
                            if source == 'hogwartsnet' and item.kind == 'suggest_one':
                                select(form, 'partition')
                                if item.key.startswith('pers'):
                                    select(form, 'fandoms')
                            baseline = params(form)
                            sample = samples.get(item.kind, '42')
                            value = select(form, item.key, index, sample)
                            _render(form)
                            result = params(form)
                            if item.kind == 'pairing':
                                self.assertIn((item.key + '[0][chars][]', value), result)
                                self.assertIn((item.key + '[0][pairing]', 'Example'), result)
                            elif item.kind == 'multi' and value == item.default:
                                self.assertNotIn((item.key, value), result)
                            else:
                                self.assertIn((item.key, value), result)
                            if item.kind == 'flag':
                                select(form, item.key)
                            else:
                                _edit(form, 'clear' if item.options else 'remove', 0)
                            self.assertEqual(params(form), baseline)
                            select(form, item.key, index, sample)
                            form.open(group)
                            _edit(form, 'reset', 0)
                            expected = baseline if source != 'hogwartsnet' or group else []
                            self.assertEqual(params(form), expected)

    def test_combinations_and_full_reset(self):
        cases = {
            'ranobeme': [('q', 'Circle of Inevitability')],
            'ranobehub': [('q', 'Dungeon Artist')],
            'ficbook': [('ratings[]', '5'), ('ratings[]', '6'), ('tags_exclude[]', '42')],
            'ao3': [('work_search[fandom_names]', 'A, B'), ('work_search[complete]', 'T')],
            'ao3_tags': [('tag_id', 'A/B'), ('exclude_work_search[fandom_ids][]', '42')],
            'litnet': [('include-genres', '42,43'), ('onlyFinished', 'on')],
            'ranobelib': [('buy', '1'), ('licensed', '1'), ('rating_min', '7.5')],
            'fikbooks': [('statuses[]', '1'), ('statuses[]', '2'), ('is_cover', 'true')],
            'hogwartsnet': [('partition', '1'), ('fandoms', '42'), ('pers1', '43')],
            'wattpad': [('q', 'story'), ('length', 'oneToTen'), ('content', 'complete')],
            'zahleb': [('ct', 'chat,audioStory'), ('sort', 'relevance')],
        }
        self.assertEqual(set(cases), set(SEARCH_SOURCES))
        for source, expected in cases.items():
            with self.subTest(source=source):
                form = Form(source)
                baseline = params(form)
                if source == 'ranobelib':
                    select(form, 'licensed', 1)
                for key, value in expected:
                    if key == 'licensed':
                        continue
                    item = next(f for _, group in form.groups for f in group if f.key == key)
                    for part in value.split(','):
                        if item.options:
                            select(form, key, list(dict(item.options)).index(part))
                        else:
                            select(form, key, value=part.strip())
                extra = [('add_tags_exclude', '1')] if source == 'ficbook' else []
                self.assertCountEqual(params(form), baseline + expected + extra)
                form.open()
                _edit(form, 'reset', 0)
                self.assertEqual(params(form), baseline)

    def test_wattpad_tag_lookup_after_clearing_title(self):
        form = Form('wattpad')
        select(form, 'q')
        _edit(form, 'remove', 0)
        with patch('src.sources.catalog_filters._public_response', return_value='<html/>') as read:
            catalog_options('wattpad', 'tag', 'new tag', form.filters.entries)
            self.assertIn('/new%20tag/', read.call_args.args[0])
        form.open()
        self.assertFalse(_render(form)[1].inline_keyboard[0][0].text.startswith('✓'))

    def test_deselecting_a_default_still_marks_the_section(self):
        form = Form('ficbook')
        for changed in (True, False):
            select(form, 'work_types[]', 1)
            form.open()
            self.assertEqual(_render(form)[1].inline_keyboard[0][0].text.startswith('✓'), changed)

    def test_reversed_ranges(self):
        for source in ('ficbook', 'ranobelib', 'ao3_tags'):
            form = Form(source)
            for _, group in form.groups:
                for item in group:
                    if item.key.endswith(('_min', '_from]')):
                        with self.subTest(source=source, key=item.key):
                            upper = item.key.replace('_min', '_max').replace('_from]', '_to]')
                            low, high = ('2020-01-01', '2021-01-01') if item.kind == 'date' else ('1', '2')
                            select(form, item.key, value=high)
                            select(form, upper, value=low)
                            with self.assertRaises(FicbookSearchError):
                                params(form)
                            form.filters.entries.clear()
