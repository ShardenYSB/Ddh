import argparse
import asyncio
import unittest
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import app


def regular_gift(hidden=False):
    gift = app.StarGift(id=123, sticker=None, stars=50, convert_stars=25)
    return app_saved_gift(gift, hidden)


def unique_gift():
    gift = app.StarGiftUnique(
        id=987654321012345678, gift_id=123, title='Test <Gift> & Co',
        slug='TestGift-42', num=42, attributes=[], availability_issued=42,
        availability_total=100,
    )
    return app_saved_gift(gift)


def app_saved_gift(gift, hidden=False):
    return SimpleNamespace(gift=gift, unsaved=hidden,
                           date=datetime(2026, 12, 1, tzinfo=timezone.utc))


def page(*gifts, next_offset=None):
    return SimpleNamespace(gifts=list(gifts), next_offset=next_offset)


class GiftTests(unittest.IsolatedAsyncioTestCase):
    async def check_account(self, *pages):
        client = AsyncMock()
        client.get_me.return_value = SimpleNamespace(
            id=1, phone=None, username=None, first_name='Test'
        )
        client.side_effect = [SimpleNamespace(authorizations=[]), *pages,
                              SimpleNamespace(config=app.JsonObject(value=[]))]
        with patch.object(app.Path, 'is_file', return_value=True), \
                patch.object(app, 'TelegramClient', return_value=client):
            result = await app.SessionCheckerEngine().check_single_session('test.session')
        return result, client

    async def test_regular_unique_hidden_and_pagination(self):
        result, client = await self.check_account(
            page(regular_gift(hidden=True), next_offset='second'),
            page(unique_gift()),
        )
        self.assertTrue(result['is_valid'])
        self.assertEqual(result['gifts_count'], 2)
        self.assertEqual(result['regular_gifts_count'], 1)
        self.assertEqual(result['nft_gifts_count'], 1)
        self.assertTrue(result['gifts'][0]['hidden'])
        self.assertEqual(result['gifts'][1]['url'], 'https://t.me/nft/TestGift-42')
        self.assertEqual(result['gifts'][1]['number'], 42)
        self.assertEqual(result['gifts'][1]['id'], '987654321012345678')
        self.assertEqual(result['gifts'][0]['date'], '2026-12-01 00:00:00 UTC')
        requests = [call.args[0] for call in client.await_args_list]
        self.assertIsInstance(requests[0], app.GetAuthorizationsRequest)
        self.assertEqual(len(requests), 4)
        self.assertIsInstance(requests[-1], app.GetAppConfigRequest)
        for request, offset in zip(requests[1:-1], ('', 'second')):
            self.assertIsInstance(request, app.GetSavedStarGiftsRequest)
            self.assertIsInstance(request.peer, app.InputPeerSelf)
            self.assertEqual(request.offset, offset)
            self.assertEqual(request.limit, 100)
            self.assertIsNone(request.exclude_saved)
            self.assertIsNone(request.exclude_unsaved)
        client.disconnect.assert_awaited_once()

    async def test_empty_collection_is_zero_not_unknown(self):
        result, _ = await self.check_account(page())
        self.assertEqual(result['gifts_count'], 0)
        self.assertEqual(result['regular_gifts_count'], 0)
        self.assertEqual(result['nft_gifts_count'], 0)
        self.assertEqual(result['gifts'], [])
        self.assertIsNone(result['gifts_error'])

    async def test_failures_do_not_invalidate_account_or_claim_zero_gifts(self):
        for error in (asyncio.TimeoutError(), app.FloodWaitError(request=None, capture=17),
                      RuntimeError('RPC <error>')):
            with self.subTest(error=error):
                result, client = await self.check_account(error)
                self.assertTrue(result['is_valid'])
                self.assertEqual(result['status'], 'Active / Valid')
                self.assertIsNone(result['gifts_count'])
                self.assertIsNone(result['regular_gifts_count'])
                self.assertIsNone(result['nft_gifts_count'])
                self.assertTrue(result['gifts_error'])
                self.assertIn('не проверены', app.format_gift_summary(result))
                client.disconnect.assert_awaited_once()

    async def test_failure_after_first_page_discards_partial_list(self):
        result, _ = await self.check_account(
            page(unique_gift(), next_offset='next'), RuntimeError('unavailable')
        )
        self.assertEqual(result['gifts'], [])
        self.assertIsNone(result['gifts_count'])
        self.assertIn('unavailable', result['gifts_error'])

    async def test_repeated_offset_is_an_error_not_an_infinite_loop(self):
        result, client = await self.check_account(
            page(regular_gift(), next_offset='same'),
            page(unique_gift(), next_offset='same'),
        )
        self.assertIsNone(result['gifts_count'])
        self.assertIn('повторил', result['gifts_error'])
        self.assertEqual(client.await_count, 4)

    async def test_unknown_gift_type_is_not_reported_as_regular(self):
        result, _ = await self.check_account(page(app_saved_gift(object())))
        self.assertIsNone(result['gifts_count'])
        self.assertIn('неизвестный тип', result['gifts_error'])

    async def test_total_timeout_cancels_gift_scan_and_disconnects(self):
        async def stalled_scan(client):
            await asyncio.Event().wait()

        with patch.object(app.SessionCheckerEngine, 'get_gifts', side_effect=stalled_scan), \
                patch.object(app, 'GIFTS_TIMEOUT_SECONDS', 0.01):
            result, client = await self.check_account()
        self.assertTrue(result['is_valid'])
        self.assertIsNone(result['gifts_count'])
        self.assertIn('вовремя', result['gifts_error'])
        client.disconnect.assert_awaited_once()

    async def test_unauthorized_account_does_not_read_gifts(self):
        client = AsyncMock()
        client.is_user_authorized.return_value = False
        with patch.object(app.Path, 'is_file', return_value=True), \
                patch.object(app, 'TelegramClient', return_value=client):
            result = await app.SessionCheckerEngine().check_single_session('test.session')
        client.assert_not_awaited()
        self.assertFalse(result['is_valid'])
        self.assertIsNone(result['gifts_count'])

    async def test_single_report_escapes_gift_names_and_errors(self):
        result, _ = await self.check_account(page(unique_gift()))
        text = app.format_single_result_text(result)
        self.assertIn('Test &lt;Gift&gt; &amp; Co #42', text)
        self.assertIn('https://t.me/nft/TestGift-42', text)
        self.assertIn('коллекционных NFT: 1', text)
        failed, _ = await self.check_account(RuntimeError('RPC <error>'))
        text = app.format_single_result_text(failed)
        self.assertIn('не проверены', text)
        self.assertIn('RPC &lt;error&gt;', text)
        self.assertNotIn('RPC <error>', text)

    async def test_excel_contains_gift_counts_and_detailed_sheet(self):
        result, _ = await self.check_account(page(regular_gift(hidden=True), unique_gift()))
        failed, _ = await self.check_account(RuntimeError('unavailable'))
        sheets = {}

        def dataframe(rows, columns=None):
            frame = MagicMock()
            frame.empty = not rows
            frame.to_excel.side_effect = lambda writer, sheet_name, index: sheets.update({sheet_name: rows})
            return frame

        pandas = SimpleNamespace(DataFrame=dataframe, ExcelWriter=MagicMock())
        with patch.object(app, 'pd', pandas):
            app.generate_excel_report([result, failed], 'report.xlsx')
        accounts = sheets['Аккаунты']
        self.assertEqual(accounts[0]['Обычных подарков'], 1)
        self.assertEqual(accounts[0]['Коллекционных NFT-подарков'], 1)
        self.assertEqual(accounts[1]['Подарки проверены'], 'Нет')
        self.assertIsNone(accounts[1]['Всего подарков'])
        self.assertIn('unavailable', accounts[1]['Ошибка проверки подарков'])
        gifts = sheets['Подарки']
        self.assertEqual(len(gifts), 2)
        self.assertEqual(gifts[0]['Скрыт из профиля'], 'Да')
        self.assertEqual(gifts[1]['Ссылка'], 'https://t.me/nft/TestGift-42')
        self.assertEqual(gifts[1]['ID подарка'], '987654321012345678')

    async def test_cli_prints_gifts(self):
        result, _ = await self.check_account(page(unique_gift()))
        args = argparse.Namespace(threads=1, zip=None, folder=None,
                                  file='test.session', output=None)
        with patch.object(app.Path, 'is_file', return_value=True), \
                patch.object(app.SessionCheckerEngine, 'check_multiple_sessions', return_value=[result]), \
                patch('builtins.print') as output:
            await app._run_cli(args, Path('.'))
        text = '\n'.join(str(call.args[0]) for call in output.call_args_list if call.args)
        self.assertIn('коллекционных NFT: 1', text)
        self.assertIn('Test <Gift> & Co #42', text)
        self.assertIn('https://t.me/nft/TestGift-42', text)

    async def test_batch_summary_distinguishes_failed_checks_from_zero(self):
        checked, _ = await self.check_account(page(unique_gift()))
        failed, _ = await self.check_account(RuntimeError('unavailable'))
        bot = AsyncMock()

        async def download(document, destination, timeout):
            with zipfile.ZipFile(destination, 'w') as archive:
                archive.writestr('one.session', b'test')
                archive.writestr('two.session', b'test')

        bot.download.side_effect = download
        engine = MagicMock()
        engine.check_multiple_sessions = AsyncMock(return_value=[checked, failed])
        with patch.object(app, 'BOT_TOKEN', '123456:test'), \
                patch.object(app, 'Bot', return_value=bot), \
                patch.object(app, 'SessionCheckerEngine', return_value=engine):
            _, dispatcher = app.create_bot_app()
        message = AsyncMock()
        message.document = SimpleNamespace(file_name='sessions.zip', file_size=100)
        with patch.object(app, 'pd', None):
            await dispatcher.message.handlers[1].callback(message)
        summary = message.reply.return_value.edit_text.await_args.args[0]
        self.assertIn('Живых / Валидных: <b>2</b>', summary)
        self.assertIn('Коллекционных NFT-подарков: <b>1</b>', summary)
        self.assertIn('<b>1/2</b>', summary)
