import asyncio
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from html import escape
from math import ceil
from secrets import token_urlsafe
from urllib.parse import urlsplit

from aiogram import F
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, or_f
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice, TransactionPartnerUser
from src.bot.sessions import ExpiringDict, ExpiringSet
from src.bot.telegram_delivery import TelegramDeliveryError, telegram_delivery


SUBSCRIBE_BUTTON = '⭐ Подписка'
DONATE_BUTTON = '🪙 Поддержать автора монетой'
SEARCH_BUTTON = '🔎 Поиск'
SUBSCRIPTION_ADMIN_BUTTON = '⭐ Управление подписками'
TRIAL_BUTTON_TEXT = 'Активировать пробную подписку на 7 дней'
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


def _renewal_text(value):
    if value is None:
        return 'Автопродление Stars — статус не подтверждён.'
    state = 'включено по данным бота' if value else 'отключено через бота'
    return f'Автопродление Stars — {state}.'


def _renewal_button():
    return InlineKeyboardButton(text='Отключить автопродление', callback_data='subscription:cancel')


def trial_button(periods):
    if periods.get('trial_used') is False:
        return InlineKeyboardButton(text=TRIAL_BUTTON_TEXT, callback_data='subscription:trial')
    return None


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
    refund_requests: ExpiringDict[str, str] = ExpiringDict(ttl_seconds=600, max_entries=100)

    async def subscription_view(user_id, analytics_store):
        periods = await asyncio.to_thread(analytics_store.subscriptions.access_periods, user_id)
        paid_until = periods['paid_until']
        granted_until = periods['granted_until']
        trial_starts_at = periods.get('trial_starts_at')
        trial_until = periods.get('trial_until')
        now = datetime.now(timezone.utc)
        rows = []
        text = ('⭐ <b>Подписка</b>\n\n'
                '50 ⭐ за 30 дней с автопродлением.\n'
                '⚡ Приоритет в очереди скачивания.\n'
                '🔎 Поиск на Ficbook, Fikbooks, AO3, Wattpad, Hogwartsnet, RanobeLIB, RanobeHub, Ranobe.me, Взахлёб и Litnet.\n'
                '📚 Поиск по работам автора на Ficbook.\n'
                '💾 Сохранение наборов поисковых фильтров.\n'
                '🔔 Отслеживание работ — получай новые главы или всю работу после завершения.\n'
                '📚 Отслеживание новых работ авторов Ficbook.\n'
                '📱 Профили читалок с отдельными настройками скачивания.\n\n'
                'Или можешь поддержать меня другими способами и написать мне об этом '
                '(<a href="https://t.me/twistednone">@twistednone</a>), для этого загляни в раздел '
                '«🪙 Поддержать автора» или открой /donate.\n'
                'По вопросам оплаты напиши /paysupport.')
        if paid_until:
            text += f'\n\nОплачено до {paid_until.astimezone(timezone.utc):%d.%m.%Y} (UTC).'
            renewal = periods.get('renewal_enabled')
            text += '\n' + _renewal_text(renewal)
            if renewal is not False:
                rows.append([_renewal_button()])
        else:
            if granted_until or periods['permanent']:
                text += '\n\nУ доступа, выданного вручную, нет автопродления.'
            rows.append([InlineKeyboardButton(text='Оформить за 50 ⭐', callback_data='subscription:buy')])
        if button := trial_button(periods):
            rows.append([button])
        if periods.get('trial_saved'):
            text += '\n\nБесплатные дни сохранены. Если бессрочный доступ будет снят, они начнутся автоматически.'
        elif trial_until and trial_until > now:
            if trial_starts_at > now:
                text += f'\n\nПробная неделя начнётся {trial_starts_at.astimezone(timezone.utc):%d.%m.%Y в %H:%M} (UTC).'
                if paid_until:
                    text += ' При автопродлении Stars бесплатные дни сохранятся на потом.'
            else:
                text += '\n\nПробная подписка активна. Автопродления и списаний нет.'
        ends = [end for end in (paid_until, granted_until, trial_until) if end and end > now]
        if periods['permanent']:
            search_keyboard_users.add(user_id)
            text += '\n\nДоступ к подписке бессрочный.'
        elif ends:
            search_keyboard_users.add(user_id)
            remaining = (max(ends) - now).total_seconds()
            text += f'\n\nДней до окончания доступа — {max(0, ceil(remaining / SECONDS_PER_DAY))}.'
        else:
            search_keyboard_users.discard(user_id)
            text += '\n\nСейчас подписка не активна.'
        return text, InlineKeyboardMarkup(inline_keyboard=rows) if rows else None

    @router.message(private, or_f(Command('subscribe'), F.text == SUBSCRIBE_BUTTON))
    async def subscribe(message, analytics_store):
        text, markup = await subscription_view(message.from_user.id, analytics_store)
        await message.answer(text, reply_markup=markup)

    @router.callback_query(F.data == 'subscription:trial', F.message.chat.type == 'private')
    async def activate_trial(callback, analytics_store, admin_chat_id=None):
        user_id = callback.from_user.id
        if callback.message.chat.id != user_id:
            await callback.answer('Открой /subscribe в личном чате с ботом.', show_alert=True)
            return
        activated = await asyncio.to_thread(analytics_store.subscriptions.activate_trial, user_id)
        await callback.answer('Пробная неделя добавлена.' if activated else 'Пробная неделя недоступна.',
                              show_alert=not activated)
        if activated:
            await callback.message.answer('⭐ Пробная неделя добавлена к подписке.',
                                          reply_markup=_activated_keyboard(user_id, admin_chat_id))
        text, markup = await subscription_view(user_id, analytics_store)
        try:
            await callback.message.edit_text(text, reply_markup=markup)
        except TelegramBadRequest:
            logger.debug('Could not refresh trial subscription message', exc_info=True)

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
        if callback.message.chat.id != user_id:
            await callback.answer('Открой /subscribe в личном чате с ботом.', show_alert=True)
            return
        store = analytics_store.subscriptions
        if await asyncio.to_thread(store.paid_period, user_id):
            await callback.answer('Оплаченный период уже действует.', show_alert=True)
            return
        claim = token_urlsafe(12)
        acquired, url = await asyncio.to_thread(store.claim_invoice, user_id, claim)
        if not acquired and url is None:
            await callback.answer('Уже готовлю ссылку на оплату. Если она не появится, попробуй через две минуты.')
            return
        try:
            if acquired:
                try:
                    url = await callback.bot.create_invoice_link(
                        title='Подписка FicBook Download Bot', description='30 дней доступа с автопродлением.',
                        payload=_payload(user_id), currency='XTR', prices=[LabeledPrice(label='30 дней', amount=PRICE)],
                        subscription_period=PERIOD,
                    )
                except TelegramAPIError:
                    await asyncio.to_thread(store.release_invoice, user_id, claim)
                    raise
                if not await asyncio.to_thread(store.store_invoice, user_id, claim, url):
                    await callback.answer('Состояние заказа изменилось. Открой /subscribe заново.', show_alert=True)
                    return
            markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text='Перейти к оплате', url=url)]])
            await callback.message.edit_reply_markup(reply_markup=markup)
        except TelegramAPIError as error:
            if not (isinstance(error, TelegramBadRequest) and 'message is not modified' in error.message.lower()):
                logger.warning('Could not show Stars subscription invoice: %s', type(error).__name__)
                await callback.answer('Не удалось показать ссылку. Попробуй ещё раз через /subscribe.', show_alert=True)
                return
        await callback.answer()

    @router.pre_checkout_query(F.invoice_payload.startswith('subscription:v1:'))
    async def checkout(query, analytics_store):
        user_id = query.from_user.id
        valid = query.invoice_payload == _payload(user_id) and query.currency == 'XTR' and query.total_amount == PRICE
        try:
            available = valid and await asyncio.to_thread(analytics_store.subscriptions.reserve_checkout, user_id, query.id)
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
                if payment.is_first_recurring:
                    await message.answer(_renewal_text(True), reply_markup=InlineKeyboardMarkup(
                        inline_keyboard=[[_renewal_button()]]))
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
        if charge.get('renewal_enabled') is False:
            await callback.answer('Автопродление уже отключено.', show_alert=True)
            return
        try:
            await callback.bot.edit_user_star_subscription(
                user_id=user_id, telegram_payment_charge_id=charge['charge_id'], is_canceled=True)
        except TelegramAPIError as error:
            logger.warning('Could not cancel Stars subscription auto-renewal: %s', type(error).__name__)
            await callback.answer('Не удалось подтвердить отключение. Попробуй позже или напиши в /paysupport.',
                                  show_alert=True)
            return
        await asyncio.to_thread(analytics_store.subscriptions.set_renewal_disabled, charge['charge_id'], user_id)
        await callback.answer('Автопродление отключено. Доступ действует до конца оплаченного периода.', show_alert=True)
        text, markup = await subscription_view(user_id, analytics_store)
        await callback.message.edit_text(text, reply_markup=markup)

    @router.message(private, Command('starrefund'))
    async def request_refund(message, command, analytics_store, admin_chat_id):
        if not _is_subscription_admin(message, admin_chat_id):
            return
        charge = (command.args or '').strip()
        if not charge or len(charge) > 200 or not charge.isprintable() or any(c.isspace() for c in charge):
            await message.answer('Укажи идентификатор платежа: /starrefund ID_платежа.')
            return
        rows = await asyncio.to_thread(analytics_store.subscriptions.charge_statuses, [charge])
        row = rows.get(charge)
        if not row or row['refunded']:
            await message.answer('Платёж отсутствует в базе или уже возвращён.')
            return
        token = token_urlsafe(9)
        refund_requests[token] = charge
        button = InlineKeyboardButton(text='Подтвердить возврат', callback_data=f'starrefund:{token}')
        await message.answer(f'Вернуть 50 ⭐ пользователю {row["user_id"]} за платёж <code>{escape(charge)}</code>?',
                             reply_markup=InlineKeyboardMarkup(inline_keyboard=[[button]]))

    @router.callback_query(F.data.startswith('starrefund:'), F.message.chat.type == 'private')
    async def confirm_refund(callback, analytics_store, admin_chat_id):
        if not admin_chat_id or callback.from_user.id != callback.message.chat.id or callback.from_user.id != admin_chat_id:
            await callback.answer('Недоступно.', show_alert=True)
            return
        token = callback.data.split(':', 1)[1]
        charge = refund_requests.pop(token, None)
        if charge is None:
            await callback.answer('Подтверждение устарело.', show_alert=True)
            return
        store = analytics_store.subscriptions
        row = (await asyncio.to_thread(store.charge_statuses, [charge])).get(charge)
        if not row or row['refunded']:
            await callback.answer('Платёж отсутствует или уже возвращён.', show_alert=True)
            return
        await callback.answer()
        try:
            await callback.bot.refund_star_payment(user_id=row['user_id'], telegram_payment_charge_id=charge)
        except TelegramAPIError as error:
            logger.warning('Could not confirm Stars refund: %s', type(error).__name__)
            await callback.message.edit_text('Telegram не подтвердил возврат. Проверь платёж через /starcheck.')
            return
        await asyncio.to_thread(store.refund, charge, row['user_id'])
        await callback.message.edit_text('Возврат 50 ⭐ подтверждён.')

    @router.message(private, Command('starcheck'))
    async def check_payments(message, command, analytics_store, admin_chat_id):
        if not _is_subscription_admin(message, admin_chat_id):
            return
        value = (command.args or '0').strip()
        if not re.fullmatch(r'[0-9]{1,8}', value):
            await message.answer('Использование: /starcheck или /starcheck смещение.')
            return
        offset = int(value)
        try:
            page = await message.bot.get_star_transactions(offset=offset, limit=100)
        except TelegramAPIError:
            await message.answer('Не удалось получить операции Stars из Telegram.')
            return
        transactions = []
        for item in page.transactions:
            partner = item.source or item.receiver
            if not isinstance(partner, TransactionPartnerUser) or abs(item.amount) != PRICE:
                continue
            if partner.transaction_type != 'invoice_payment':
                continue
            is_refund = item.source is None
            matches = partner.invoice_payload == _payload(partner.user.id)
            if matches or is_refund and partner.invoice_payload is None:
                transactions.append((item.id, partner.user.id, is_refund, matches))
        rows = await asyncio.to_thread(analytics_store.subscriptions.charge_statuses,
                                       [item[0] for item in transactions]) if transactions else {}
        discrepancies = []
        for charge, user_id, is_refund, matches in transactions:
            row = rows.get(charge)
            if not matches and (not row or row['user_id'] != user_id):
                continue
            if not row or row['user_id'] != user_id or is_refund and not row['refunded']:
                kind = 'возврат' if is_refund else 'платёж'
                discrepancies.append(f'{kind} · {user_id} · <code>{escape(charge[:150])}</code>')
        lines = [f'Проверено операций: {len(page.transactions)}. Расхождений: {len(discrepancies)}.']
        lines.extend(discrepancies[:12])
        if len(discrepancies) > 12:
            lines.append('Показаны первые 12 расхождений на этой странице.')
        if len(page.transactions) == 100:
            lines.append(f'Следующая страница — /starcheck {offset + 100}.')
        await message.answer('\n'.join(lines))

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
            '/starcheck — сверить операции Stars с базой.\n'
            '<code>/starrefund ID_платежа</code> — запросить возврат Stars.\n\n'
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
            f'Пробные подписки — {counts["trial_active"]} активных, всего выдано {counts["trial_total"]}\n'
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


