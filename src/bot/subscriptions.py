import asyncio
import logging
import os
import re
from datetime import datetime, timezone
from html import escape
from math import ceil
from urllib.parse import urlsplit

from aiogram import F
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, or_f
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice
from src.bot.sessions import ExpiringSet


SUBSCRIBE_BUTTON = '⭐ Подписка'
DONATE_BUTTON = '🪙 Поддержать автора монетой'
SEARCH_BUTTON = '🔎 Поиск'
SUBSCRIPTION_ADMIN_BUTTON = '⭐ Управление подписками'
search_keyboard_users = ExpiringSet()
PRICE = 50
PERIOD = 30 * 24 * 60 * 60
logger = logging.getLogger(__name__)
SECONDS_PER_DAY = 24 * 60 * 60


def _payload(user_id):
    return f'subscription:v1:{user_id}'


def _is_subscription_admin(message, admin_chat_id):
    return bool(admin_chat_id and message.from_user and message.from_user.id == message.chat.id == admin_chat_id)


def _activated_keyboard(user_id, admin_chat_id):
    from src.bot.ui import main_keyboard_for_user

    search_keyboard_users.add(user_id)
    return main_keyboard_for_user(user_id, admin_chat_id)


async def has_subscription(analytics_store, user_id):
    if user_id is None or getattr(analytics_store, 'subscriptions', None) is None:
        return False
    active = await asyncio.to_thread(analytics_store.subscriptions.active, user_id)
    if active:
        search_keyboard_users.add(user_id)
    else:
        search_keyboard_users.discard(user_id)
    return active


