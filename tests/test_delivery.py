import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import SendMessage, SendPhoto
from bs4 import BeautifulSoup

from housekg.models import Listing
from housekg.telegram import DeliveryState, notification_text, telegram_notifier
from housekg.telegram_check import plain_text


def item(**kwargs):
    return Listing(id='test-1', url='https://www.house.kg/details/test-1', title='Flat', **kwargs)


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    def test_unicode_smoke_comparison_preserves_blank_lines_and_html_entities(self):
        self.assertEqual(plain_text('<b>Квартира 🏠</b>\n\n<b>Бишкек &amp; дом</b>'),
                         'Квартира 🏠\n\nБишкек & дом')

    async def test_unavailable_photo_falls_back_to_text(self):
        bot = SimpleNamespace(send_photo=AsyncMock(side_effect=TelegramBadRequest(
            method=SendPhoto(chat_id=1, photo='bad'), message='invalid image')),
            send_message=AsyncMock())
        with patch('housekg.telegram.asyncio.sleep', new=AsyncMock()):
            self.assertTrue(await telegram_notifier(bot, 1, 'Search')(item(image_url='bad')))
        bot.send_photo.assert_awaited_once()
        bot.send_message.assert_awaited_once()

    async def test_retry_after_shared_across_trackers_then_recovers(self):
        bot = SimpleNamespace(send_message=AsyncMock(side_effect=TelegramRetryAfter(
            method=SendMessage(chat_id=1, text='x'), message='Too many requests', retry_after=30)))
        state = DeliveryState()
        first = telegram_notifier(bot, 1, 'First', state=state)
        second = telegram_notifier(bot, 2, 'Second', state=state)
        with patch('housekg.telegram.time.monotonic', return_value=100):
            self.assertFalse(await first(item()))
            self.assertFalse(await second(item()))
        bot.send_message.assert_awaited_once()
        bot.send_message.side_effect = None
        with patch('housekg.telegram.time.monotonic', return_value=131), \
             patch('housekg.telegram.asyncio.sleep', new=AsyncMock()):
            self.assertTrue(await second(item()))
        self.assertEqual(bot.send_message.await_count, 2)

    async def test_forbidden_recipient_does_not_block_others(self):
        bot = SimpleNamespace(send_message=AsyncMock(side_effect=TelegramForbiddenError(
            method=SendMessage(chat_id=1, text='x'), message='blocked')))
        state = DeliveryState()
        first = telegram_notifier(bot, 1, 'First', state=state)
        with patch('housekg.telegram.asyncio.sleep', new=AsyncMock()):
            self.assertFalse(await first(item()))
            self.assertFalse(await first(item()))
            bot.send_message.assert_awaited_once()
            bot.send_message.side_effect = None
            self.assertTrue(await telegram_notifier(bot, 2, 'Second', state=state)(item()))

    def test_long_external_fields_fit_telegram_and_escape_html(self):
        ad = item(address='<b>&😀' * 3000, price_text='😀' * 3000)
        ad.title = '<script>😀' * 3000
        text = notification_text(ad, '<b>' * 3000)
        soup = BeautifulSoup(text, 'html.parser')
        visible = soup.get_text()
        self.assertLess(len(visible.encode('utf-16-le')) // 2, 4096)
        self.assertIsNone(soup.find('script'))
        self.assertEqual(soup.find('a')['href'], ad.url)

    def test_publication_date_is_not_displayed_in_notification(self):
        ad = item(published_text='Добавлено 1 час назад',
                  published_earliest=1_800_000_000, published_latest=1_800_003_600)
        text = notification_text(ad, 'Search')
        self.assertNotIn('1 час назад', text)
        self.assertNotIn('Добавлено', text)
        self.assertNotIn('Бишкек, оценка', text)
