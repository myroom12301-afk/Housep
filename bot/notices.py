import logging

from aiogram.exceptions import TelegramAPIError
from . import keyboards as kb, messages as msg

logger = logging.getLogger(__name__)


async def _deliver(repo, kind, item_id, send, *, force=False):
    # The update handler and maintenance task can see the same pending item.
    # Recheck under a shared lock before sending; failed sends stay retryable.
    async with repo.notification_lock:
        if not await repo.notice_due(kind, item_id, force=force):
            return True
        try:
            await send()
            await repo.mark_notified(kind, item_id)
            return True
        except TelegramAPIError:
            logger.warning("Уведомление %s #%s не доставлено; повтор будет позже", kind, item_id)
            return False


async def payment_to_admin(bot, repo, settings, payment, *, force=False):
    async def send():
        kwargs = dict(caption=msg.admin_payment(payment), reply_markup=kb.admin_confirm_sub(payment['id']), parse_mode='HTML')
        if payment['receipt_kind'] == 'photo':
            await bot.send_photo(settings.admin_id, payment['receipt_file_id'], **kwargs)
        else:
            await bot.send_document(settings.admin_id, payment['receipt_file_id'], **kwargs)
    return await _deliver(repo, 'payment', payment['id'], send, force=force)


async def request_to_admin(bot, repo, settings, request, *, force=False):
    async def send():
        await bot.send_message(settings.admin_id, msg.admin_request(request), parse_mode='HTML')
    return await _deliver(repo, 'request', request['id'], send, force=force)


async def decision_to_user(bot, repo, payment):
    async def send():
        markup = kb.go_to_trackers() if payment['status'] == 'approved' else kb.retry_sub()
        await bot.send_message(payment['user_id'], msg.payment_result(payment), reply_markup=markup, parse_mode='HTML')
    return await _deliver(repo, 'decision', payment['id'], send)