def register_subscription_handlers(router):
    private = F.chat.type == 'private'

    @router.message(private, or_f(Command('subscribe'), F.text == SUBSCRIBE_BUTTON))
    async def subscribe(message, analytics_store):
        user_id = message.from_user.id
        periods = await asyncio.to_thread(analytics_store.subscriptions.access_periods, user_id)
        paid_until = periods['paid_until']
        granted_until = periods['granted_until']
        rows = []
        text = ('⭐ <b>Подписка</b>\n\n'
                '50 ⭐ за 30 дней с автопродлением.\n'
                '⚡ Приоритет в очереди скачивания.\n'
                '🔎 Поиск с фильтрами на Ficbook, Fikbooks, AO3, Wattpad, Hogwartsnet, RanobeLIB, Взахлёб и Litnet.\n'
                '📚 Поиск по работам автора на Ficbook.\n'
                '💾 Сохранение наборов поисковых фильтров.\n'
                '🔔 Follow Story — получай новые главы или всю работу после завершения.\n\n'
                'Или можешь поддержать меня другими способами и написать мне об этом '
                '(<a href="https://t.me/twistednone">@twistednone</a>), для этого загляни в раздел '
                '«🪙 Поддержать автора» или открой /donate.\n'
                'По вопросам оплаты напиши /paysupport.')
        if paid_until:
            text += f'\n\nОплачено до {paid_until.astimezone(timezone.utc):%d.%m.%Y} (UTC).'
            rows.append([InlineKeyboardButton(text='Отключить автопродление', callback_data='subscription:cancel')])
        else:
            rows.append([InlineKeyboardButton(text='Оформить за 50 ⭐', callback_data='subscription:buy')])
        if periods['permanent']:
            search_keyboard_users.add(user_id)
            text += '\n\nДоступ к подписке бессрочный.'
        elif paid_until or granted_until:
            search_keyboard_users.add(user_id)
            expires_at = max(end for end in (paid_until, granted_until) if end is not None)
            remaining = (expires_at - datetime.now(timezone.utc)).total_seconds()
            text += f'\n\nДней до окончания доступа — {max(0, ceil(remaining / SECONDS_PER_DAY))}.'
        else:
            search_keyboard_users.discard(user_id)
            text += '\n\nСейчас подписка не активна.'
        await message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))

    @router.message(private, or_f(Command('donate'), F.text == DONATE_BUTTON))
    async def donate(message):
        url = os.getenv('BOOSTY_URL', '').strip()
        card = os.getenv('DONATION_CARD_NUMBER', '').strip()
        text = '🪙 <b>Поддержать автора</b>\n\nСпасибо, что помогаешь оплачивать сервер и развивать бота!'
        rows = []
        parts = urlsplit(url)
        if parts.scheme == 'https' and parts.netloc.lower() in {'boosty.to', 'www.boosty.to'} and parts.path.strip('/'):
            rows.append([InlineKeyboardButton(text='Boosty · 100 ₽ в месяц', url=url)])
            text += ('\n\nПоддержать бота можно на Boosty за 100 ₽ в месяц. '
                     'Чтобы оформить подписку, нажми кнопку ниже.')
        if card:
            text += f'\n\nНомер карты для перевода\n<code>{escape(card)}</code>'
        if rows or card:
            text += ('\n\nЕсли ты поддержал бота, напиши мне в личку <a href="https://t.me/twistednone">@twistednone</a>. '
                     'Для перевода на карту приложи скриншот чека, '
                     'а для Boosty — скриншот из своего аккаунта, где видна подписка.')
        else:
            text = 'Способы поддержки автора пока настраиваются.'
        await message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows) if rows else None)

    @router.message(private, Command('paysupport'))
    async def payment_support(message):
        await message.answer('По вопросам оплаты открой /help и опиши, что произошло.')

    @router.callback_query(F.data == 'subscription:buy', F.message.chat.type == 'private')
    async def buy(callback, analytics_store):
        user_id = callback.from_user.id
        if callback.message.chat.id != user_id or await asyncio.to_thread(analytics_store.subscriptions.paid_period, user_id):
            await callback.answer('Оплаченный период уже действует.', show_alert=True)
            return
        await callback.answer()
        url = await callback.bot.create_invoice_link(
            title='Подписка FicBook Download Bot', description='30 дней доступа с автопродлением.',
            payload=_payload(user_id), currency='XTR', prices=[LabeledPrice(label='30 дней', amount=PRICE)],
            subscription_period=PERIOD,
        )
        await callback.message.answer('Стоимость 50 ⭐ за 30 дней. Подписка продлевается автоматически.',
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text='Перейти к оплате', url=url)]]))

    @router.pre_checkout_query(F.invoice_payload.startswith('subscription:v1:'))
    async def checkout(query, analytics_store):
        user_id = query.from_user.id
        valid = query.invoice_payload == _payload(user_id) and query.currency == 'XTR' and query.total_amount == PRICE
        try:
            available = valid and await asyncio.to_thread(analytics_store.subscriptions.reserve_checkout, user_id)
        except Exception:
            logger.exception('Subscription checkout lookup failed')
            available = False
        await query.answer(ok=bool(available), error_message=None if available else
                           'Не удалось оформить подписку. Проверь статус в /subscribe и попробуй позже.')

    @router.message(F.successful_payment.invoice_payload.startswith('subscription:v1:'))
    async def paid(message, analytics_store, admin_chat_id=None):
        payment = message.successful_payment
        if (payment.invoice_payload != _payload(message.from_user.id) or payment.currency != 'XTR'
                or payment.total_amount != PRICE or not payment.subscription_expiration_date):
            return
        created = await asyncio.to_thread(analytics_store.subscriptions.payment,
            payment.telegram_payment_charge_id, message.from_user.id,
            datetime.fromtimestamp(payment.subscription_expiration_date, timezone.utc),
            bool(payment.is_first_recurring))
        if created:
            keyboard = _activated_keyboard(message.from_user.id, admin_chat_id)
            try:
                await message.answer('⭐ Оплата подтверждена. Подписка активна.', reply_markup=keyboard)
            except TelegramAPIError as error:
                logger.warning('Could not send Stars subscription confirmation: %s', type(error).__name__)

    @router.message(F.refunded_payment.invoice_payload.startswith('subscription:v1:'))
    async def refund(message, analytics_store):
        payment = message.refunded_payment
        match = re.fullmatch(r'subscription:v1:([1-9][0-9]{0,15})', payment.invoice_payload)
        if match and payment.currency == 'XTR' and payment.total_amount == PRICE:
            await asyncio.to_thread(analytics_store.subscriptions.refund, payment.telegram_payment_charge_id, int(match[1]))

    @router.callback_query(F.data == 'subscription:cancel', F.message.chat.type == 'private')
    async def cancel(callback, analytics_store):
        user_id = callback.from_user.id
        charge = await asyncio.to_thread(analytics_store.subscriptions.first_charge, user_id)
        if callback.message.chat.id != user_id or not charge:
            await callback.answer('Оплаченная подписка недоступна.', show_alert=True)
            return
        await callback.bot.edit_user_star_subscription(
            user_id=user_id, telegram_payment_charge_id=charge['charge_id'], is_canceled=True)
        await callback.answer('Автопродление отключено. Доступ действует до конца оплаченного периода.', show_alert=True)

    @router.message(private, or_f(Command('subhelp'), F.text == SUBSCRIPTION_ADMIN_BUTTON))
    async def subscription_help(message, admin_chat_id):
        if not _is_subscription_admin(message, admin_chat_id):
            return
        await message.answer(
            '<b>Управление подписками</b>\n\n'
            '<code>/grant 123456789 30</code> — выдать доступ на 30 дней.\n'
            '<code>/grant @username 30</code> — выдать доступ на 30 дней по Telegram-имени.\n'
            '<code>/grant 123456789 forever</code> — выдать бессрочный доступ.\n'
            '<code>/grant @username forever</code> — выдать бессрочный доступ по Telegram-имени.\n'
            '<code>/revoke 123456789</code> — отозвать доступ, выданный вручную.\n'
            '/substats — показать число активных подписок.\n\n'
            'Подставь Telegram ID или имя пользователя. Для выдачи по имени пользователь должен написать боту.'
        )

    @router.message(private, Command('substats'))
    async def subscription_stats(message, analytics_store, admin_chat_id):
        if not _is_subscription_admin(message, admin_chat_id):
            return
        counts = await asyncio.to_thread(analytics_store.subscriptions.active_counts)
        await message.answer(
            '<b>Активные подписки</b>\n\n'
            f'Подписки за Stars — {counts["paid"]}\n'
            f'Доступ выдан вручную — {counts["granted"]}\n'
            f'Всего пользователей с активным доступом — {counts["total"]}'
        )

    @router.message(private, Command('grant', 'revoke'))
    async def manage(message, command, analytics_store, admin_chat_id):
        if not _is_subscription_admin(message, admin_chat_id):
            return
        args = (command.args or '').split()
        grant = command.command == 'grant'
        if (len(args) != (2 if grant else 1)
                or grant and not (args[1] == 'forever' or re.fullmatch(r'[1-9][0-9]{0,3}', args[1]))):
            await subscription_help(message, admin_chat_id)
            return
        target = args[0]
        if re.fullmatch(r'[1-9][0-9]{0,15}', target):
            user_id = int(target)
        elif grant and re.fullmatch(r'@[A-Za-z0-9_]{1,32}', target):
            user_ids = await asyncio.to_thread(analytics_store.find_user_ids_by_username, target[1:])
            if not user_ids:
                await message.answer('Не нашёл пользователя с этим именем. Попроси его написать боту или укажи Telegram ID.')
                return
            if len(user_ids) > 1:
                await message.answer('В базе несколько пользователей с этим именем. Укажи числовой Telegram ID.')
                return
            user_id = user_ids[0]
        else:
            await subscription_help(message, admin_chat_id)
            return
        if grant:
            await asyncio.to_thread(analytics_store.subscriptions.grant, user_id,
                                    None if args[1] == 'forever' else int(args[1]))
            recipient = f'{target} (ID {user_id})' if target.startswith('@') else str(user_id)
            notice = f'Доступ выдан пользователю {recipient}.'
            keyboard = _activated_keyboard(user_id, admin_chat_id)
            try:
                await message.bot.send_message(user_id, '⭐ Доступ к подписке открыт.', reply_markup=keyboard)
            except TelegramAPIError as error:
                logger.warning('Could not send manual subscription confirmation: %s', type(error).__name__)
                notice += ' Уведомление доставить не удалось.'
            await message.answer(notice)
        else:
            await asyncio.to_thread(analytics_store.subscriptions.revoke, user_id)
            await message.answer(f'Ручной доступ пользователя {user_id} отозван.')
