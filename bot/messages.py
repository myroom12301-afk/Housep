"""Russian product copy. Dynamic/user-supplied values are HTML-escaped here."""
from datetime import date
from html import escape

MENU_HINT = "Выберите раздел 👇"
BLOCKED = "🚫 Ваш аккаунт заблокирован. Обратитесь в поддержку."
PRIVATE_ONLY = "Откройте личный чат с ботом и нажмите /start."
NO_TRACKERS = "📡 <b>Мои трекеры</b>\n\nПока здесь пусто. Опишите, какую недвижимость ищете, — мы настроим поиск."
TRACKER_FORM = (
    "📡 <b>Настроим поиск для вас</b>\n\n"
    "Напишите одним сообщением:\n"
    "• покупка или аренда, тип недвижимости;\n"
    "• город, район и бюджет;\n"
    "• комнаты, площадь и другие пожелания.\n\n"
    "Например: <i>Снять двухкомнатную квартиру в Бишкеке, в районе Политеха, "
    "до 45 000 сом в месяц, с мебелью, на долгий срок.</i>\n\n"
    "Подбирать ссылки и разбираться в фильтрах не нужно — это сделаем мы."
)
TRACKER_REQUEST_SENT = "✅ <b>Заявка принята!</b>\nАдминистратор настроит поиск и сообщит, когда трекер будет готов."
NO_SUB = "Для настройки трекеров нужна активная подписка. Откройте раздел «Подписка»."
LIMIT = "Все слоты заняты трекерами или заявками. Дождитесь настройки, удалите трекер или добавьте слот."
PAYMENT_RECEIVED = "⏳ <b>Чек получен</b>\nЗаявка передана на ручную проверку. Сообщим о результате здесь."
RECEIPT_PROMPT = "Отправьте фото, изображение или PDF чека. Для выхода нажмите «Отмена» или /cancel."
PAYMENT_PENDING = "⏳ <b>Оплата на проверке</b>\nЧек уже получен. Повторно отправлять его не нужно — дождитесь решения администратора."
CANCELLED = "Действие отменено."
ALREADY_DECIDED = "Эта заявка уже обработана."
DENY_REASON = "Напишите причину отказа одним сообщением. Для отмены — /cancel."
FALLBACK = "Используйте меню ниже. Если нужна помощь — нажмите «❓ Помощь»."


def fmt_date(value):
    return date.fromisoformat(value).strftime("%d.%m.%Y")


def welcome(settings):
    return (
        f"🏡 <b>{escape(settings.bot_name)}</b>\n"
        "Новые объявления о недвижимости с House.kg — в вашем Telegram.\n\n"
        "Ищете квартиру, дом или помещение? Мы будем проверять предложения по вашим пожеланиям.\n\n"
        "<b>Три шага к своему поиску</b>\n"
        "1. Оформите подписку.\n2. Расскажите, что ищете.\n"
        "3. Получайте подходящие новые объявления после проверки.\n\n"
        "Будут приходить объявления, опубликованные после создания вашего трекера."
    )


def support(settings):
    lines = [f"👤 Telegram: {escape(settings.admin_username)}"]
    if settings.support_wa:
        lines.append(f"📱 WhatsApp: {escape(settings.support_wa)}")
    return "\n".join(lines)


def help_text(settings, user_id):
    return (
        f"❓ <b>Помощь · {escape(settings.bot_name)}</b>\n\n"
        "В «Подписке» можно оплатить доступ, продлить его и добавить слоты.\n"
        "В «Моих трекерах» — заказать поиск, поставить его на паузу или удалить.\n\n"
        "В одном трекере сохраняется один набор пожеланий. Новые объявления приходят после проверки, "
        "поэтому время доставки зависит от количества поисков и доступности сайта.\n"
        "Уведомления приходят только о впервые найденных объявлениях не старше двух суток.\n\n"
        f"{support(settings)}\n\nВаш ID для поддержки: <code>{user_id}</code>"
    )


def subscription(settings, repo, user, used):
    if repo.active(user):
        days = (date.fromisoformat(user['subscription_until']) - repo.today()).days
        return (
            "✅ <b>Подписка активна</b>\n\n"
            f"📅 До {fmt_date(user['subscription_until'])} · осталось {days} дн.\n"
            f"📡 Трекеров: {used} из {repo.total_slots(user)}\n\n"
            "Продление прибавляется к текущему сроку. Купленные дополнительные слоты сохраняются."
        )
    return (
        "💳 <b>Подписка на поиск недвижимости</b>\n\n"
        f"📦 {settings.subscription_days} дней · {settings.base_trackers} трекера\n"
        "• Покупка и аренда на House.kg\n• Настройка поиска по вашим пожеланиям\n"
        "• Новые подходящие объявления в Telegram\n• Пауза и управление трекерами\n\n"
        f"<b>{settings.subscription_price:,} сом / 30 дней</b>".replace(',', ' ')
    )


