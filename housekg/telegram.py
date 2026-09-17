import asyncio
import html

from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter, TelegramBadRequest, TelegramForbiddenError

from .models import Listing


def notification_text(item: Listing, tracker_name: str) -> str:
    # Site/user text is never interpreted as Telegram HTML.
    escape = html.escape
    return (
        f"🏠 <b>{escape(tracker_name)}</b>\n\n"
        f"<b>{escape(item.title)}</b>\n"
        f"{escape(item.price_text or 'Цена не указана')}\n"
        f"{escape(item.address)}\n"
        f"{escape(item.published_text)}\n"
        f"{'VIP · ' if item.is_vip else ''}"
        f'<a href="{escape(item.url, quote=True)}">Открыть объявление</a>'
    )


def telegram_notifier(bot: Bot, chat_id: int, tracker_name: str):
    async def send(item: Listing) -> bool:
        # A failed delivery remains pending in SQLite for the next cycle.
        try:
            text = notification_text(item, tracker_name)
            if item.image_url and len(text) <= 950:
                try:
                    await bot.send_photo(chat_id, item.image_url, caption=text, parse_mode="HTML")
                    await asyncio.sleep(1)
                    return True
                except TelegramBadRequest:
                    pass  # Invalid/unavailable image: retain the announcement as text.
            await bot.send_message(
                chat_id, text, parse_mode="HTML"
            )
        except (TelegramRetryAfter, TelegramForbiddenError):
            return False
        await asyncio.sleep(1)
        return True

    return send
