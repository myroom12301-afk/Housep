import asyncio
from datetime import date, timedelta

from housekg.parser import search_url
from .database import connection, now, today


class BusinessError(ValueError):
    """An expected business rule violation, safe to display to the user."""


async def row(db, sql, args=()):
    async with db.execute(sql, args) as cursor:
        result = await cursor.fetchone()
        return dict(result) if result else None


async def rows(db, sql, args=()):
    async with db.execute(sql, args) as cursor:
        return [dict(result) for result in await cursor.fetchall()]


class Repository:
    def __init__(self, settings, *, today_fn=today):
        self.settings = settings
        self.path = settings.db
        self.today = today_fn
        self.notification_lock = asyncio.Lock()

    def active(self, user):
        return bool(user and not user['is_blocked'] and user['subscription_until']
                    and user['subscription_until'] > self.today().isoformat())

    def total_slots(self, user):
        return self.settings.base_trackers + user['extra_trackers']

    async def _user(self, db, user_id):
        user = await row(db, "SELECT * FROM users WHERE user_id = ?", (user_id,))
        if not user:
            raise BusinessError("Пользователь не найден. Сначала нужно нажать /start в боте.")
        return user

    async def register_user(self, user_id, username):
        async with connection(self.path, write=True) as db:
            await db.execute(
                "INSERT INTO users(user_id, username, created_at) VALUES(?,?,?) "
                "ON CONFLICT(user_id) DO UPDATE SET username=excluded.username",
                (user_id, username, now()),
            )
            return await self._user(db, user_id)

    async def get_user(self, user_id):
        async with connection(self.path) as db:
            return await row(db, "SELECT * FROM users WHERE user_id=?", (user_id,))

    async def get_users(self):
        async with connection(self.path) as db:
            return await rows(db, "SELECT * FROM users ORDER BY user_id")

    async def _extend(self, db, user, days):
        if not 1 <= days <= 3650:
            raise BusinessError("Срок должен быть от 1 до 3650 дней.")
        if user['is_blocked']:
            raise BusinessError("Пользователь заблокирован.")
        base = max(self.today(), date.fromisoformat(user['subscription_until'])) if user['subscription_until'] else self.today()
        until = (base + timedelta(days=days)).isoformat()
        await db.execute("UPDATE users SET subscription_until=? WHERE user_id=?", (until, user['user_id']))
        return until

    async def activate(self, user_id, days):
        async with connection(self.path, write=True) as db:
            return await self._extend(db, await self._user(db, user_id), days)

    async def add_extra(self, user_id, count=1):
        async with connection(self.path, write=True) as db:
            user = await self._user(db, user_id)
            total = self.total_slots(user) + count
            if count < 1 or total > self.settings.max_trackers:
                raise BusinessError("Можно иметь не больше 10 слотов.")
            await db.execute("UPDATE users SET extra_trackers=extra_trackers+? WHERE user_id=?", (count, user_id))
            return total

    async def block(self, user_id, blocked):
        async with connection(self.path, write=True) as db:
            await self._user(db, user_id)
            await db.execute("UPDATE users SET is_blocked=? WHERE user_id=?", (int(blocked), user_id))

    async def get_trackers(self, user_id):
        async with connection(self.path) as db:
            return await rows(db, "SELECT * FROM trackers WHERE user_id=? AND is_deleted=0 ORDER BY id", (user_id,))

    async def get_tracker(self, tracker_id, owner_id=None):
        async with connection(self.path) as db:
            item = await row(db, "SELECT * FROM trackers WHERE id=? AND is_deleted=0", (tracker_id,))
        if not item or (owner_id is not None and item['user_id'] != owner_id):
            raise BusinessError("Трекер не найден или принадлежит другому пользователю.")
        return item

    async def tracker_capacity(self, user_id):
        async with connection(self.path) as db:
            user = await self._user(db, user_id)
            used = await row(db, "SELECT COUNT(*) AS n FROM trackers WHERE user_id=? AND is_deleted=0", (user_id,))
            pending = await row(db, "SELECT COUNT(*) AS n FROM tracker_requests WHERE user_id=? AND status='pending'", (user_id,))
        return user, used['n'], pending['n']

    async def request_tracker(self, user_id, description):
        if not 5 <= len(description.strip()) <= 2000:
            raise BusinessError("Опишите поиск подробнее: от 5 до 2000 символов.")
        async with connection(self.path, write=True) as db:
            user = await self._user(db, user_id)
            if not self.active(user):
                raise BusinessError("Для настройки трекера нужна активная подписка.")
            used = await row(db, "SELECT COUNT(*) AS n FROM trackers WHERE user_id=? AND is_deleted=0", (user_id,))
            pending = await row(db, "SELECT COUNT(*) AS n FROM tracker_requests WHERE user_id=? AND status='pending'", (user_id,))
            if used['n'] + pending['n'] >= self.total_slots(user):
                raise BusinessError("Все слоты заняты трекерами или заявками. Дождитесь настройки или добавьте слот.")
            cursor = await db.execute(
                "INSERT INTO tracker_requests(user_id,description,created_at) VALUES(?,?,?)",
                (user_id, description.strip(), now()),
            )
            return await row(db, "SELECT * FROM tracker_requests WHERE id=?", (cursor.lastrowid,))

    async def add_tracker(self, user_id, name, url):
        url = search_url(url)
        if not name.strip() or len(name) > 80:
            raise BusinessError("Название трекера должно содержать от 1 до 80 символов.")
        async with connection(self.path, write=True) as db:
            user = await self._user(db, user_id)
            if not self.active(user):
                raise BusinessError("У пользователя нет активной подписки.")
            used = await row(db, "SELECT COUNT(*) AS n FROM trackers WHERE user_id=? AND is_deleted=0", (user_id,))
            if used['n'] >= self.total_slots(user):
                raise BusinessError("Достигнут лимит трекеров.")
            if await row(db, "SELECT id FROM trackers WHERE user_id=? AND house_url=? AND is_deleted=0", (user_id, url)):
                raise BusinessError("Такой поиск уже добавлен этому пользователю.")
            cursor = await db.execute("INSERT INTO trackers(user_id,name,house_url,created_at) VALUES(?,?,?,?)", (user_id, name.strip(), url, now()))
            await db.execute(
                "UPDATE tracker_requests SET status='completed' WHERE id=(SELECT id FROM tracker_requests "
                "WHERE user_id=? AND status='pending' ORDER BY id LIMIT 1)", (user_id,),
            )
            return cursor.lastrowid

    async def change_tracker(self, tracker_id, action, owner_id=None):
        if action not in {'pause', 'resume', 'delete'}:
            raise BusinessError("Неизвестное действие.")
        async with connection(self.path, write=True) as db:
            tracker = await row(db, "SELECT * FROM trackers WHERE id=? AND is_deleted=0", (tracker_id,))
            if not tracker or (owner_id is not None and tracker['user_id'] != owner_id):
                raise BusinessError("Трекер не найден.")
            if action == 'resume' and not self.active(await self._user(db, tracker['user_id'])):
                raise BusinessError("Продлите подписку, чтобы возобновить трекер.")
            await db.execute("UPDATE trackers SET is_active=?, is_deleted=? WHERE id=?", (int(action == 'resume'), int(action == 'delete'), tracker_id))

    async def active_trackers(self):
        async with connection(self.path) as db:
            return await rows(db,
                "SELECT t.* FROM trackers t JOIN users u ON u.user_id=t.user_id "
                "WHERE t.is_active=1 AND t.is_deleted=0 AND u.is_blocked=0 AND u.subscription_until>? ORDER BY t.id",
                (self.today().isoformat(),))

    async def can_deliver(self, tracker_id):
        async with connection(self.path) as db:
            return bool(await row(db,
                "SELECT t.id FROM trackers t JOIN users u ON u.user_id=t.user_id "
                "WHERE t.id=? AND t.is_active=1 AND t.is_deleted=0 AND u.is_blocked=0 AND u.subscription_until>?",
                (tracker_id, self.today().isoformat())))

    async def open_payment(self, user_id):
        async with connection(self.path) as db:
            return await row(db, "SELECT * FROM payments WHERE user_id=? AND status IN ('awaiting_receipt','pending')", (user_id,))

    async def checkout(self, user_id, kind, *, days=0, count=0):
        async with connection(self.path, write=True) as db:
            user = await self._user(db, user_id)
            if user['is_blocked']:
                raise BusinessError("Ваш аккаунт заблокирован. Обратитесь в поддержку.")
            if await row(db, "SELECT id FROM payments WHERE user_id=? AND status IN ('awaiting_receipt','pending')", (user_id,)):
                raise BusinessError("У вас уже есть заявка на оплату. Откройте раздел «Подписка».")
            total = self.total_slots(user)
            if kind in {'new_sub', 'renewal'}:
                days = self.settings.subscription_days if kind == 'new_sub' else days
                if days < 30 or days > 360 or days % 30:
                    raise BusinessError("Продление: от 30 до 360 дней, шаг 30 дней.")
                count = 0
                amount = days // 30 * self.settings.subscription_price
            elif kind == 'extra_slots':
                if not self.active(user):
                    raise BusinessError("Для покупки слотов нужна активная подписка.")
                if count < 1 or total + count > self.settings.max_trackers:
                    raise BusinessError("Выберите доступное количество слотов.")
                days = 0
                amount = sum(self.settings.slot_price(total+i) for i in range(count))
            else:
                raise BusinessError("Неизвестный тип оплаты.")
            cursor = await db.execute(
                "INSERT INTO payments(user_id,kind,days,slot_count,base_slots,amount,created_at) VALUES(?,?,?,?,?,?,?)",
                (user_id, kind, days, count, total, amount, now()),
            )
            return await row(db, "SELECT * FROM payments WHERE id=?", (cursor.lastrowid,))

    async def cancel_payment(self, user_id, payment_id):
        async with connection(self.path, write=True) as db:
            await db.execute("UPDATE payments SET status='cancelled' WHERE id=? AND user_id=? AND status='awaiting_receipt'", (payment_id, user_id))

    async def submit_receipt(self, user_id, file_id, kind):
        if kind not in {'photo', 'document'}:
            raise BusinessError("Отправьте фото или PDF чека.")
        async with connection(self.path, write=True) as db:
            payment = await row(db, "SELECT * FROM payments WHERE user_id=? AND status='awaiting_receipt'", (user_id,))
            if not payment:
                raise BusinessError("Нет ожидающей оплаты. Откройте раздел «Подписка».")
            await db.execute("UPDATE payments SET receipt_file_id=?,receipt_kind=?,status='pending' WHERE id=?", (file_id, kind, payment['id']))
            return await row(db, "SELECT * FROM payments WHERE id=?", (payment['id'],))

    async def get_payment(self, payment_id):
        async with connection(self.path) as db:
            return await row(db, "SELECT * FROM payments WHERE id=?", (payment_id,))

    async def decide_payment(self, payment_id, approve, reason=''):
        async with connection(self.path, write=True) as db:
            payment = await row(db, "SELECT * FROM payments WHERE id=?", (payment_id,))
            if not payment or payment['status'] != 'pending':
                return None
            user = await self._user(db, payment['user_id'])
            result = ''
            if approve and payment['kind'] in {'new_sub', 'renewal'}:
                result = await self._extend(db, user, payment['days'])
            elif approve:
                if user['is_blocked'] or self.total_slots(user) != payment['base_slots']:
                    raise BusinessError("Состояние пользователя или число слотов изменилось. Проверьте заявку вручную.")
                total = self.total_slots(user) + payment['slot_count']
                if total > self.settings.max_trackers:
                    raise BusinessError("Будет превышен лимит слотов.")
                await db.execute("UPDATE users SET extra_trackers=extra_trackers+? WHERE user_id=?", (payment['slot_count'], user['user_id']))
                result = str(total)
            elif not reason.strip():
                raise BusinessError("Укажите причину отказа.")
            await db.execute("UPDATE payments SET status=?,decided_at=?,reason=?,result=? WHERE id=?",
                ('approved' if approve else 'rejected', now(), reason[:1000], result, payment_id))
            return await row(db, "SELECT * FROM payments WHERE id=?", (payment_id,))

    async def pending_payments(self, *, unsent=False):
        async with connection(self.path) as db:
            return await rows(db, "SELECT * FROM payments WHERE status='pending'" + (" AND admin_notified=0" if unsent else "") + " ORDER BY id")

    async def pending_requests(self, *, unsent=False):
        async with connection(self.path) as db:
            return await rows(db, "SELECT * FROM tracker_requests WHERE status='pending'" + (" AND admin_notified=0" if unsent else "") + " ORDER BY id")

    async def close_request(self, request_id):
        async with connection(self.path, write=True) as db:
            await db.execute("UPDATE tracker_requests SET status='cancelled' WHERE id=? AND status='pending'", (request_id,))

    async def pending_decisions(self):
        async with connection(self.path) as db:
            return await rows(db, "SELECT * FROM payments WHERE status IN ('approved','rejected') AND user_notified=0")

    async def mark_notified(self, kind, item_id):
        sql = {
            'payment': "UPDATE payments SET admin_notified=1 WHERE id=?",
            'decision': "UPDATE payments SET user_notified=1 WHERE id=?",
            'request': "UPDATE tracker_requests SET admin_notified=1 WHERE id=?",
        }[kind]
        async with connection(self.path, write=True) as db:
            await db.execute(sql, (item_id,))

    async def notice_due(self, kind, item_id, *, force=False):
        sql = {
            'payment': "SELECT admin_notified AS sent FROM payments WHERE id=? AND status='pending'",
            'decision': "SELECT user_notified AS sent FROM payments WHERE id=? AND status IN ('approved','rejected')",
            'request': "SELECT admin_notified AS sent FROM tracker_requests WHERE id=? AND status='pending'",
        }[kind]
        async with connection(self.path) as db:
            item = await row(db, sql, (item_id,))
        return bool(item and (force or not item['sent']))

    async def reminder_sent(self, user_id, kind, key):
        async with connection(self.path) as db:
            return bool(await row(db, "SELECT 1 FROM sent_reminders WHERE user_id=? AND type=? AND date=?", (user_id, kind, key)))

    async def mark_reminder(self, user_id, kind, key):
        async with connection(self.path, write=True) as db:
            await db.execute("INSERT OR IGNORE INTO sent_reminders(user_id,type,date) VALUES(?,?,?)", (user_id, kind, key))

    async def mark_promo(self, user_id):
        async with connection(self.path, write=True) as db:
            await db.execute("UPDATE users SET last_promo_sent=? WHERE user_id=?", (self.today().isoformat(), user_id))

    async def stats(self):
        async with connection(self.path) as db:
            return await row(db,
                "SELECT (SELECT COUNT(*) FROM users) AS users, "
                "(SELECT COUNT(*) FROM users WHERE subscription_until>? AND is_blocked=0) AS subscriptions, "
                "(SELECT COUNT(*) FROM trackers WHERE is_deleted=0) AS trackers, "
                "(SELECT COUNT(*) FROM payments WHERE status='pending') AS payments",
                (self.today().isoformat(),))
