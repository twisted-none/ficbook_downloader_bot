from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aiogram import Router
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import SendMessage

from src.bot.following import FOLLOW_BUTTON, FOLLOWING_BUTTON
from src.bot.subscriptions import SEARCH_BUTTON, SUBSCRIPTION_ADMIN_BUTTON, register_subscription_handlers


class SubscriptionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        router = Router()
        register_subscription_handlers(router)
        self.checkout = router.pre_checkout_query.handlers[0].callback
        self.paid = next(h.callback for h in router.message.handlers if h.callback.__name__ == 'paid')
        self.manage = next(h.callback for h in router.message.handlers if h.callback.__name__ == 'manage')
        self.subscribe = next(h.callback for h in router.message.handlers if h.callback.__name__ == 'subscribe')
        self.donate = next(h.callback for h in router.message.handlers if h.callback.__name__ == 'donate')
        self.help = next(h.callback for h in router.message.handlers if h.callback.__name__ == 'subscription_help')
        self.stats = next(h.callback for h in router.message.handlers if h.callback.__name__ == 'subscription_stats')
        self.store = SimpleNamespace(subscriptions=Mock())

    async def test_subscribe_lists_each_search_platform(self):
        message = SimpleNamespace(from_user=SimpleNamespace(id=123), answer=AsyncMock())
        self.store.subscriptions.access_periods.return_value = dict(paid_until=None, granted_until=None, permanent=False)
        await self.subscribe(message, self.store)
        self.assertIn('Ficbook, Fikbooks, AO3, Wattpad, Hogwartsnet, RanobeLIB, Взахлёб и Litnet',
                      message.answer.await_args.args[0])
        self.assertIn('написать мне об этом (<a href="https://t.me/twistednone">@twistednone</a>)',
                      message.answer.await_args.args[0])

    async def test_subscribe_shows_effective_access_period_at_the_bottom(self):
        message = SimpleNamespace(from_user=SimpleNamespace(id=123), answer=AsyncMock())
        now = datetime.now(timezone.utc)
        for paid, granted, permanent, expected in (
            (now + timedelta(hours=2), None, False, 'Дней до окончания доступа — 1.'),
            (None, now + timedelta(days=6, hours=1), False, 'Дней до окончания доступа — 7.'),
            (now + timedelta(days=1), now + timedelta(days=8, hours=1), False, 'Дней до окончания доступа — 9.'),
            (now + timedelta(days=1), None, True, 'Доступ к подписке бессрочный.'),
            (None, None, False, 'Сейчас подписка не активна.'),
        ):
            with self.subTest(expected=expected):
                self.store.subscriptions.access_periods.return_value = dict(paid_until=paid,
                                                                            granted_until=granted,
                                                                            permanent=permanent)
                await self.subscribe(message, self.store)
                self.assertTrue(message.answer.await_args.args[0].endswith(expected))

    async def test_donate_links_to_the_author_and_explains_both_proofs(self):
        message = SimpleNamespace(answer=AsyncMock())
        env = {'BOOSTY_URL': 'https://boosty.to/example', 'DONATION_CARD_NUMBER': '0000'}
        with patch.dict('os.environ', env, clear=True):
            await self.donate(message)
        text = message.answer.await_args.args[0]
        self.assertIn('https://t.me/twistednone', text)
        self.assertIn('скриншот чека', text)
        self.assertIn('где видна подписка', text)
        self.assertEqual(message.answer.await_args.kwargs['reply_markup'].inline_keyboard[0][0].url,
                         'https://boosty.to/example')

    async def test_checkout_checks_payer_currency_and_price(self):
        query = SimpleNamespace(from_user=SimpleNamespace(id=123), invoice_payload='subscription:v1:456',
                                currency='XTR', total_amount=50, answer=AsyncMock())
        await self.checkout(query, self.store)
        self.assertFalse(query.answer.await_args.kwargs['ok'])
        self.store.subscriptions.reserve_checkout.assert_not_called()
        query.invoice_payload = 'subscription:v1:123'
        self.store.subscriptions.reserve_checkout.return_value = True
        await self.checkout(query, self.store)
        self.assertTrue(query.answer.await_args.kwargs['ok'])

    async def test_confirmed_payment_uses_telegram_expiration_and_ignores_duplicate_notification(self):
        payment = SimpleNamespace(invoice_payload='subscription:v1:123', currency='XTR', total_amount=50,
                                  subscription_expiration_date=1800000000, telegram_payment_charge_id='charge',
                                  is_first_recurring=True)
        message = SimpleNamespace(from_user=SimpleNamespace(id=123), successful_payment=payment, answer=AsyncMock())
        self.store.subscriptions.payment.side_effect = [True, False]
        await self.paid(message, self.store, 123)
        await self.paid(message, self.store)
        self.store.subscriptions.payment.assert_called_with(
            'charge', 123, datetime.fromtimestamp(1800000000, timezone.utc), True)
        message.answer.assert_awaited_once()
        markup = message.answer.await_args.kwargs['reply_markup']
        self.assertTrue({SEARCH_BUTTON, FOLLOW_BUTTON, FOLLOWING_BUTTON, SUBSCRIPTION_ADMIN_BUTTON}
                        <= {button.text for row in markup.keyboard for button in row})

    async def test_only_admin_can_grant_permanent_access(self):
        message = SimpleNamespace(from_user=SimpleNamespace(id=1), chat=SimpleNamespace(id=1), answer=AsyncMock(),
                                  bot=SimpleNamespace(send_message=AsyncMock()))
        command = SimpleNamespace(command='grant', args='123 forever')
        await self.manage(message, command, self.store, 2)
        self.store.subscriptions.grant.assert_not_called()
        await self.manage(message, command, self.store, 1)
        self.store.subscriptions.grant.assert_called_once_with(123, None)
        message.bot.send_message.assert_awaited_once()
        self.assertEqual(message.bot.send_message.await_args.args[0], 123)
        markup = message.bot.send_message.await_args.kwargs['reply_markup']
        labels = {button.text for row in markup.keyboard for button in row}
        self.assertTrue({SEARCH_BUTTON, FOLLOW_BUTTON, FOLLOWING_BUTTON} <= labels)
        self.assertNotIn(SUBSCRIPTION_ADMIN_BUTTON, labels)

    async def test_manual_subscription_survives_blocked_notification(self):
        failure = TelegramForbiddenError(method=SendMessage(chat_id=123, text='test'), message='bot was blocked')
        message = SimpleNamespace(from_user=SimpleNamespace(id=1), chat=SimpleNamespace(id=1), answer=AsyncMock(),
                                  bot=SimpleNamespace(send_message=AsyncMock(side_effect=failure)))
        await self.manage(message, SimpleNamespace(command='grant', args='123 30'), self.store, 1)
        self.store.subscriptions.grant.assert_called_once_with(123, 30)
        self.assertIn('Уведомление доставить не удалось', message.answer.await_args.args[0])

    async def test_grant_accepts_username_for_timed_and_permanent_access(self):
        message = SimpleNamespace(from_user=SimpleNamespace(id=1), chat=SimpleNamespace(id=1), answer=AsyncMock(),
                                  bot=SimpleNamespace(send_message=AsyncMock()))
        self.store.find_user_ids_by_username = Mock(return_value=(123,))
        for duration, days in [('30', 30), ('forever', None)]:
            with self.subTest(duration=duration):
                command = SimpleNamespace(command='grant', args=f'@TwistedNone {duration}')
                await self.manage(message, command, self.store, 1)
                self.store.find_user_ids_by_username.assert_called_with('TwistedNone')
                self.store.subscriptions.grant.assert_called_with(123, days)
                self.assertIn('@TwistedNone (ID 123)', message.answer.await_args.args[0])

    async def test_grant_with_username_requires_admin_and_unique_match(self):
        message = SimpleNamespace(from_user=SimpleNamespace(id=1), chat=SimpleNamespace(id=1), answer=AsyncMock())
        command = SimpleNamespace(command='grant', args='@reader 30')
        self.store.find_user_ids_by_username = Mock(side_effect=[(), (123, 456)])
        await self.manage(message, command, self.store, 2)
        self.store.find_user_ids_by_username.assert_not_called()
        for expected in ['Не нашёл', 'несколько пользователей']:
            await self.manage(message, command, self.store, 1)
            self.assertIn(expected, message.answer.await_args.args[0])
        self.store.subscriptions.grant.assert_not_called()

    async def test_subscription_help_and_stats_require_admin_private_chat(self):
        for sender_id, chat_id in [(2, 2), (1, -42), (2, 1)]:
            message = SimpleNamespace(from_user=SimpleNamespace(id=sender_id),
                                      chat=SimpleNamespace(id=chat_id), answer=AsyncMock())
            await self.help(message, 1)
            await self.stats(message, self.store, 1)
            message.answer.assert_not_awaited()
        self.store.subscriptions.active_counts.assert_not_called()

        message = SimpleNamespace(from_user=SimpleNamespace(id=1), chat=SimpleNamespace(id=1), answer=AsyncMock())
        await self.help(message, 1)
        help_text = message.answer.await_args.args[0]
        self.assertIn('/grant 123456789 30', help_text)
        self.assertIn('/grant 123456789 forever', help_text)
        self.assertIn('/grant @username 30', help_text)
        self.assertIn('/revoke 123456789', help_text)
        self.assertIn('/substats', help_text)

        self.store.subscriptions.active_counts.return_value = {'paid': 4, 'granted': 2, 'total': 5}
        await self.stats(message, self.store, 1)
        self.store.subscriptions.active_counts.assert_called_once_with()
        stats_text = message.answer.await_args.args[0]
        self.assertIn('Stars — 4', stats_text)
        self.assertIn('вручную — 2', stats_text)
        self.assertIn('активным доступом — 5', stats_text)
