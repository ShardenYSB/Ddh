import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telethon.tl.types import JsonNumber, JsonObjectValue

import app


NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


def authorization(days=0, current=False, missing=False):
    return SimpleNamespace(current=current, date_created=NOW,
                           date_active=None if missing else NOW - timedelta(days=days))


class SortingTests(unittest.IsolatedAsyncioTestCase):
    async def check_account(self, auths, config=None, gifts_error=None):
        client = AsyncMock()
        client.get_me.return_value = SimpleNamespace(
            id=1, phone=None, username=None, first_name='Test')
        client.side_effect = [
            SimpleNamespace(authorizations=auths),
            gifts_error or SimpleNamespace(gifts=[], next_offset=None),
            config if config is not None else SimpleNamespace(config=app.JsonObject(value=[])),
        ]
        with patch.object(app.Path, 'is_file', return_value=True), \
                patch.object(app, 'TelegramClient', return_value=client), \
                patch.object(app, 'datetime') as clock:
            clock.now.return_value = NOW
            result = await app.SessionCheckerEngine().check_single_session('test.session')
        client.disconnect.assert_awaited_once()
        return result

    async def test_latest_other_device_and_strict_seven_day_boundary(self):
        for days, expected in [(8, True), (7, False), (1, False)]:
            with self.subTest(days=days):
                result = await self.check_account([
                    authorization(current=True), authorization(30), authorization(days)])
                self.assertIs(result['inactive_7_days'], expected)
                self.assertFalse(result['is_frozen'])
                self.assertEqual(app.session_category(result),
                                 'inactive_7_days' if expected else 'multi_sessions')

    async def test_missing_other_devices_or_dates_are_unknown(self):
        for auths in [[authorization(current=True)], [],
                      [authorization(current=True), authorization(missing=True)],
                      [authorization(9), authorization(missing=True)]]:
            result = await self.check_account(auths)
            self.assertIsNone(result['inactive_7_days'])
            self.assertIsNone(result['last_other_activity'])

    async def test_naive_dates_are_treated_as_utc(self):
        auth = authorization(8)
        auth.date_active = auth.date_active.replace(tzinfo=None)
        result = await self.check_account([authorization(current=True), auth])
        self.assertTrue(result['inactive_7_days'])

    async def test_frozen_config_takes_priority_over_inactivity(self):
        for key in ('freeze_since_date', 'freeze_until_date'):
            response = SimpleNamespace(config=app.JsonObject(value=[
                JsonObjectValue(key=key, value=JsonNumber(value=123))]))
            result = await self.check_account([authorization(8)], config=response)
            self.assertTrue(result['is_valid'])
            self.assertTrue(result['is_frozen'])
            self.assertEqual(result['status'], 'Frozen')
            self.assertEqual(app.session_category(result), 'frozen_sessions')

    async def test_freeze_check_failure_is_not_reported_as_unfrozen(self):
        result = await self.check_account([], config=TimeoutError())
        self.assertTrue(result['is_valid'])
        self.assertIsNone(result['is_frozen'])
        self.assertIn('TimeoutError', result['freeze_error'])
        self.assertEqual(result['gifts_count'], 0)

    async def test_frozen_rpc_from_gifts_is_preserved(self):
        result = await self.check_account(
            [], gifts_error=app.FrozenMethodInvalidError(request=None))
        self.assertTrue(result['is_frozen'])
        self.assertIsNone(result['gifts_count'])
        self.assertEqual(app.session_category(result), 'frozen_sessions')

    async def test_frozen_rpc_during_authorizations(self):
        client = AsyncMock()
        client.get_me.return_value = SimpleNamespace(
            id=1, phone=None, username=None, first_name='Test')
        client.side_effect = app.FrozenMethodInvalidError(request=None)
        with patch.object(app.Path, 'is_file', return_value=True), \
                patch.object(app, 'TelegramClient', return_value=client):
            result = await app.SessionCheckerEngine().check_single_session('test.session')
        self.assertEqual(app.session_category(result), 'frozen_sessions')
        client.disconnect.assert_awaited_once()

    async def test_bot_sends_inactive_and_frozen_archives(self):
        inactive = await self.check_account([authorization(current=True), authorization(8)])
        frozen = dict(inactive, is_frozen=True, status='Frozen',
                      gifts_count=1, regular_gifts_count=0, nft_gifts_count=1)
        bot = AsyncMock()

        async def download(document, destination, timeout):
            with zipfile.ZipFile(destination, 'w') as archive:
                archive.writestr('one.session', b'one')
                archive.writestr('two.session', b'two')

        bot.download.side_effect = download
        engine = SimpleNamespace(check_multiple_sessions=AsyncMock(return_value=[inactive, frozen]))
        with patch.object(app, 'BOT_TOKEN', '123456:test'), \
                patch.object(app, 'Bot', return_value=bot), \
                patch.object(app, 'SessionCheckerEngine', return_value=engine):
            _, dispatcher = app.create_bot_app()
        message = AsyncMock()
        message.document = SimpleNamespace(file_name='sessions.zip', file_size=100)
        sent = {}

        async def receive(document, **kwargs):
            with zipfile.ZipFile(document.path) as archive:
                sent[document.filename] = [archive.read(name) for name in archive.namelist()]

        message.reply_document.side_effect = receive
        with patch.object(app, 'pd', None):
            await dispatcher.message.handlers[1].callback(message)
        self.assertEqual(sent, {'inactive_7_days.zip': [b'one'],
                                'frozen_sessions.zip': [b'two'], 'nft_sessions.zip': [b'two']})
        summary = message.reply.return_value.edit_text.await_args.args[0]
        self.assertIn('Замороженных: <b>1</b>', summary)
        self.assertIn('неактивны >7 дней: <b>1</b>', summary)
        self.assertIn('Сессий в дополнительном NFT-архиве: <b>1</b>', summary)

    def test_nft_archive_includes_only_confirmed_nfts_and_keeps_main_categories(self):
        results = [
            dict(is_valid=True, total_sessions_count=1, nft_gifts_count=1),
            dict(is_valid=True, total_sessions_count=2, nft_gifts_count=2, inactive_7_days=True),
            dict(is_valid=True, is_frozen=True, nft_gifts_count=1),
            dict(is_valid=True, total_sessions_count=1, nft_gifts_count=0, regular_gifts_count=3),
            dict(is_valid=True, total_sessions_count=1, nft_gifts_count=None, gifts_error='timeout'),
            dict(is_valid=False, nft_gifts_count=1),
            dict(is_valid=True, total_sessions_count=1),
        ]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            files = []
            for index in range(len(results)):
                path = root / f'{index}.session'
                path.write_bytes(str(index).encode())
                files.append(str(path))
            archives = app.create_session_archives(results, files, root)
            contents = {}
            for category, path, count in archives:
                with zipfile.ZipFile(path) as archive:
                    contents[category] = [archive.read(name) for name in archive.namelist()]
            self.assertEqual(contents['nft_sessions'], [b'0', b'1', b'2'])
            self.assertEqual(contents['single_sessions'], [b'0', b'3', b'4', b'6'])
            self.assertEqual(contents['inactive_7_days'], [b'1'])
            self.assertEqual(contents['frozen_sessions'], [b'2'])

    def test_archives_are_disjoint_and_preserve_duplicate_filenames(self):
        results = [
            dict(is_valid=True, total_sessions_count=1),
            dict(is_valid=True, total_sessions_count=2),
            dict(is_valid=True, total_sessions_count=2, inactive_7_days=True),
            dict(is_valid=False, is_frozen=True, inactive_7_days=True),
            dict(is_valid=False),
            dict(is_valid=True, total_sessions_count=1),
        ]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            files = []
            for index in range(len(results)):
                folder = root / str(index)
                folder.mkdir()
                path = folder / 'same.session'
                path.write_bytes(str(index).encode())
                files.append(str(path))
            archives = app.create_session_archives(results, files, root)
            self.assertEqual(len(archives), 4)
            contents = {}
            for category, path, count in archives:
                with zipfile.ZipFile(path) as archive:
                    self.assertEqual(len(archive.namelist()), count)
                    contents[category] = [archive.read(name) for name in archive.namelist()]
            self.assertEqual(contents, {
                'single_sessions': [b'0', b'5'], 'multi_sessions': [b'1'],
                'inactive_7_days': [b'2'], 'frozen_sessions': [b'3'],
            })
            self.assertTrue(all(Path(path).exists() for path in files))