async def send_subscription_reminders(bot, store):
    moscow = timezone(timedelta(hours=3))
    for row in await asyncio.to_thread(store.reminders_due):
        user_id, expires_at = row['user_id'], row['expires_at']
        if not await asyncio.to_thread(store.claim_reminder, user_id, expires_at):
            continue
        renewal = (_renewal_text(row['renewal_enabled']) if row['paid_until']
                   else 'Этот период доступа закончится автоматически.')
        expires = expires_at.astimezone(moscow)
        text = (f'⭐ Текущий срок доступа закончится {expires:%d.%m.%Y в %H:%M} по Москве.\n'
                f'{renewal}\nПроверить подписку можно через /subscribe.')
        try:
            await telegram_delivery.call(bot.id, user_id, lambda: bot.send_message(user_id, text))
        except (TelegramForbiddenError, TelegramBadRequest):
            logger.info('Could not deliver subscription reminder to an unavailable chat')
        except (TelegramAPIError, TelegramDeliveryError):
            await asyncio.to_thread(store.release_reminder, user_id, expires_at)
            logger.warning('Subscription reminder deferred after a Telegram error')
            continue
        await asyncio.to_thread(store.complete_reminder, user_id, expires_at)


async def subscription_reminder_loop(bot, store):
    while True:
        try:
            await send_subscription_reminders(bot, store)
        except Exception:
            logger.exception('Subscription reminder check failed')
        await asyncio.sleep(15 * 60)
