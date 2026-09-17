from aiogram import F, Router
from aiogram.filters import Command, CommandStart

from bot import keyboards as kb, messages as msg
from bot.commands import set_admin_commands
from bot.utils import delete_last_bot_msgs, save_bot_msgs


async def start(message, state, repo, settings, bot):
    await state.clear()
    if message.from_user.id == settings.admin_id and message.chat.type == 'private':
        await set_admin_commands(bot, settings.admin_id)
    await message.answer(msg.welcome(settings), parse_mode='HTML', reply_markup=kb.reply_menu())
    payment = await repo.open_payment(message.from_user.id)
    if payment:
        from .subscription import show_open_payment
        await show_open_payment(message, state, settings, payment)


async def help_screen(message, state, bot, settings):
    await state.clear()
    await delete_last_bot_msgs(state, bot, message.chat.id)
    sent = await message.answer(msg.help_text(settings, message.from_user.id), parse_mode='HTML', reply_markup=kb.reply_menu())
    await save_bot_msgs(state, sent)


async def cancel(message, state, repo):
    payment = await repo.open_payment(message.from_user.id)
    if payment and payment['status'] == 'awaiting_receipt':
        await repo.cancel_payment(message.from_user.id, payment['id'])
    await state.clear()
    await message.answer(msg.CANCELLED, reply_markup=kb.reply_menu())


def build_router():
    router = Router(name='start')
    router.message.register(start, CommandStart())
    router.message.register(help_screen, Command('help'))
    router.message.register(help_screen, F.text == '❓ Помощь')
    router.message.register(cancel, Command('cancel'))
    return router
