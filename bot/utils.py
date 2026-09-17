from aiogram import Bot
from aiogram.fsm.context import FSMContext
from aiogram.types import Message, ReplyKeyboardMarkup
from aiogram.exceptions import TelegramBadRequest
from db.queries import BusinessError


async def delete_last_bot_msgs(state: FSMContext, bot: Bot, chat_id: int):
    data = await state.get_data()
    msg_ids = data.get("last_bot_msgs", [])
    for msg_id in msg_ids:
        try:
            await bot.delete_message(chat_id, msg_id)
        except Exception:
            pass
    await state.update_data(last_bot_msgs=[])


async def save_bot_msgs(state: FSMContext, *messages: Message):
    await state.update_data(last_bot_msgs=[m.message_id for m in messages
        if not isinstance(m.reply_markup, ReplyKeyboardMarkup)])


async def safe_delete(message):
    try:
        await message.delete()
    except TelegramBadRequest:
        pass


async def edit_screen(call, text, markup=None):
    if not call.message.text:
        sent = await call.message.answer(text, reply_markup=markup, parse_mode="HTML")
        await safe_delete(call.message)
        return sent
    try:
        return await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    except TelegramBadRequest as error:
        if "message is not modified" not in str(error):
            raise


def number(value, minimum=0, maximum=10**16):
    try:
        result = int(value)
    except (TypeError, ValueError):
        raise BusinessError("Неверный числовой параметр. Откройте меню заново.") from None
    if not minimum <= result <= maximum:
        raise BusinessError("Значение выходит за допустимые границы.")
    return result
