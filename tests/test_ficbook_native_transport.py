import unittest
from unittest.mock import Mock, patch

from fanficfare.configurable import Configuration
from fanficfare.fetchers import RequestsFetcher

from src.core.config import load_settings
from src.sources.ficbook import FicbookAccount, FicbookClient


URL = 'https://ficbook.net/readfic/12531381'


class FicbookAccountSettingsTests(unittest.TestCase):
    def test_database_url_is_required_and_test_mode_is_isolated(self):
        env = {'BOT_TOKEN': '123:production-placeholder', 'DATA_DIR': 'data',
               'DATABASE_URL': 'dbname=production_placeholder', 'ALERT_BOT_TOKEN': '789:alert-placeholder',
               'TELEGRAM_TEST_MODE': '1', 'TEST_BOT_TOKEN': '456:test-placeholder',
               'TEST_DATABASE_URL': 'dbname=test_placeholder', 'TEST_DATA_DIR': 'test-data', 'TEST_ADMIN_CHAT_ID': '432'}
        with patch('src.core.config.load_dotenv'):
            with patch.dict('os.environ', {'BOT_TOKEN': '123:placeholder'}, clear=True):
                with self.assertRaisesRegex(RuntimeError, 'DATABASE_URL is required'):
                    load_settings()
            with patch.dict('os.environ', env, clear=True):
                settings = load_settings()
                self.assertTrue(settings.telegram_test_mode)
                self.assertEqual(settings.bot_token, env['TEST_BOT_TOKEN'])
                self.assertEqual(settings.database_url, env['TEST_DATABASE_URL'])
                self.assertEqual(settings.data_dir.name, 'test-data')
                self.assertEqual(settings.admin_chat_id, 432)
                self.assertFalse(settings.alert_bot_token)
            for override in ({'TEST_DATABASE_URL': 'host=alias dbname=production_placeholder'},
                             {'TEST_DATA_DIR': 'data/test'}, {'TEST_BOT_TOKEN': '123:another-placeholder'}):
                with patch.dict('os.environ', {**env, **override}, clear=True):
                    with self.assertRaisesRegex(RuntimeError, 'requires a separate'):
                        load_settings()

    def test_second_account_uses_new_pair_and_supports_legacy_pair(self):
        from src.bot.app import _ficbook_accounts
        legacy = {'FICBOOK_BACKUP_LOGIN': 'legacy-login', 'FICBOOK_BACKUP_PASSWORD': 'legacy-pass'}
        new = {'FICBOOK_ACCOUNT_2_LOGIN': 'new-login', 'FICBOOK_ACCOUNT_2_PASSWORD': 'new-pass'}
        for env, expected in ((legacy, FicbookAccount('legacy-login', 'legacy-pass')),
                              (new, FicbookAccount('new-login', 'new-pass')),
                              ({**legacy, **new}, FicbookAccount('new-login', 'new-pass'))):
            with (self.subTest(selected=expected.login),
                  patch('src.core.config.load_dotenv'),
                  patch.dict('os.environ', {'BOT_TOKEN': 'test-token', 'DATABASE_URL': 'dbname=app_test', **env}, clear=True)):
                self.assertEqual(_ficbook_accounts(load_settings()), (expected,))

    def test_incomplete_new_pair_does_not_take_legacy_password(self):
        from src.bot.app import _ficbook_accounts
        env = {'BOT_TOKEN': 'test-token', 'DATABASE_URL': 'dbname=app_test', 'FICBOOK_ACCOUNT_2_LOGIN': 'new-login',
               'FICBOOK_BACKUP_LOGIN': 'legacy-login', 'FICBOOK_BACKUP_PASSWORD': 'legacy-pass'}
        with (patch('src.core.config.load_dotenv'), patch.dict('os.environ', env, clear=True),
              self.assertRaisesRegex(RuntimeError, 'FICBOOK_ACCOUNT_2_LOGIN')):
            _ficbook_accounts(load_settings())


class FicbookNativeTransportTests(unittest.TestCase):
    def test_ficbook_uses_original_configuration_and_requests_fetcher(self):
        config = FicbookClient()._build_config(URL, FicbookAccount())
        self.assertIs(type(config), Configuration)
        self.assertIs(type(config.get_fetcher()), RequestsFetcher)

    def test_native_request_does_not_call_urllib_or_collection_browser(self):
        config = FicbookClient()._build_config(URL, FicbookAccount())
        response = Mock(status_code=200, url=URL, content=b'<html>story</html>')
        with patch('requests.sessions.Session.request', return_value=response) as request, \
                patch('src.sources.fanficfare_http.build_safe_opener') as urllib_open, \
                patch('src.sources.collections.BrowserCollectionClient') as browser:
            body, final_url = config.get_fetcher().get_request_redirected(URL, usecache=False)
        self.assertEqual(body, b'<html>story</html>')
        self.assertEqual(final_url, URL)
        request.assert_called_once()
        self.assertEqual(request.call_args.args[:2], ('GET', URL))
        self.assertTrue(request.call_args.kwargs['verify'])
        urllib_open.assert_not_called()
        browser.assert_not_called()

    def test_original_login_settings_and_cookiejar_survive_fetcher_refresh(self):
        account = FicbookAccount('test-user', 'dummy-password')
        config = FicbookClient()._build_config(URL, account)
        self.assertEqual(config.getConfig('username'), account.login)
        self.assertEqual(config.getConfig('password'), account.password)
        self.assertTrue(config.getConfig('is_adult'))
        original = config.get_fetcher()
        jar = original.get_cookiejar()
        refreshed = config.get_fetcher(make_new=True)
        self.assertIs(type(refreshed), RequestsFetcher)
        self.assertIs(refreshed.get_cookiejar(), jar)
        self.assertIsNot(original, refreshed)
