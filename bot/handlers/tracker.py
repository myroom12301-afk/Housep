from aiogram import F, Router
from bot import messages as msg, keyboards as kb
from bot.states import TrackerRequest
from bot.notices import request_to_admin
from bot.utils import edit_screen, number, delete_last_bot_msgs, save_bot_msgs
from db.queries import BusinessError


async def show_trackers(user_id, message, repo, call=None):
    user, used, pending = await repo.tracker_capacity(user_id)
    trackers = await repo.get_trackers(user_id)
    text = f"📡 <b>Ваши трекеры ({used} из {repo.total_slots(user)})</b>" if trackers else msg.NO_TRACKERS
    if pending:
        text += f"\n\n⏳ На настройке: {pending}. Сообщим, когда поиск будет готов."
    markup = kb.tracker_list(trackers) if trackers else kb.no_trackers()
    return await edit_screen(call, text, markup) if call else await message.answer(text, reply_markup=markup, parse_mode='HTML')


async def tracker_menu(message, state, repo, bot):
    await delete_last_bot_msgs(state, bot, message.chat.id)
    await state.clear()
    sent = await show_trackers(message.from_user.id, message, repo)
    await save_bot_msgs(state, sent)


async def tracker_menu_callback(call, state, repo):
    await state.clear()
    await show_trackers(call.from_user.id, call.message, repo, call)
    await call.answer()


async def request_form(call, state, repo):
    user, used, pending = await repo.tracker_capacity(call.from_user.id)
    if not repo.active(user):
        raise BusinessError(msg.NO_SUB)
    if used+pending >= repo.total_slots(user):
        raise BusinessError(msg.LIMIT)
    await state.set_state(TrackerRequest.waiting_description)
    await edit_screen(call, msg.TRACKER_FORM, kb.cancel_tracker())
    await call.answer()


async def request_description(message, state, repo, bot, settings):
    request = await repo.request_tracker(message.from_user.id, message.text)
    await state.clear()
    await message.answer(msg.TRACKER_REQUEST_SENT, reply_markup=kb.reply_menu(), parse_mode='HTML')
    await request_to_admin(bot, repo, settings, request)


async def cancel_request(call, state, repo):
    await state.clear()
    await show_trackers(call.from_user.id, call.message, repo, call)
    await call.answer(msg.CANCELLED)


async def tracker_action(call, repo):
    parts = call.data.split(':')
    if len(parts) != 3:
        raise BusinessError("Откройте список трекеров заново.")
    action, tracker_id = parts[1], number(parts[2], 1)
    tracker = await repo.get_tracker(tracker_id, call.from_user.id)
    if action == 'delete':
        await edit_screen(call, msg.tracker_delete(tracker['name']), kb.tracker_delete_confirm(tracker_id))
    elif action == 'delete_confirm':
        await repo.change_tracker(tracker_id, 'delete', call.from_user.id)
        await show_trackers(call.from_user.id, call.message, repo, call)
    elif action in {'view','pause','resume'}:
        if action != 'view':
            await repo.change_tracker(tracker_id, action, call.from_user.id)
            tracker = await repo.get_tracker(tracker_id, call.from_user.id)
        active = repo.active(await repo.get_user(call.from_user.id))
        await edit_screen(call, msg.tracker_detail(tracker, active), kb.tracker_detail(tracker_id, bool(tracker['is_active'])))
    else:
        raise BusinessError("Неизвестное действие.")
    await call.answer()


def build_router():
    router = Router(name='tracker')
    router.message.register(tracker_menu, F.text == '📡 Мои трекеры')
    router.callback_query.register(tracker_menu_callback, F.data == 'menu:trackers')
    router.callback_query.register(request_form, F.data == 'tracker:add')
    router.callback_query.register(cancel_request, F.data == 'tracker:cancel')
    router.callback_query.register(tracker_action, F.data.startswith('tracker:'))
    router.message.register(request_description, TrackerRequest.waiting_description, F.text, ~F.text.startswith('/'))
    return router
