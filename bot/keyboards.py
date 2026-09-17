from aiogram.types import (
    InlineKeyboardMarkup, ReplyKeyboardMarkup,
    KeyboardButton,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder, ReplyKeyboardBuilder


# ---------------------------------------------------------------------------
# Persistent reply keyboard (main navigation)
# ---------------------------------------------------------------------------

def reply_menu() -> ReplyKeyboardMarkup:
    kb = ReplyKeyboardBuilder()
    kb.button(text="💳 Подписка")
    kb.button(text="📡 Мои трекеры")
    kb.button(text="❓ Помощь")
    kb.adjust(2, 1)
    return kb.as_markup(resize_keyboard=True, is_persistent=True)


# ---------------------------------------------------------------------------
# Subscription inline keyboards
# ---------------------------------------------------------------------------

def sub_not_active() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="Оформить подписку на 30 дней", callback_data="sub:buy")
    kb.adjust(1)
    return kb.as_markup()


def sub_active() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="➕ Продлить подписку", callback_data="sub:renew")
    kb.button(text="➕ Добавить слот трекера", callback_data="sub:add_slot")
    kb.adjust(1)
    return kb.as_markup()


def sub_renew_counter(days: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="−30", callback_data=f"renew:minus:{days}")
    kb.button(text="+30", callback_data=f"renew:plus:{days}")
    if days > 0:
        kb.button(text="✅ Далее", callback_data=f"renew:next:{days}")
        kb.button(text="◀️ Назад", callback_data="menu:subscription")
        kb.adjust(2, 1, 1)
    else:
        kb.button(text="◀️ Назад", callback_data="menu:subscription")
        kb.adjust(2, 1)
    return kb.as_markup()


def sub_renew_summary(days: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Оформить", callback_data=f"renew:confirm:{days}")
    kb.button(text="◀️ Назад", callback_data=f"renew:back:{days}")
    kb.adjust(2)
    return kb.as_markup()


def slots_counter(count: int, current_total: int, max_slots: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="−1", callback_data=f"slots:minus:{count}:{current_total}")
    kb.button(text="+1", callback_data=f"slots:plus:{count}:{current_total}")
    if count > 0:
        kb.button(text="✅ Далее", callback_data=f"slots:next:{count}:{current_total}")
        kb.button(text="◀️ Назад", callback_data="menu:subscription")
        kb.adjust(2, 1, 1)
    else:
        kb.button(text="◀️ Назад", callback_data="menu:subscription")
        kb.adjust(2, 1)
    return kb.as_markup()


def slots_summary(count: int, current_total: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Оформить", callback_data=f"slots:confirm:{count}:{current_total}")
    kb.button(text="◀️ Назад", callback_data=f"slots:back:{count}:{current_total}")
    kb.adjust(2)
    return kb.as_markup()


def cancel_payment(payment_id: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="◀️ Отмена", callback_data=f"sub:cancel_payment:{payment_id}")
    return kb.as_markup()


def retry_sub() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="🔄 Попробовать снова", callback_data="sub:buy")
    return kb.as_markup()


def go_to_trackers() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="📡 Перейти к трекерам", callback_data="menu:trackers")
    return kb.as_markup()


# ---------------------------------------------------------------------------
# Admin confirmation
# ---------------------------------------------------------------------------

def admin_confirm_sub(payment_id: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Подтвердить", callback_data=f"admin:confirm:{payment_id}")
    kb.button(text="❌ Отказать", callback_data=f"admin:deny:{payment_id}")
    kb.adjust(2)
    return kb.as_markup()


# ---------------------------------------------------------------------------
# Trackers inline keyboards
# ---------------------------------------------------------------------------

def no_trackers() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="➕ Добавить трекер", callback_data="tracker:add")
    kb.adjust(1)
    return kb.as_markup()


def tracker_list(trackers: list[dict]) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for t in trackers:
        status = "✅" if t["is_active"] else "⏸"
        kb.button(text=f"{status} {t['name']}", callback_data=f"tracker:view:{t['id']}")
    kb.button(text="➕ Добавить", callback_data="tracker:add")
    kb.adjust(1)
    return kb.as_markup()


def tracker_detail(tracker_id: int, is_active: bool) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    if is_active:
        kb.button(text="⏸ Пауза", callback_data=f"tracker:pause:{tracker_id}")
    else:
        kb.button(text="▶️ Возобновить", callback_data=f"tracker:resume:{tracker_id}")
    kb.button(text="🗑 Удалить", callback_data=f"tracker:delete:{tracker_id}")
    kb.button(text="◀️ Назад", callback_data="menu:trackers")
    kb.adjust(2, 1)
    return kb.as_markup()


def tracker_delete_confirm(tracker_id: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Удалить", callback_data=f"tracker:delete_confirm:{tracker_id}")
    kb.button(text="◀️ Отмена", callback_data=f"tracker:view:{tracker_id}")
    kb.adjust(2)
    return kb.as_markup()


def cancel_tracker() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="◀️ Отмена", callback_data="tracker:cancel")
    return kb.as_markup()


# ---------------------------------------------------------------------------
# Reminders / promo
# ---------------------------------------------------------------------------

def renew_sub() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="💳 Продлить подписку", callback_data="sub:renew")
    return kb.as_markup()


def add_slot() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="➕ Добавить слот", callback_data="sub:add_slot")
    return kb.as_markup()
