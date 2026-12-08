"""Technical error rendering, privacy and metadata transport regressions."""
import asyncio
import html
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from media_bot.ops.user_errors import error_html, safe_error_detail
from media_bot.media.downloader import MediaError
from media_bot.workers.metadata import _diagnostic
from media_bot import app
from media_bot.data.storage import Storage


class UserErrorTests(unittest.TestCase):
    def test_source_reason_survives_cause_and_html_is_escaped(self):
        cause = RuntimeError('HTTP 403: <Forbidden> & sign in')
        error = MediaError('Источник не отдал данные.')
        error.__cause__ = cause
        diagnostic = _diagnostic(error)
        rendered = error_html(MediaError(str(error), diagnostic=diagnostic))
        self.assertIn('<blockquote expandable>', rendered)
        self.assertIn('HTTP 403: &lt;Forbidden&gt; &amp; sign in', rendered)
        self.assertNotIn('<Forbidden>', rendered)

    def test_credentials_cookies_urls_and_private_paths_are_removed(self):
        raw = ('token=secret-value https://cdn.invalid/file?signature=hidden '
               '/home/owner/secrets.env C:\\Users\\owner\\key.pem\n'
               'Authorization: Bearer another-secret\nCookie: session=private\nHTTP 429')
        with patch.dict('os.environ', {'API_TOKEN':'secret-value'}):
            value = safe_error_detail(raw)
        for private in ['secret-value','cdn.invalid','signature=hidden','/home/owner',
                        'C:\\Users','another-secret','session=private']:
            self.assertNotIn(private, value)
        self.assertIn('HTTP 429', value)
        self.assertLessEqual(len(safe_error_detail('x'*2000)),1200)

    def test_metadata_diagnostic_reaches_response(self):
        error = MediaError('Источник не отдал данные.', diagnostic='HTTP 403 Forbidden')
        self.assertIn('HTTP 403', error_html(error))
        self.assertNotIn('blockquote', error_html(MediaError('Неверная ссылка.')))

    def test_photo_status_keeps_expandable_utf16_entity(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Storage(Path(directory)/'jobs.sqlite3')
            key = db.add_card(1,'https://youtube.com/watch?v=fixture','Тест 🎵',{'title':'Тест 🎵'})
            db.update(key,status='failed',status_message_id=2,status_is_photo=1)
            bot = SimpleNamespace(edit_message_caption=AsyncMock(),send_message=AsyncMock())
            with patch.object(app,'storage',db,create=True),patch.object(app,'bot',bot,create=True):
                asyncio.run(app.change_status(key,'Ошибка',force=True,diagnostic='HTTP 403 Forbidden'))
            arguments = bot.edit_message_caption.await_args.kwargs
            entities = arguments['caption_entities']
            entity = next(item for item in entities if item.type=='expandable_blockquote')
            raw = arguments['caption'].encode('utf-16-le')
            block = raw[entity.offset*2:(entity.offset+entity.length)*2].decode('utf-16-le')
            self.assertEqual(block,'Подробности ошибки\n\nHTTP 403 Forbidden')

if __name__ == '__main__':unittest.main()