def payment_screen(settings, payment):
    purpose = (f"Дополнительные слоты: {payment['slot_count']}" if payment['kind'] == 'extra_slots'
               else f"Подписка: {payment['days']} дней")
    details = escape(settings.payment_details) if settings.payment_details else "Оплатите по QR-коду выше."
    return (
        f"💳 <b>Оплата · заявка №{payment['id']}</b>\n\n{purpose}\n"
        f"Сумма: <b>{payment['amount']:,} сом</b>\n\n{details}\n\n"
        "После оплаты отправьте фото или PDF чека. Оплату подтверждает администратор.\n\n"
        f"{support(settings)}"
    ).replace(',', ' ')


def renewal_counter(until, days):
    return (f"🔄 <b>Продление подписки</b>\n\nТекущий срок: до {fmt_date(until)}\n"
            f"Выберите срок с шагом 30 дней:\n\n<b>{days} дней</b>")


def renewal_summary(days, until, amount):
    return (f"🔄 <b>Проверьте продление</b>\n\nДобавим: {days} дней\n"
            f"Новый срок: до {fmt_date(until)}\nСумма: <b>{amount} сом</b>")


def slots_counter(total, count, amount, next_price):
    return (f"➕ <b>Дополнительные слоты</b>\n\nУ вас: {total} из 10\n"
            f"Выбрано: <b>{count}</b> · сумма {amount} сом\n"
            + (f"Следующий слот: {next_price} сом\n" if next_price else "Достигнут максимум слотов.\n")
            + "\nРазовая покупка: слоты не сгорают. Работают при активной подписке.")


def slots_summary(total, count, amount):
    return (f"➕ <b>Проверьте покупку</b>\n\nДобавим слотов: {count}\n"
            f"Всего станет: {total+count} из 10\nРазовая оплата: <b>{amount} сом</b>")


def tracker_detail(tracker, active_subscription=True):
    status = "активен ✅" if tracker['is_active'] else "на паузе ⏸"
    if not active_subscription:
        status += " · ожидает продления подписки"
    return (f"📡 <b>{escape(tracker['name'])}</b>\n\nСтатус: {status}\n"
            f"Добавлен: {fmt_date(tracker['created_at'][:10])}\n\n"
            "На паузе трекер продолжает занимать слот. Удаление освобождает его.")


def tracker_ready(name):
    return (f"✅ <b>Поиск «{escape(name)}» настроен!</b>\n\n"
            "После первого обзора выдачи начнём присылать новые подходящие объявления.")


def tracker_delete(name):
    return f"Удалить трекер «<b>{escape(name)}</b>»?\nСлот освободится. Для нового поиска понадобится новая заявка."


def admin_payment(payment):
    purpose = (f"+{payment['slot_count']} слотов" if payment['kind'] == 'extra_slots' else f"+{payment['days']} дней")
    return (f"💰 <b>Чек №{payment['id']}</b>\nПользователь: <code>{payment['user_id']}</code>\n"
            f"{purpose} · <b>{payment['amount']} сом</b>\n\nПроверьте поступление перед подтверждением.")


def payment_result(payment):
    if payment['status'] == 'rejected':
        return f"❌ <b>Оплата не подтверждена</b>\nПричина: {escape(payment['reason'])}\nМожно обратиться в поддержку или оформить новую заявку."
    if payment['kind'] == 'extra_slots':
        return f"✅ <b>Слоты добавлены!</b>\nТеперь доступно {payment['result']} слотов."
    return f"✅ <b>Подписка {'продлена' if payment['kind'] == 'renewal' else 'активирована'}!</b>\nАктивна до <b>{fmt_date(payment['result'])}</b>."


def admin_request(request):
    return (f"📡 <b>Заявка на трекер №{request['id']}</b>\n"
            f"Пользователь: <code>{request['user_id']}</code>\n\n{escape(request['description'])}\n\n"
            f"Настройте фильтры House.kg, затем:\n<code>/addtracker {request['user_id']} URL Название</code>\n"
            f"Закрыть заявку без создания: <code>/closerequest {request['id']}</code>")


ADMIN_HELP = (
    "🛠 <b>Управление HouseRadar</b>\n\n"
    "/payments — чеки на проверке\n/requests — заявки на поиск\n"
    "/users — пользователи и трекеры\n/stats — статистика\n\n"
    "<code>/activate user_id дни</code>\n"
    "<code>/addtracker user_id URL Название</code>\n"
    "<code>/pausetracker tracker_id</code>\n<code>/deltracker tracker_id</code>\n"
    "<code>/addextra user_id</code>\n<code>/block user_id</code>\n<code>/unblock user_id</code>\n"
    "<code>/closerequest request_id</code>\n\n"
    "Оплаты подтверждайте кнопками под чеком: повторное нажатие не начисляет доступ повторно."
)
