import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from browser.cloudflare import CloudflareGuard


class CloudflareTests(unittest.TestCase):
    def setUp(self):
        self.clock = [0.]
        self.page = Mock()
        self.page.main_frame = object()
        self.page.wait_for_timeout.side_effect = lambda milliseconds: self.advance(milliseconds / 1000)
        self.page.title.return_value = 'Just a moment...'
        self.events = []
        self.guard = CloudflareGuard(self.page, 100, self.events)
        self.respond(403, {'cf-mitigated': 'challenge'})
        self.enterContext(patch('browser.cloudflare.time.monotonic', side_effect=lambda: self.clock[0]))
        self.enterContext(patch('browser.cloudflare.time.sleep', side_effect=self.advance))

    def advance(self, value):
        self.clock[0] += value

    def respond(self, status, headers):
        self.guard.observe(SimpleNamespace(status=status, headers=headers, frame=self.page.main_frame,
            request=SimpleNamespace(is_navigation_request=lambda: True)))

    def test_checkbox_completion_waits_for_navigation(self):
        def click(page):
            self.respond(200, {})
            self.page.title.return_value = 'Results'
            return True
        with patch('browser.cloudflare.click_checkbox', side_effect=click) as click:
            self.assertTrue(self.guard.wait('search'))
            click.assert_called_once_with(self.page)
        self.assertEqual([event['event'] for event in self.events], ['started', 'clicked', 'completed'])
        self.assertEqual(self.events[-1]['http_status'], 200)

    def test_timeout_obeys_remaining_job_budget(self):
        self.guard.deadline = 10
        with patch('browser.cloudflare.click_checkbox', return_value=False) as click:
            self.assertFalse(self.guard.wait('full_work'))
            self.assertEqual(click.call_count, 1)
        self.assertLessEqual(self.clock[0], 10)
        self.assertEqual(self.events[-1]['event'], 'timeout')

    def test_plain_forbidden_and_ready_pages_do_not_click(self):
        for status, title in ((403, 'Forbidden'), (200, 'Work')):
            self.respond(status, {})
            self.page.title.return_value = title
            with patch('browser.cloudflare.click_checkbox') as click:
                self.assertTrue(self.guard.wait('work_page'))
                click.assert_not_called()

    def test_export_download_completes_without_waiting_for_old_challenge_title(self):
        with patch('browser.cloudflare.click_checkbox') as click:
            self.assertTrue(self.guard.wait('html_export', complete=lambda: True))
            click.assert_not_called()
        self.assertEqual(self.events[-1]['event'], 'completed')

    def test_rate_limit_stops_challenge_handling(self):
        self.respond(429, {'retry-after': '60'})
        with patch('browser.cloudflare.click_checkbox') as click:
            self.assertTrue(self.guard.wait('status'))
            click.assert_not_called()
        self.assertEqual(self.guard.retry_after, '60')

    def test_subresource_does_not_change_document_status(self):
        self.guard.observe(SimpleNamespace(status=200, headers={}, frame=object(),
            request=SimpleNamespace(is_navigation_request=lambda: True)))
        self.assertEqual(self.guard.status, 403)

    def test_navigation_race_keeps_waiting(self):
        self.respond(200, {})
        self.page.title.side_effect = [RuntimeError('Execution context was destroyed'), 'Work']
        self.assertTrue(self.guard.wait('chapter_index'))
        self.assertEqual(self.events[-1]['event'], 'completed')


class AO3ChallengeEntryTests(unittest.TestCase):
    def test_navigation_only_requests_needed_documents(self):
        import ast
        import contextlib
        import tempfile
        import time
        from pathlib import Path
        from urllib.parse import parse_qs, urlsplit
        from unittest.mock import MagicMock

        tree = ast.parse(Path('browser/run.py').read_text(encoding='utf-8-sig'))
        nodes = [node for node in tree.body if isinstance(node, ast.ClassDef)
                 or isinstance(node, ast.FunctionDef) and node.name in {'run', 'adult_prompt'}]
        page = MagicMock()
        page.main_frame = object()
        page.title.return_value = 'Work | Archive of Our Own'
        def evaluate(script):
            if 'This work could have adult content' in script:
                return next(prompts, None)
            return False
        prompts = iter(())
        page.evaluate.side_effect = evaluate
        page.locator.return_value.count.return_value = 1
        target = 'https://archiveofourown.org/downloads/123/work.html'
        page.locator.return_value.evaluate_all.return_value = [target]
        events = {}
        page.on.side_effect = lambda name, callback: events.update({name: callback})

        class BrowserError(Exception):
            pass

        with tempfile.TemporaryDirectory() as directory:
            saved = Path(directory) / 'work.html'
            saved.write_text('<html>Complete work</html>')
            download = Mock(url=target, path=Mock(return_value=str(saved)))
            def navigate(url, **kwargs):
                page.url = url
                response = SimpleNamespace(status=200, headers={},
                    request=SimpleNamespace(is_navigation_request=lambda: True, frame=page.main_frame))
                events['response'](response)
                if url == target:
                    events['download'](download)
                return response
            page.goto.side_effect = navigate
            browser = MagicMock()
            browser.new_context.return_value.new_page.return_value = page
            manager = MagicMock()
            manager.__enter__.return_value.firefox.launch.return_value = browser
            scope = dict(time=time, native_transport=lambda: contextlib.nullcontext('proxy'),
                         sync_playwright=Mock(return_value=manager), closing=contextlib.closing,
                         allowed_url=lambda url: True, HOSTS={'archiveofourown.org', 'challenges.cloudflare.com'},
                         parse_qs=parse_qs, urlsplit=urlsplit, re=__import__('re'), Error=BrowserError, BrowserTimeout=BrowserError,
                         work_document=Mock(return_value='<main>Work</main>'), complete=Mock(return_value=False),
                         Path=Path, MAX_BYTES=10000)
            exec(compile(ast.Module(body=nodes, type_ignores=[]), 'ao3-browser-test', 'exec'), scope)
            result = scope['run']('123')
            origin = 'https://archiveofourown.org/works/123?view_adult=true'
            full = origin + '&view_full_work=true'
            self.assertEqual([call.args[0] for call in page.goto.call_args_list], [full, target])
            page.goto.reset_mock()
            scope['work_document'].side_effect = ['', '<main>Work</main>']
            fallback = scope['run']('123')
            self.assertEqual(fallback, result)
            self.assertEqual([call.args[0] for call in page.goto.call_args_list], [full, origin, target])
            for invalid in ('https://example.com/works/123?view_adult=true', origin.replace('123', '456')):
                prompts = iter([invalid])
                with self.assertRaises(scope['BrowserFailure']) as error:
                    scope['run']('123')
                self.assertEqual(error.exception.reason, 'invalid_adult_prompt')
            prompts = iter([origin, origin])
            with self.assertRaises(scope['BrowserFailure']) as error:
                scope['run']('123')
            self.assertEqual(error.exception.reason, 'repeated_adult_prompt')
            page.goto.reset_mock()
            prompts = iter([origin, None])
            scope['work_document'].side_effect = None
            self.assertEqual(scope['run']('123'), result)
        self.assertEqual(result['download'], '<html>Complete work</html>')
        self.assertEqual([call.args[0] for call in page.goto.call_args_list], [full, origin, target])
