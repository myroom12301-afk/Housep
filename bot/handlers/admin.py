import logging
from html import escape

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.exceptions import TelegramAPIError

from bot import messages as msg, keyboards as kb
from bot.commands import ADMIN_COMMANDS
from bot.notices import decision_to_user, payment_to_admin, request_to_admin
from bot.states import SubDeny
from bot.utils import number
from db.queries import BusinessError

logger = logging.getLogger(__name__)


async def admin_only(event, settings):
    return event.from_user.id == settings.admin_id


async def user_notice(bot, user_id, text, markup=None):
    try:
        await bot.send_message(user_id, text, parse_mode='HTML', reply_markup=markup)
    except TelegramAPIError:
        logger.warning("Не удалось уведомить пользователя %s", user_id)


async def commands(message, repo, settings, bot):
    parts = message.text.split()
    command = parts[0].split('@')[0].removeprefix('/')
    if command == 'admin':
        await message.answer(msg.ADMIN_HELP.replace('HouseRadar', escape(settings.bot_name)), parse_mode='HTML')
        return
    if command == 'stats':
        stats = await repo.stats()
        await message.answer(
            f"📊 <b>Статистика</b>\n\nПользователи: {stats['users']}\n"
            f"Активные подписки: {stats['subscriptions']}\nТрекеры: {stats['trackers']}\n"
            f"Чеки на проверке: {stats['payments']}", parse_mode='HTML')
        return
    if command in {'payments','requests'}:
        items = await repo.pending_payments() if command == 'payments' else await repo.pending_requests()
        if not items:
            await message.answer("Новых заявок нет.")
        for item in items[:20]:
            if command == 'payments':
                await payment_to_admin(bot, repo, settings, item, force=True)
            else:
                await request_to_admin(bot, repo, settings, item, force=True)
        if len(items) > 20:
            await message.answer(f"Показаны первые 20 из {len(items)}. После обработки повторите команду.")
        return
    if command == 'users':
        page = number(parts[1], 1) if len(parts) > 1 else 1
        users = await repo.get_users()
        batch = users[(page-1)*10:page*10]
        if not batch:
            await message.answer("На этой странице пользователей нет.")
        for user in batch:
            name = f"@{escape(user['username'])}" if user['username'] else 'без username'
            status = '🚫' if user['is_blocked'] else '✅' if repo.active(user) else '❌'
            lines = [f"<code>{user['user_id']}</code> {name} {status}"]
            for tracker in await repo.get_trackers(user['user_id']):
                lines.append(f"#{tracker['id']} {'▶️' if tracker['is_active'] else '⏸'} {escape(tracker['name'])}")
            await message.answer('\n'.join(lines), parse_mode='HTML')
        if page*10 < len(users):
            await message.answer(f"Далее: /users {page+1}")
        return
    if command == 'addtracker':
        args = message.text.split(maxsplit=3)
        if len(args) != 4:
            raise BusinessError('Использование: /addtracker user_id URL Название')
        user_id, url, name = number(args[1], 1), args[2], args[3].strip('\"\'')
        try:
            tracker_id = await repo.add_tracker(user_id, name, url)
        except ValueError as error:
            raise BusinessError(str(error)) from error
        await message.answer(f"✅ Трекер #{tracker_id} добавлен пользователю {user_id}.")
        await user_notice(bot, user_id, msg.tracker_ready(name), kb.go_to_trackers())
        return
    if command == 'activate':
        if len(parts) != 3:
            raise BusinessError("Использование: /activate user_id дни")
        user_id, days = number(parts[1], 1), number(parts[2], 1, 3650)
        until = await repo.activate(user_id, days)
        text = f"✅ Подписка активна до <b>{msg.fmt_date(until)}</b>."
        await message.answer(text, parse_mode='HTML')
        await user_notice(bot, user_id, text, kb.go_to_trackers())
        return
    if len(parts) != 2:
        raise BusinessError(f"Использование: /{command} ID")
    item_id = number(parts[1], 1)
    if command == 'addextra':
        total = await repo.add_extra(item_id)
        text = f"✅ Добавлен слот. Всего доступно: {total}."
        await user_notice(bot, item_id, text)
    elif command in {'pausetracker', 'deltracker'}:
        await repo.change_tracker(item_id, 'pause' if command == 'pausetracker' else 'delete')
        text = "✅ Трекер приостановлен." if command == 'pausetracker' else "✅ Трекер удалён."
    elif command in {'block','unblock'}:
        if item_id == settings.admin_id:
            raise BusinessError("Нельзя заблокировать администратора.")
        await repo.block(item_id, command == 'block')
        text = f"{'🚫 Заблокирован' if command == 'block' else '✅ Разблокирован'}: {item_id}"
        if command == 'block':
            await user_notice(bot, item_id, msg.BLOCKED)
    elif command == 'closerequest':
        await repo.close_request(item_id)
        text = "✅ Заявка закрыта."
    else:
        raise BusinessError("Неизвестная команда.")
    await message.answer(text)


async def confirm_payment(call, repo, bot):
    payment_id = number(call.data.rsplit(':', 1)[1], 1)
    payment = await repo.decide_payment(payment_id, True)
    if not payment:
        await call.answer(msg.ALREADY_DECIDED, show_alert=True)
        return
    await call.answer("Подтверждено")
    try:
        await call.message.edit_caption(caption=msg.admin_payment(payment)+"\n\n✅ Подтверждено", reply_markup=None, parse_mode='HTML')
    except TelegramAPIError:
        pass
    await decision_to_user(bot, repo, payment)


async def deny_payment(call, state, repo):
    payment_id = number(call.data.rsplit(':', 1)[1], 1)
    payment = await repo.get_payment(payment_id)
    if not payment or payment['status'] != 'pending':
        await call.answer(msg.ALREADY_DECIDED, show_alert=True)
        return
    await state.set_state(SubDeny.waiting_reason)
    await state.update_data(deny_payment_id=payment_id, deny_message_id=call.message.message_id)
    await call.message.answer(msg.DENY_REASON)
    await call.answer()


async def deny_reason(message, state, repo, bot):
    if len(message.text) > 1000:
        raise BusinessError("Причина должна быть не длиннее 1000 символов.")
    data = await state.get_data()
    payment = await repo.decide_payment(data['deny_payment_id'], False, message.text)
    await state.clear()
    if not payment:
        await message.answer(msg.ALREADY_DECIDED)
        return
    try:
        await bot.edit_message_caption(chat_id=message.chat.id, message_id=data['deny_message_id'],
            caption=msg.admin_payment(payment)+"\n\n❌ Отклонено", reply_markup=None, parse_mode='HTML')
    except TelegramAPIError:
        pass
    await decision_to_user(bot, repo, payment)
    await message.answer("Решение сохранено. Пользователь получит уведомление.")


def build_router():
    router = Router(name='admin')
    router.message.filter(admin_only)
    router.callback_query.filter(admin_only)
    router.message.register(commands, Command(*(name for name, _ in ADMIN_COMMANDS)))
    router.callback_query.register(confirm_payment, F.data.startswith('admin:confirm:'))
    router.callback_query.register(deny_payment, F.data.startswith('admin:deny:'))
    router.message.register(deny_reason, SubDeny.waiting_reason, F.text, ~F.text.startswith('/'))
    return router
