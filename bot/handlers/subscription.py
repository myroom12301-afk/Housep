from datetime import date, timedelta

from aiogram import F, Router
from aiogram.types import FSInputFile

from bot import messages as msg, keyboards as kb
from bot.notices import payment_to_admin
from bot.states import SubPayment
from bot.utils import edit_screen, number, safe_delete, delete_last_bot_msgs, save_bot_msgs
from db.queries import BusinessError


async def show_open_payment(message, state, settings, payment):
    if payment['status'] == 'pending':
        await state.clear()
        return await message.answer(msg.PAYMENT_PENDING, parse_mode='HTML', reply_markup=kb.reply_menu())
    text = msg.payment_screen(settings, payment)
    if settings.qr_image and settings.qr_image.is_file():
        if len(text) <= 950:
            sent = await message.answer_photo(FSInputFile(settings.qr_image), caption=text,
                reply_markup=kb.cancel_payment(payment['id']), parse_mode='HTML')
        else:
            await message.answer_photo(FSInputFile(settings.qr_image))
            sent = await message.answer(text, reply_markup=kb.cancel_payment(payment['id']), parse_mode='HTML')
    else:
        sent = await message.answer(text, reply_markup=kb.cancel_payment(payment['id']), parse_mode='HTML')
    await state.set_state(SubPayment.waiting_receipt)
    await state.update_data(payment_id=payment['id'])
    return sent


async def subscription_screen(user_id, message, state, repo, settings, call=None):
    payment = await repo.open_payment(user_id)
    if payment:
        return await show_open_payment(message, state, settings, payment)
    await state.clear()
    user = await repo.get_user(user_id)
    trackers = await repo.get_trackers(user_id)
    text = msg.subscription(settings, repo, user, len(trackers))
    markup = kb.sub_active() if repo.active(user) else kb.sub_not_active()
    return await edit_screen(call, text, markup) if call else await message.answer(text, reply_markup=markup, parse_mode='HTML')


async def subscription_message(message, state, repo, settings, bot):
    await delete_last_bot_msgs(state, bot, message.chat.id)
    sent = await subscription_screen(message.from_user.id, message, state, repo, settings)
    if sent:
        await save_bot_msgs(state, sent)


async def subscription_callback(call, state, repo, settings):
    await subscription_screen(call.from_user.id, call.message, state, repo, settings, call)
    await call.answer()


async def buy(call, state, repo, settings):
    payment = await repo.checkout(call.from_user.id, 'new_sub')
    await call.answer()
    await show_open_payment(call.message, state, settings, payment)
    await safe_delete(call.message)


async def cancel_payment(call, state, repo):
    payment_id = number(call.data.rsplit(':', 1)[1], 1)
    await repo.cancel_payment(call.from_user.id, payment_id)
    await state.clear()
    await safe_delete(call.message)
    await call.message.answer(msg.MENU_HINT, reply_markup=kb.reply_menu())
    await call.answer(msg.CANCELLED)


async def receipt(message, state, repo, settings, bot):
    if message.photo:
        file_id, kind = message.photo[-1].file_id, 'photo'
    elif message.document and message.document.mime_type in {'application/pdf','image/jpeg','image/png','image/webp'}:
        file_id, kind = message.document.file_id, 'document'
    else:
        raise BusinessError(msg.RECEIPT_PROMPT)
    payment = await repo.submit_receipt(message.from_user.id, file_id, kind)
    await state.clear()
    await message.answer(msg.PAYMENT_RECEIVED, parse_mode='HTML', reply_markup=kb.reply_menu())
    await payment_to_admin(bot, repo, settings, payment)


async def waiting_receipt(message, repo):
    payment = await repo.open_payment(message.from_user.id)
    return bool(payment and payment['status'] == 'awaiting_receipt')


async def receipt_prompt(message):
    await message.answer(msg.RECEIPT_PROMPT)


async def renewal(call, state, repo, settings):
    user = await repo.get_user(call.from_user.id)
    current = date.fromisoformat(user['subscription_until']) if user['subscription_until'] else repo.today()
    base = max(repo.today(), current)
    parts = call.data.split(':')
    action, days = ('back', 0) if call.data == 'sub:renew' else (parts[1], number(parts[-1], 0, 360))
    if days % 30:
        raise BusinessError("Выберите срок с шагом 30 дней.")
    if action == 'plus':
        days = min(360, days+30)
    elif action == 'minus':
        days = max(0, days-30)
    elif action in {'next','confirm'}:
        if not days:
            raise BusinessError("Выберите хотя бы 30 дней.")
        if action == 'confirm':
            payment = await repo.checkout(call.from_user.id, 'renewal', days=days)
            await call.answer()
            await show_open_payment(call.message, state, settings, payment)
            await safe_delete(call.message)
            return
        text = msg.renewal_summary(days, (base+timedelta(days=days)).isoformat(), days//30*settings.subscription_price)
        await edit_screen(call, text, kb.sub_renew_summary(days))
        await call.answer()
        return
    elif action != 'back':
        raise BusinessError("Откройте раздел подписки заново.")
    await edit_screen(call, msg.renewal_counter(current.isoformat(), days), kb.sub_renew_counter(days))
    await call.answer()


async def slots(call, state, repo, settings):
    user = await repo.get_user(call.from_user.id)
    if not repo.active(user):
        raise BusinessError(msg.NO_SUB)
    total = repo.total_slots(user)  # Never trust slot totals embedded in old buttons.
    parts = call.data.split(':')
    if call.data != 'sub:add_slot' and len(parts) != 4:
        raise BusinessError("Откройте раздел подписки заново.")
    action, count = ('back', 0) if call.data == 'sub:add_slot' else (parts[1], number(parts[2], 0, settings.max_trackers))
    if total >= settings.max_trackers:
        raise BusinessError("У вас уже максимальное число слотов — 10.")
    if action == 'plus':
        count += 1
    elif action == 'minus':
        count = max(0, count-1)
    if total+count > settings.max_trackers:
        raise BusinessError("Достигнут максимум слотов — 10.")
    amount = sum(settings.slot_price(total+i) for i in range(count))
    if action in {'next','confirm'}:
        if not count:
            raise BusinessError("Выберите хотя бы один слот.")
        if action == 'confirm':
            payment = await repo.checkout(call.from_user.id, 'extra_slots', count=count)
            await call.answer()
            await show_open_payment(call.message, state, settings, payment)
            await safe_delete(call.message)
            return
        await edit_screen(call, msg.slots_summary(total, count, amount), kb.slots_summary(count, total))
    elif action in {'plus','minus','back'}:
        next_price = settings.slot_price(total+count) if total+count < settings.max_trackers else None
        await edit_screen(call, msg.slots_counter(total, count, amount, next_price), kb.slots_counter(count, total, settings.max_trackers))
    else:
        raise BusinessError("Откройте раздел подписки заново.")
    await call.answer()


def build_router():
    router = Router(name='subscription')
    router.message.register(subscription_message, F.text == '💳 Подписка')
    router.callback_query.register(subscription_callback, F.data == 'menu:subscription')
    router.callback_query.register(buy, F.data == 'sub:buy')
    router.callback_query.register(cancel_payment, F.data.startswith('sub:cancel_payment:'))
    router.callback_query.register(renewal, (F.data == 'sub:renew') | F.data.startswith('renew:'))
    router.callback_query.register(slots, (F.data == 'sub:add_slot') | F.data.startswith('slots:'))
    router.message.register(receipt, F.photo | F.document)
    router.message.register(receipt_prompt, waiting_receipt, F.text, ~F.text.startswith('/'), F.text != '📡 Мои трекеры')
    return router
