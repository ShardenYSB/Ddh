import asyncio
import io
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import app


class Response:
    def __init__(self, chunks=(), filename='sessions.zip', length=None,
                 content_type='application/zip', status=200, headers=None):
        self.chunks = chunks
        self.content_disposition = SimpleNamespace(filename=filename)
        self.content_length = length
        self.content_type = content_type
        self.status = status
        self.headers = headers or {}
        self.content = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def iter_chunked(self, size):
        for chunk in self.chunks:
            if isinstance(chunk, BaseException):
                raise chunk
            yield chunk


class Session:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.urls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    def get(self, url, allow_redirects):
        assert allow_redirects is False
        self.urls.append(url)
        return next(self.responses)


class DriveTests(unittest.IsolatedAsyncioTestCase):
    link = 'https://drive.google.com/file/d/test_ID-123/view?usp=sharing'

    def test_share_links_and_resource_key(self):
        for link in (self.link, 'https://drive.google.com/open?id=test_ID-123',
                     'https://drive.google.com/uc?id=test_ID-123'):
            self.assertIn('id=test_ID-123', app.google_drive_download_url(link))
        self.assertIn('resourcekey=secret', app.google_drive_download_url(self.link + '&resourcekey=secret'))

    def test_non_drive_and_folder_links_are_rejected(self):
        for link in ('http://drive.google.com/open?id=test',
                     'https://drive.google.com.evil.example/open?id=test',
                     'https://drive.google.com@127.0.0.1/open?id=test',
                     'https://drive.google.com:8080/open?id=test',
                     'https://drive.google.com/drive/folders/test',
                     'https://drive.google.com/open?id=../test',
                     'https://docs.google.com/document/d/test/edit'):
            with self.subTest(link=link), self.assertRaises(ValueError):
                app.google_drive_download_url(link)

    async def test_confirmation_then_streamed_download(self):
        html = (b'<form action="https://drive.usercontent.google.com/download">'
                b'<input type="hidden" name="id" value="test_ID-123">'
                b'<input type="hidden" name="confirm" value="t">'
                b'<input type="hidden" name="uuid" value="some-uuid"></form>')
        session = Session([Response([html[:80], html[80:]], content_type='text/html'),
                           Response([b'abc', b'def'], filename='../../sessions.zip')])
        with tempfile.TemporaryDirectory() as folder, \
                patch('aiohttp.ClientSession', return_value=session):
            path = await app.download_google_drive(self.link, Path(folder))
            self.assertEqual(path, Path(folder) / 'sessions.zip')
            self.assertEqual(path.read_bytes(), b'abcdef')
        self.assertIn('confirm=t', session.urls[1])
        self.assertIn('uuid=some-uuid', session.urls[1])

    async def test_size_checks_and_partial_file_cleanup(self):
        for response in (Response(length=7), Response([b'abc', b'defg']),
                         Response([b'abc', asyncio.TimeoutError()]),
                         Response([b'abc', asyncio.CancelledError()])):
            with self.subTest(response=response), tempfile.TemporaryDirectory() as folder, \
                    patch('aiohttp.ClientSession', return_value=Session([response])), \
                    patch.object(app, 'MAX_FILE_SIZE', 6):
                with self.assertRaises((ValueError, asyncio.TimeoutError, asyncio.CancelledError)):
                    await app.download_google_drive(self.link, Path(folder))
                self.assertEqual(list(Path(folder).iterdir()), [])

    async def test_exact_limit_is_allowed(self):
        with tempfile.TemporaryDirectory() as folder, \
                patch('aiohttp.ClientSession', return_value=Session([Response([b'abcdef'], length=6)])), \
                patch.object(app, 'MAX_FILE_SIZE', 6):
            path = await app.download_google_drive(self.link, Path(folder))
            self.assertEqual(path.stat().st_size, 6)

    async def test_private_files_bad_types_and_oversized_html(self):
        for response in (Response(status=403), Response([b'Login'], content_type='text/html'),
                         Response(filename='malware.exe'), Response(filename=None),
                         Response([b'x' * (256 * 1024 + 1)], content_type='text/html')):
            with self.subTest(response=response), tempfile.TemporaryDirectory() as folder, \
                    patch('aiohttp.ClientSession', return_value=Session([response])):
                with self.assertRaises(ValueError):
                    await app.download_google_drive(self.link, Path(folder))
                self.assertEqual(list(Path(folder).iterdir()), [])

    async def test_redirect_cannot_reach_arbitrary_hosts(self):
        for url in ('http://127.0.0.1/internal', 'https://evil.example/file',
                    'https://accounts.google.com/login'):
            session = Session([Response(status=302, headers={'Location': url})])
            with self.subTest(url=url), tempfile.TemporaryDirectory() as folder, \
                    patch('aiohttp.ClientSession', return_value=session):
                with self.assertRaises(ValueError):
                    await app.download_google_drive(self.link, Path(folder))
                self.assertEqual(len(session.urls), 1)

    async def test_redirect_loop_is_bounded(self):
        session = Session([Response(status=302, headers={
            'Location': 'https://drive.usercontent.google.com/download?id=test'
        }) for _ in range(6)])
        with tempfile.TemporaryDirectory() as folder, \
                patch('aiohttp.ClientSession', return_value=session):
            with self.assertRaises(ValueError):
                await app.download_google_drive(self.link, Path(folder))
        self.assertEqual(len(session.urls), 6)

    async def test_link_handler_uses_shared_processing_and_cleans_files(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w'):
            pass
        session = Session([Response([buffer.getvalue()])])
        with patch.object(app, 'BOT_TOKEN', '123456:test'), \
                patch.object(app, 'Bot', return_value=AsyncMock()), \
                patch.object(app, 'SessionCheckerEngine'), \
                patch.object(app, 'BOT_API_URL', ''):
            _, dispatcher = app.create_bot_app()
        message = AsyncMock()
        message.text = self.link
        paths = []
        original_download = app.download_google_drive

        async def download(link, folder):
            paths.append(folder)
            return await original_download(link, folder)

        with patch('aiohttp.ClientSession', return_value=session), \
                patch.object(app, 'download_google_drive', side_effect=download):
            await dispatcher.message.handlers[2].callback(message)
        self.assertIn('не найдено', message.reply.return_value.edit_text.await_args.args[0])
        self.assertFalse(paths[0].exists())
