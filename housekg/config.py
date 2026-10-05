"""Configuration from .env, with process environment taking precedence."""

import math
import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import dotenv_values

from .models import PAGES_TO_CHECK

DEFAULT_ENV_FILE = Path(__file__).resolve().parent.parent / ".env"


@dataclass(frozen=True)
class Settings:
    bot_token: str = field(repr=False)
    pages: int
    interval: float
    db: Path
    browser_channel: str | None
    admin_id: int = 0
    bot_name: str = "HouseRadar"
    admin_username: str = "@Fredwn"
    support_wa: str = ""
    payment_details: str = ""
    qr_image: Path | None = None
    subscription_price: int = 1500
    base_trackers: int = 3
    max_trackers: int = 10
    subscription_days: int = 30
    slot_price_4_5: int = 1000
    slot_price_6_7: int = 2000
    slot_price_8_10: int = 3000
    tg_proxy: str = field(default="", repr=False)
    browser_mode: str = "browser"
    delay_min: float = 2
    delay_max: float = 5

    @property
    def browser_state(self) -> Path:
        return self.db.with_suffix(".browser-state.json")

    def slot_price(self, current_total: int) -> int:
        if current_total >= self.max_trackers:
            raise ValueError("Достигнут максимум слотов")
        return (self.slot_price_4_5 if current_total < 5 else
                self.slot_price_6_7 if current_total < 7 else self.slot_price_8_10)

    def validate_bot(self):
        if not self.bot_token or self.admin_id <= 0:
            raise ValueError("Заполните BOT_TOKEN и ADMIN_ID в .env")
        if not self.payment_details.strip() and not (self.qr_image and self.qr_image.is_file()):
            raise ValueError("Заполните PAYMENT_DETAILS или укажите существующий QR_IMAGE_PATH")


def load_settings(env_file: Path = DEFAULT_ENV_FILE) -> Settings:
    env_file = Path(env_file).resolve()
    values = {**dotenv_values(env_file), **os.environ}
    try:
        pages = int(values.get("HOUSE_PAGES") or PAGES_TO_CHECK)
        interval = float(values.get("CHECK_INTERVAL_MINUTES") or 10)
        delay_min = float(values.get("HOUSE_DELAY_MIN_SECONDS") or 2)
        delay_max = float(values.get("HOUSE_DELAY_MAX_SECONDS") or 5)
        admin_id = int(values.get("ADMIN_ID") or 0)
        prices = {key: int(values.get(key) or default) for key, default in {
            "SUBSCRIPTION_PRICE": 1500, "EXTRA_SLOT_PRICE_4_5": 1000,
            "EXTRA_SLOT_PRICE_6_7": 2000, "EXTRA_SLOT_PRICE_8_10": 3000,
        }.items()}
    except (ValueError, TypeError):
        raise ValueError("Лимит страниц, интервал, паузы, ADMIN_ID и цены должны быть числами") from None
    if pages < 1 or not math.isfinite(interval) or interval <= 0 or min(prices.values()) <= 0:
        raise ValueError("Лимит страниц, интервал и цены должны быть положительными")
    if not math.isfinite(delay_min) or not math.isfinite(delay_max) or not 0 <= delay_min <= delay_max:
        raise ValueError("Паузы House.kg: 0 <= HOUSE_DELAY_MIN_SECONDS <= HOUSE_DELAY_MAX_SECONDS")
    browser_mode = values.get("HOUSE_BROWSER_MODE") or "browser"
    if browser_mode not in {"browser", "html"}:
        raise ValueError("HOUSE_BROWSER_MODE: browser или html")
    channel = values.get("BROWSER_CHANNEL") or None
    if channel not in {None, "chrome", "msedge"}:
        raise ValueError("BROWSER_CHANNEL: пустое значение, chrome или msedge")
    db = Path(values.get("DB_PATH") or "housekg.db")
    if not db.is_absolute():
        db = env_file.parent / db
    qr = Path(values["QR_IMAGE_PATH"]) if values.get("QR_IMAGE_PATH") else None
    if qr and not qr.is_absolute():
        qr = env_file.parent / qr
    return Settings(
        bot_token=values.get("BOT_TOKEN") or "",
        pages=pages, interval=interval, db=db, browser_channel=channel,
        admin_id=admin_id, bot_name=values.get("BOT_NAME") or "HouseRadar",
        admin_username=values.get("ADMIN_USERNAME") or "@Fredwn",
        support_wa=values.get("SUPPORT_WA") or "",
        payment_details=values.get("PAYMENT_DETAILS") or "", qr_image=qr,
        subscription_price=prices["SUBSCRIPTION_PRICE"],
        slot_price_4_5=prices["EXTRA_SLOT_PRICE_4_5"],
        slot_price_6_7=prices["EXTRA_SLOT_PRICE_6_7"],
        slot_price_8_10=prices["EXTRA_SLOT_PRICE_8_10"],
        tg_proxy=values.get("TG_PROXY") or "",
        browser_mode=browser_mode, delay_min=delay_min, delay_max=delay_max,
    )
