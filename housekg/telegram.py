import asyncio
import html
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter, TelegramBadRequest, TelegramForbiddenError

from .models import Listing


@dataclass
class DeliveryState:
    retry_at: float = 0
    forbidden_until: dict[int, float] = field(default_factory=dict)


def _short(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[:limit-1] + '…'


def notification_text(item: Listing, tracker_name: str) -> str:
    # Site/user text is never interpreted as Telegram HTML.
    escape = html.escape
    publication = item.published_text
    if item.published_earliest is not None and item.published_latest is not None:
        # Cached relative labels such as '1 hour ago' become misleading later.
        local = timezone(timedelta(hours=6))
        lower = datetime.fromtimestamp(item.published_earliest, local).strftime('%d.%m.%Y %H:%M')
        upper = datetime.fromtimestamp(item.published_latest, local).strftime('%d.%m.%Y %H:%M')
        publication = f'Добавлено: {lower} — {upper} (Бишкек, оценка)'
    return (
        f"🏠 <b>{escape(_short(tracker_name, 80))}</b>\n\n"
        f"<b>{escape(_short(item.title, 300))}</b>\n"
        f"{escape(_short(item.price_text or 'Цена не указана', 100))}\n"
        f"{escape(_short(item.address, 300))}\n"
        f"{escape(_short(publication, 150))}\n"
        f"{'VIP · ' if item.is_vip else ''}"
        f'<a href="{escape(item.url, quote=True)}">Открыть объявление</a>'
    )


def telegram_notifier(bot: Bot, chat_id: int, tracker_name: str, *, state: DeliveryState | None = None):
    state = state if state is not None else DeliveryState()

    async def send(item: Listing) -> bool:
        now = time.monotonic()
        if now < max(state.retry_at, state.forbidden_until.get(chat_id, 0)):
            return False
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
        except TelegramRetryAfter as error:
            state.retry_at = time.monotonic() + error.retry_after
            return False
        except TelegramForbiddenError:
            state.forbidden_until[chat_id] = time.monotonic() + 600
            return False
        await asyncio.sleep(1)
        return True

    return send
