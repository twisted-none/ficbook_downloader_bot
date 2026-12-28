import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aiogram import Bot, Dispatcher, Router
from aiogram.exceptions import TelegramForbiddenError, TelegramNetworkError
from aiogram.methods import SendMessage
from aiogram.types import Message, Update

from src.bot import app
from src.bot.following import FOLLOW_BUTTON, FOLLOWING_BUTTON
from src.bot.subscriptions import (SEARCH_BUTTON, SUBSCRIPTION_ADMIN_BUTTON, register_subscription_handlers,
                                   send_subscription_reminders)


class SubscriptionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        router = Router()
        register_subscription_handlers(router)
        self.checkout = router.pre_checkout_query.handlers[0].callback
        self.paid = next(h.callback for h in router.message.handlers if h.callback.__name__ == 'paid')
        self.manage = next(h.callback for h in router.message.handlers if h.callback.__name__ == 'manage')
        self.subscribe = next(h.callback for h in router.message.handlers if h.callback.__name__ == 'subscribe')
        self.trial = next(h.callback for h in router.callback_query.handlers if h.callback.__name__ == 'activate_trial')
        self.donate = next(h.callback for h in router.message.handlers if h.callback.__name__ == 'donate')
        self.help = next(h.callback for h in router.message.handlers if h.callback.__name__ == 'subscription_help')
        self.stats = next(h.callback for h in router.message.handlers if h.callback.__name__ == 'subscription_stats')
        self.buy = next(h.callback for h in router.callback_query.handlers if h.callback.__name__ == 'buy')
        self.cancel = next(h.callback for h in router.callback_query.handlers if h.callback.__name__ == 'cancel')
        self.request_refund = next(h.callback for h in router.message.handlers if h.callback.__name__ == 'request_refund')
        self.confirm_refund = next(h.callback for h in router.callback_query.handlers if h.callback.__name__ == 'confirm_refund')
        self.store = SimpleNamespace(subscriptions=Mock())

    async def test_subscribe_lists_each_search_platform(self):
        message = SimpleNamespace(from_user=SimpleNamespace(id=123), answer=AsyncMock())
        self.store.subscriptions.access_periods.return_value = dict(paid_until=None, granted_until=None, permanent=False)
        await self.subscribe(message, self.store)
        self.assertIn('Ficbook, Fikbooks, AO3, Wattpad, Hogwartsnet, RanobeLIB, RanobeHub, Ranobe.me, Взахлёб и Litnet',
                      message.answer.await_args.args[0])
        self.assertIn('написать мне об этом (<a href="https://t.me/twistednone">@twistednone</a>)',
                      message.answer.await_args.args[0])

    async def test_paid_user_can_claim_trial_and_status_shows_the_added_week(self):
        user_id = 20123
        paid_until = datetime.now(timezone.utc) + timedelta(days=12)
        periods = dict(paid_until=paid_until, granted_until=None, permanent=False, trial_used=False)
        msg = SimpleNamespace(from_user=SimpleNamespace(id=user_id), chat=SimpleNamespace(id=user_id),
                              answer=AsyncMock(), edit_text=AsyncMock())
        self.store.subscriptions.access_periods.return_value = periods
        await self.subscribe(msg, self.store)
        rows = msg.answer.await_args.kwargs['reply_markup'].inline_keyboard
        self.assertIn('subscription:trial', [button.callback_data for row in rows for button in row])
        msg.answer.reset_mock()
        cb = SimpleNamespace(message=msg, from_user=msg.from_user, answer=AsyncMock())
        self.store.subscriptions.activate_trial.side_effect = [True, False]
        periods.update(trial_used=True, trial_starts_at=paid_until, trial_until=paid_until + timedelta(days=7))
        await self.trial(cb, self.store)
        await self.trial(cb, self.store)
        self.assertEqual(msg.answer.await_count, 1)
        keyboard = msg.answer.await_args.kwargs['reply_markup']
        self.assertIn(SEARCH_BUTTON, [button.text for row in keyboard.keyboard for button in row])
        rows = msg.edit_text.await_args.kwargs['reply_markup'].inline_keyboard
        self.assertNotIn('subscription:trial', [button.callback_data for row in rows for button in row])
        self.assertIn('Пробная неделя начнётся', msg.edit_text.await_args.args[0])
        self.assertIn('Дней до окончания доступа — 19.', msg.edit_text.await_args.args[0])

    async def test_start_offers_trial_in_private_only_when_available(self):
        user_id = 20124
        msg = SimpleNamespace(from_user=SimpleNamespace(id=user_id),
                              chat=SimpleNamespace(id=user_id, type='private'), answer=AsyncMock())
        self.store.subscriptions.active.return_value = True
        periods = dict(permanent=True, trial_used=False)
        self.store.subscriptions.access_periods.return_value = periods

        with patch.object(app, '_record_user', new_callable=AsyncMock):
            await app.on_start(msg, self.store, None)
            self.assertEqual(msg.answer.await_count, 2)
            trial_keyboard = msg.answer.await_args.kwargs['reply_markup']
            self.assertEqual(trial_keyboard.inline_keyboard[0][0].callback_data, 'subscription:trial')

            periods['trial_used'] = True
            msg.answer.reset_mock()
            await app.on_start(msg, self.store, None)
            self.assertEqual(msg.answer.await_count, 1)

            periods['trial_used'] = False
            msg.chat.type = 'group'
            msg.answer.reset_mock()
            await app.on_start(msg, self.store, None)
            self.assertEqual(msg.answer.await_count, 1)

    async def test_permanent_user_can_claim_and_keep_trial_days(self):
        user_id = 20125
        msg = SimpleNamespace(from_user=SimpleNamespace(id=user_id), chat=SimpleNamespace(id=user_id),
                              answer=AsyncMock(), edit_text=AsyncMock())
        periods = dict(paid_until=None, granted_until=None, permanent=True, trial_used=False)
        self.store.subscriptions.access_periods.return_value = periods
        await self.subscribe(msg, self.store)
        rows = msg.answer.await_args.kwargs['reply_markup'].inline_keyboard
        self.assertIn('subscription:trial', [button.callback_data for row in rows for button in row])

        self.store.subscriptions.activate_trial.return_value = True
        periods.update(trial_used=True, trial_saved=True)
        await self.trial(SimpleNamespace(message=msg, from_user=msg.from_user, answer=AsyncMock()), self.store)
        self.store.subscriptions.activate_trial.assert_called_once_with(user_id)
        text = msg.edit_text.await_args.args[0]
        self.assertIn('Бесплатные дни сохранены.', text)
        self.assertIn('Доступ к подписке бессрочный.', text)
        rows = msg.edit_text.await_args.kwargs['reply_markup'].inline_keyboard
        self.assertNotIn('subscription:trial', [button.callback_data for row in rows for button in row])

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
        query = SimpleNamespace(id='checkout-test', from_user=SimpleNamespace(id=123), invoice_payload='subscription:v1:456',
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
        message = SimpleNamespace(from_user=SimpleNamespace(id=123), successful_payment=payment,
                                  bot=SimpleNamespace(id=42), answer=AsyncMock())
        self.store.subscriptions.payment.side_effect = [True, False]
        await self.paid(message, self.store, 123)
        await self.paid(message, self.store)
        self.store.subscriptions.payment.assert_called_with(
            'charge', 123, datetime.fromtimestamp(1800000000, timezone.utc), True)
        self.assertEqual(message.answer.await_count, 2)
        markup = message.answer.await_args_list[0].kwargs['reply_markup']
        self.assertIn('Автопродление', message.answer.await_args_list[1].args[0])
        self.assertTrue({SEARCH_BUTTON, FOLLOW_BUTTON, FOLLOWING_BUTTON, SUBSCRIPTION_ADMIN_BUTTON}
                        <= {button.text for row in markup.keyboard for button in row})

    async def test_payment_and_refund_reach_storage_while_support_is_waiting(self):
        dispatcher = Dispatcher()
        dispatcher.message.handlers.extend(app.router.message.handlers)
        user_id = 240241242
        payment = dict(currency='XTR', total_amount=50, invoice_payload=f'subscription:v1:{user_id}',
                       telegram_payment_charge_id='test-charge', provider_payment_charge_id='')
        expiry = 1800000000
        self.store.subscriptions.payment.return_value = True
        app._support_waiting.add(user_id)
        self.addCleanup(app._support_waiting.discard, user_id)
        async with Bot('111111:fake_test_token').context() as bot:
            with patch.object(Message, 'answer', new_callable=AsyncMock):
                for kind, fields in (
                    ('successful_payment', dict(subscription_expiration_date=expiry, is_first_recurring=True)),
                    ('refunded_payment', {}),
                ):
                    update = Update.model_validate({
                        'update_id': 1,
                        'message': {'message_id': 2, 'date': 1,
                                    'chat': {'id': user_id, 'type': 'private'},
                                    'from': {'id': user_id, 'is_bot': False, 'first_name': 'Reader'},
                                    kind: {**payment, **fields}},
                    })
                    await dispatcher.feed_update(bot, update, analytics_store=self.store, admin_chat_id=None)
                    self.assertIn(user_id, app._support_waiting)
        self.store.subscriptions.payment.assert_called_once_with(
            'test-charge', user_id, datetime.fromtimestamp(expiry, timezone.utc), True)
        self.store.subscriptions.refund.assert_called_once_with('test-charge', user_id)

    async def test_concurrent_and_repeated_buy_buttons_reuse_one_invoice(self):
        creating, release = asyncio.Event(), asyncio.Event()

        async def create_invoice(**kwargs):
            creating.set()
            await release.wait()
            return 'https://t.me/test-invoice'

        bot = SimpleNamespace(id=42, create_invoice_link=AsyncMock(side_effect=create_invoice))
        message = SimpleNamespace(chat=SimpleNamespace(id=123), edit_reply_markup=AsyncMock())
        first = SimpleNamespace(bot=bot, message=message, from_user=SimpleNamespace(id=123), answer=AsyncMock())
        second = SimpleNamespace(bot=bot, message=message, from_user=first.from_user, answer=AsyncMock())
        self.store.subscriptions.paid_period.return_value = None
        self.store.subscriptions.claim_invoice.side_effect = [(True, None), (False, None),
                                                                (False, 'https://t.me/test-invoice')]
        self.store.subscriptions.store_invoice.return_value = True
        task = asyncio.create_task(self.buy(first, self.store))
        try:
            await asyncio.wait_for(creating.wait(), timeout=2)
            await self.buy(second, self.store)
            self.assertIn('Уже готовлю ссылку', second.answer.await_args.args[0])
        finally:
            release.set()
            await task
        await self.buy(second, self.store)
        bot.create_invoice_link.assert_awaited_once()
        self.store.subscriptions.store_invoice.assert_called_once()
        self.assertEqual(message.edit_reply_markup.await_count, 2)
        for call in message.edit_reply_markup.await_args_list:
            self.assertEqual(call.kwargs['reply_markup'].inline_keyboard[0][0].url, 'https://t.me/test-invoice')

    async def test_failed_cancellation_reports_the_error_without_confirming_success(self):
        failure = TelegramNetworkError(method=SendMessage(chat_id=123, text='test'), message='timeout')
        callback = SimpleNamespace(from_user=SimpleNamespace(id=123), message=SimpleNamespace(chat=SimpleNamespace(id=123)),
                                   bot=SimpleNamespace(edit_user_star_subscription=AsyncMock(side_effect=failure)),
                                   answer=AsyncMock())
        self.store.subscriptions.first_charge.return_value = {'charge_id': 'test-charge'}
        await self.cancel(callback, self.store)
        self.assertIn('Не удалось подтвердить отключение', callback.answer.await_args.args[0])

    async def test_cancellation_persists_and_updates_the_subscription_view(self):
        callback = SimpleNamespace(from_user=SimpleNamespace(id=123),
                                   message=SimpleNamespace(chat=SimpleNamespace(id=123), edit_text=AsyncMock()),
                                   bot=SimpleNamespace(edit_user_star_subscription=AsyncMock()), answer=AsyncMock())
        self.store.subscriptions.first_charge.return_value = {'charge_id': 'test-charge'}
        self.store.subscriptions.access_periods.return_value = dict(paid_until=datetime.now(timezone.utc) + timedelta(days=2),
                                                                    granted_until=None, permanent=False,
                                                                    renewal_enabled=False)
        await self.cancel(callback, self.store)
        callback.bot.edit_user_star_subscription.assert_awaited_once_with(
            user_id=123, telegram_payment_charge_id='test-charge', is_canceled=True)
        self.store.subscriptions.set_renewal_disabled.assert_called_once_with('test-charge', 123)
        self.assertIn('отключено через бота', callback.message.edit_text.await_args.args[0])
        self.assertIsNone(callback.message.edit_text.await_args.kwargs['reply_markup'])

    async def test_reminders_report_renewal_and_skip_already_claimed_periods(self):
        deadline = datetime.now(timezone.utc) + timedelta(hours=23)
        self.store.subscriptions.reminders_due.return_value = [
            dict(user_id=123, expires_at=deadline, paid_until=deadline, renewal_enabled=False),
            dict(user_id=456, expires_at=deadline, paid_until=None, renewal_enabled=None),
        ]
        self.store.subscriptions.claim_reminder.side_effect = [True, False]
        bot = SimpleNamespace(id=42, send_message=AsyncMock())
        await send_subscription_reminders(bot, self.store.subscriptions)
        bot.send_message.assert_awaited_once()
        self.assertIn('отключено через бота', bot.send_message.await_args.args[1])
        self.store.subscriptions.complete_reminder.assert_called_once_with(123, deadline)

    async def test_refund_requires_admin_confirmation_and_consumes_the_button(self):
        recipient = SimpleNamespace(id=1)
        chat = SimpleNamespace(id=1)
        message = SimpleNamespace(from_user=recipient, chat=chat, answer=AsyncMock(), edit_text=AsyncMock())
        self.store.subscriptions.charge_statuses.return_value = {'test-charge': {'user_id': 123, 'refunded': False}}
        await self.request_refund(message, SimpleNamespace(args='test-charge'), self.store, 1)
        markup = message.answer.await_args.kwargs['reply_markup']
        bot = SimpleNamespace(refund_star_payment=AsyncMock(return_value=True))
        callback = SimpleNamespace(bot=bot, data=markup.inline_keyboard[0][0].callback_data,
                                   from_user=recipient, message=message, answer=AsyncMock())
        await self.confirm_refund(callback, self.store, 2)
        bot.refund_star_payment.assert_not_awaited()
        await self.confirm_refund(callback, self.store, 1)
        await self.confirm_refund(callback, self.store, 1)
        bot.refund_star_payment.assert_awaited_once_with(user_id=123, telegram_payment_charge_id='test-charge')
        self.store.subscriptions.refund.assert_called_once_with('test-charge', 123)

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

        self.store.subscriptions.active_counts.return_value = {
            'paid': 4, 'granted': 2, 'total': 5, 'trial_active': 1, 'trial_total': 3,
        }
        await self.stats(message, self.store, 1)
        self.store.subscriptions.active_counts.assert_called_once_with()
        stats_text = message.answer.await_args.args[0]
        self.assertIn('Stars — 4', stats_text)
        self.assertIn('вручную — 2', stats_text)
        self.assertIn('Пробные подписки — 1 активных, всего выдано 3', stats_text)
        self.assertIn('активным доступом — 5', stats_text)
