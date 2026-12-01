import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import app


class LargeFileTests(unittest.IsolatedAsyncioTestCase):
    def make_app(self, url):
        bot = AsyncMock()
        with patch.object(app, 'BOT_TOKEN', '123456:test'), \
                patch.object(app, 'BOT_API_URL', url), \
                patch.object(app, 'Bot', return_value=bot), \
                patch.object(app, 'SessionCheckerEngine'):
            _, dispatcher = app.create_bot_app()
        return bot, dispatcher.message.handlers[1].callback

    def message(self, size):
        message = AsyncMock()
        message.document = SimpleNamespace(file_name='sessions.zip', file_size=size)
        return message

    async def test_local_server_configuration(self):
        with patch.object(app, 'BOT_API_URL', 'http://127.0.0.1:8081'), \
                patch.object(app, 'BOT_TOKEN', '123456:test'):
            bot, _ = app.create_bot_app()
        self.assertTrue(bot.session.api.is_local)
        self.assertEqual(bot.session.timeout, 1800)
        self.assertTrue(bot.session.api.base.startswith('http://127.0.0.1:8081/'))
        await bot.session.close()

    async def test_rejects_files_over_300_mb_before_download(self):
        bot, handler = self.make_app('http://127.0.0.1:8081')
        message = self.message(app.MAX_FILE_SIZE + 1)
        with patch.object(app, 'BOT_API_URL', 'http://127.0.0.1:8081'):
            await handler(message)
        bot.download.assert_not_awaited()
        self.assertIn('300 МБ', message.reply.await_args.args[0])

    async def test_cloud_limit_has_actionable_error(self):
        bot, handler = self.make_app('')
        message = self.message(app.CLOUD_MAX_FILE_SIZE + 1)
        with patch.object(app, 'BOT_API_URL', ''):
            await handler(message)
        bot.download.assert_not_awaited()
        self.assertIn('BOT_API_URL', message.reply.await_args.args[0])

    async def test_unknown_size_is_rejected(self):
        bot, handler = self.make_app('http://127.0.0.1:8081')
        await handler(self.message(None))
        bot.download.assert_not_awaited()

    async def test_exact_limit_is_accepted_and_download_is_cleaned(self):
        for url, size in [('', app.CLOUD_MAX_FILE_SIZE),
                          ('http://127.0.0.1:8081', app.MAX_FILE_SIZE)]:
            with self.subTest(url=url):
                bot, handler = self.make_app(url)
                paths = []

                async def download(doc, destination, timeout):
                    paths.append(destination)
                    self.assertEqual(timeout, 1800)
                    with zipfile.ZipFile(destination, 'w'):
                        pass

                bot.download.side_effect = download
                message = self.message(size)
                with patch.object(app, 'BOT_API_URL', url):
                    await handler(message)
                bot.download.assert_awaited_once()
                self.assertIn('не найдено', message.reply.return_value.edit_text.await_args.args[0])
                self.assertFalse(paths[0].parent.exists())

    async def test_actual_download_size_is_checked(self):
        bot, handler = self.make_app('http://127.0.0.1:8081')

        async def download(doc, destination, timeout):
            Path(destination).write_bytes(b'oversized')

        bot.download.side_effect = download
        message = self.message(1)
        with patch.object(app, 'MAX_FILE_SIZE', 2):
            await handler(message)
        self.assertIn('слишком большой', message.reply.return_value.edit_text.await_args.args[0])
