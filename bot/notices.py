import logging

from aiogram.exceptions import TelegramAPIError
from . import keyboards as kb, messages as msg

logger = logging.getLogger(__name__)


async def payment_to_admin(bot, repo, settings, payment):
    try:
        kwargs = dict(caption=msg.admin_payment(payment), reply_markup=kb.admin_confirm_sub(payment['id']), parse_mode='HTML')
        if payment['receipt_kind'] == 'photo':
            await bot.send_photo(settings.admin_id, payment['receipt_file_id'], **kwargs)
        else:
            await bot.send_document(settings.admin_id, payment['receipt_file_id'], **kwargs)
        await repo.mark_notified('payment', payment['id'])
        return True
    except TelegramAPIError:
        logger.warning("Чек %s сохранён, доставка администратору будет повторена", payment['id'])
        return False


async def request_to_admin(bot, repo, settings, request):
    try:
        await bot.send_message(settings.admin_id, msg.admin_request(request), parse_mode='HTML')
        await repo.mark_notified('request', request['id'])
        return True
    except TelegramAPIError:
        logger.warning("Заявка %s сохранена, доставка администратору будет повторена", request['id'])
        return False


async def decision_to_user(bot, repo, payment):
    try:
        markup = kb.go_to_trackers() if payment['status'] == 'approved' else kb.retry_sub()
        await bot.send_message(payment['user_id'], msg.payment_result(payment), reply_markup=markup, parse_mode='HTML')
        await repo.mark_notified('decision', payment['id'])
        return True
    except TelegramAPIError:
        logger.warning("Решение по оплате %s сохранено, уведомление будет повторено", payment['id'])
        return False
