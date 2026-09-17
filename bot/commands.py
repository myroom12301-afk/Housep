"""Telegram command menus, with management commands scoped to the admin chat."""

import logging

from aiogram.exceptions import TelegramAPIError
from aiogram.types import BotCommand, BotCommandScopeChat

logger = logging.getLogger(__name__)

PUBLIC_COMMANDS = (
    ('start', 'Главное меню'),
    ('help', 'Помощь и поддержка'),
    ('cancel', 'Отменить действие'),
)
ADMIN_COMMANDS = (
    ('admin', 'Все команды администратора'),
    ('stats', 'Статистика сервиса'),
    ('users', 'Пользователи и их трекеры'),
    ('payments', 'Чеки на проверке'),
    ('requests', 'Заявки на настройку поиска'),
    ('activate', 'Начислить дни: user_id дни'),
    ('addtracker', 'Добавить поиск: user_id URL Название'),
    ('pausetracker', 'Приостановить поиск: tracker_id'),
    ('deltracker', 'Удалить поиск: tracker_id'),
    ('addextra', 'Добавить слот: user_id'),
    ('block', 'Заблокировать: user_id'),
    ('unblock', 'Разблокировать: user_id'),
    ('closerequest', 'Закрыть заявку на поиск: request_id'),
)


async def set_public_commands(bot):
    await bot.set_my_commands([
        BotCommand(command=name, description=description)
        for name, description in PUBLIC_COMMANDS
    ])


async def set_admin_commands(bot, admin_id):
    try:
        await bot.set_my_commands([
            BotCommand(command=name, description=description)
            for name, description in PUBLIC_COMMANDS + ADMIN_COMMANDS
        ], scope=BotCommandScopeChat(chat_id=admin_id))
    except TelegramAPIError:
        # An admin who has not opened the bot yet has no accessible private chat.
        # /start retries registration, including after a transient Telegram error.
        logger.warning('Не удалось обновить меню администратора; повторите /start')
