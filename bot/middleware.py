from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery

from db.queries import BusinessError
from . import messages as msg, keyboards as kb


class AccessMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        actor = event.from_user
        message = event.message if isinstance(event, CallbackQuery) else event
        if not actor or not message:
            return
        if message.chat.type != 'private':
            if isinstance(event, CallbackQuery):
                await event.answer(msg.PRIVATE_ONLY, show_alert=True)
            else:
                await message.answer(msg.PRIVATE_ONLY)
            return
        user = await data['repo'].register_user(actor.id, actor.username)
        if user['is_blocked'] and actor.id != data['settings'].admin_id:
            if isinstance(event, CallbackQuery):
                await event.answer(msg.BLOCKED, show_alert=True)
            else:
                await message.answer(msg.BLOCKED)
            return
        try:
            return await handler(event, data)
        except BusinessError as error:
            if isinstance(event, CallbackQuery):
                await event.answer(str(error), show_alert=True)
            else:
                await message.answer(str(error), parse_mode=None, reply_markup=kb.reply_menu())
