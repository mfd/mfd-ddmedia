"""Consent, language selection, duplicate submission and Modal redirect regression tests."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from media_bot.integrations import modal_http, modal_transcription as module
from media_bot.integrations.modal_billing import format_summary


class Response:
    def __init__(self, status, data=b'zip', location=''):
        self.status = status
        self.headers = {'Location': location}
        self.data = data
        self.release = Mock()
        self.content = self

    async def iter_chunked(self, size):
        yield self.data


class RedirectTests(unittest.IsolatedAsyncioTestCase):
    async def request(self, responses, max_bytes=1024):
        session = SimpleNamespace(post=AsyncMock(return_value=responses[0]),
                                  get=AsyncMock(side_effect=responses[1:]))
        manager = AsyncMock()
        manager.__aenter__.return_value = session
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'sample.mp3'; path.write_bytes(b'audio')
            with patch.object(modal_http.aiohttp, 'ClientSession', return_value=manager):
                result = await modal_http.upload_audio(path, 'https://test.modal.run/', 'fixture', max_bytes=max_bytes)
        return result, session

    async def test_303_gets_result_without_second_post(self):
        redirects = [Response(303, location='/?result=1'), Response(303, location='/?result=2'), Response(200)]
        payload, session = await self.request(redirects)
        self.assertEqual(payload, b'zip')
        self.assertEqual(session.post.await_count, 1)
        self.assertEqual(session.get.await_count, 2)
        self.assertEqual(session.get.await_args.args[0], 'https://test.modal.run/?result=2')
        for response in redirects:
            response.release.assert_called()

    async def test_redirect_cannot_leak_token_to_other_origin(self):
        with self.assertRaises(modal_http.ModalRequestError):
            await self.request([Response(303, location='https://other.invalid/?result=1')])

    async def test_oversized_result_rejected(self):
        with self.assertRaises(modal_http.ModalRequestError):
            await self.request([Response(200, data=b'1234')], max_bytes=3)

    async def test_errors_are_not_retried(self):
        with self.assertRaisesRegex(modal_http.ModalRequestError, 'HTTP 401'):
            await self.request([Response(401)])

    async def test_real_progress_events_and_result_survive_split_chunks(self):
        chunks = [b'{"type":"pro', b'gress","percent":25,"remaining_seconds":12}\n',
                  b'{"type":"result","data":{"text":"ready"}}\n']
        class Content:
            async def iter_chunked(self, size):
                for chunk in chunks:
                    yield chunk
        progress = AsyncMock()
        payload = await modal_http.read_progress_stream(Content(), progress, 1024)
        self.assertEqual(json.loads(payload)['text'], 'ready')
        self.assertEqual(progress.await_args.args[0]['percent'], 25)
        self.assertEqual(progress.await_args.args[0]['remaining_seconds'], 12)

    async def test_progress_disconnect_does_not_become_empty_success(self):
        class Content:
            async def iter_chunked(self, size):
                yield b'{"type":"progress","percent":25}\n'
        with self.assertRaisesRegex(modal_http.ModalRequestError,'прервалось'):
            await modal_http.read_progress_stream(Content(), AsyncMock(), 1024)


class TranscriptionTests(unittest.IsolatedAsyncioTestCase):
    def message(self, user=1, **kwargs):
        return SimpleNamespace(message_id=201, from_user=SimpleNamespace(id=user),
            chat=SimpleNamespace(id=user, type='private'), audio=None, voice=None, document=None,
            video=None, video_note=None, reply_to_message=None, answer=AsyncMock(), **kwargs)

    async def test_card_defaults_to_russian_and_does_not_submit(self):
        with tempfile.TemporaryDirectory() as directory:
            router = module.create_router(1, Path(directory))
            message = self.message()
            message.audio = SimpleNamespace(file_id='fixture', file_size=20, file_name='recording.m4a')
            await router.message.handlers[0].callback(message)
            markup = message.answer.await_args.kwargs['reply_markup']
            self.assertEqual(markup.inline_keyboard[0][0].text, 'Транскрибировать')
            self.assertEqual(markup.inline_keyboard[1][0].text, 'Язык: Русский')
            cards = list((Path(directory) / 'transcription').glob('*.json'))
            self.assertEqual(json.loads(cards[0].read_text())['language'], 'ru')

    async def test_non_owner_and_video_cannot_create_task(self):
        with tempfile.TemporaryDirectory() as directory:
            router = module.create_router(1, Path(directory))
            message = self.message(user=2)
            await router.message.handlers[0].callback(message)
            message.answer.assert_not_awaited()
            message = self.message(); message.video = object()
            self.assertIsNone(module.attachment(message))

    async def test_command_then_voice_and_language_choice(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            router = module.create_router(1, root)
            message = self.message()
            await router.message.handlers[0].callback(message)
            message.voice = SimpleNamespace(file_id='fixture', file_size=100)
            await router.message.handlers[1].callback(message)
            path = next((root / 'transcription').glob('*.json'))
            query = SimpleNamespace(message=SimpleNamespace(chat=message.chat, edit_reply_markup=AsyncMock()),
                                    from_user=message.from_user, answer=AsyncMock(), data=f'a2t:tt:{path.stem}')
            await router.callback_query.handlers[0].callback(query, SimpleNamespace())
            self.assertEqual(json.loads(path.read_text())['language'], 'tt')
            self.assertIn('Татарский', query.message.edit_reply_markup.await_args.kwargs['reply_markup'].inline_keyboard[1][0].text)

    async def test_uploaded_audio_card_can_open_transcription_without_reupload(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            vocal = root / 'modal-tests'; vocal.mkdir()
            key = 'b'*32
            (vocal / f'{key}.json').write_text(json.dumps({
                'file_id':'existing-telegram-file','title':'Song','expires_at':9999999999,'source_message_id':444}))
            router = module.create_router(1, root)
            message = self.message()
            query = SimpleNamespace(message=message, from_user=message.from_user,
                                    answer=AsyncMock(), data=f'a2t:source:{key}')
            await router.callback_query.handlers[0].callback(query, SimpleNamespace())
            card = json.loads(next((root / 'transcription').glob('*.json')).read_text())
            self.assertEqual(card['file_id'],'existing-telegram-file')
            self.assertEqual(card['language'],'ru')
            self.assertEqual(card['source_message_id'],444)
            self.assertEqual(message.answer.await_args.kwargs['reply_markup'].inline_keyboard[0][0].text,
                             'Транскрибировать')

    async def test_command_reply_keeps_audio_id_not_command_id(self):
        with tempfile.TemporaryDirectory() as directory:
            router = module.create_router(1, Path(directory))
            message = self.message()
            source = self.message()
            source.message_id = 777
            source.audio = SimpleNamespace(file_id='fixture', file_size=20, file_name='recording.m4a')
            message.reply_to_message = source
            await router.message.handlers[0].callback(message)
            path = next((Path(directory) / 'transcription').glob('*.json'))
            self.assertEqual(json.loads(path.read_text())['source_message_id'],777)
            self.assertEqual(message.answer.await_args.kwargs['reply_parameters'].message_id,777)

    async def test_transcript_and_txt_returned_only_once(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); router = module.create_router(1, root)
            message = self.message()
            message.audio = SimpleNamespace(file_id='fixture', file_size=20, file_name='recording.m4a')
            await router.message.handlers[0].callback(message)
            path = next((root / 'transcription').glob('*.json'))
            status = SimpleNamespace(edit_text=AsyncMock())
            message.answer = AsyncMock(return_value=status); message.answer_document = AsyncMock()
            query = SimpleNamespace(message=message, from_user=message.from_user, answer=AsyncMock(), data=f'a2t:run:{path.stem}')
            async def download(file_id, destination, **kwargs):
                destination.write_bytes(b'audio')
            with patch.dict('os.environ', {'MODAL_TRANSCRIBE_URL':'https://test.modal.run/', 'MODAL_TRANSCRIBE_TOKEN':'fixture'}), \
                 patch.object(module, 'audio_duration', AsyncMock(return_value=12)), \
                 patch.object(module, 'upload_audio', AsyncMock(return_value=json.dumps({'text':'Тест <речи>', 'language':'ru', 'segments': [
                     {'start': 0, 'end': 2, 'text': 'Тест <речи>'}]}).encode())) as upload:
                await router.callback_query.handlers[0].callback(query, SimpleNamespace(download=AsyncMock(side_effect=download)))
                await router.callback_query.handlers[0].callback(query, SimpleNamespace())
            upload.assert_awaited_once()
            self.assertEqual(upload.await_args.kwargs['fields'], {'language':'ru', 'stream':'true'})
            message.answer_document.assert_awaited_once()
            self.assertEqual(message.answer.await_args.kwargs['reply_parameters'].message_id,201)
            self.assertEqual(message.answer_document.await_args.kwargs['reply_parameters'].message_id,201)
            self.assertEqual(message.answer_document.await_args.args[0].data.decode(),
                             '1\n00:00:00,000 --> 00:00:02,000\nТест <речи>\n\n')
            self.assertIn('&lt;речи&gt;', status.edit_text.await_args.args[0])
            self.assertEqual(json.loads(path.read_text())['state'], 'done')
            self.assertEqual(list((root / 'transcription').glob('processing-*')), [])


class TimestampTests(unittest.TestCase):
    def test_txt_preserves_model_segment_times(self):
        result = {'text': 'one two', 'segments': [
            {'start': 12.3, 'end': 18.9, 'text': 'Первая реплика'},
            {'start': 3661.0, 'end': 3665.2, 'text': 'Вторая реплика'}]}
        self.assertEqual(module.transcript_with_timestamps(result),
                         '00:12 - Первая реплика\n01:01:01 - Вторая реплика')

    def test_filename_starts_with_source_audio_name(self):
        self.assertEqual(module.transcript_filename('Запись 001.m4a'), 'Запись 001_transcript.srt')
        self.assertEqual(module.transcript_filename('../sample.wav'), 'sample_transcript.srt')
        self.assertEqual(module.transcript_filename('a'*300+'.mp3'), 'a'*200+'_transcript.srt')


class BillingTests(unittest.TestCase):
    def test_metered_cost_and_remaining_budget(self):
        text = format_summary({'metered_cost':'0.0421', 'billed_cost':'0'})
        self.assertIn('$0.0421', text)
        self.assertIn('Остаток: $29.96', text)

    def test_missing_or_invalid_cost_is_unavailable_not_zero(self):
        for payload in [{}, {'metered_cost':'NaN','billed_cost':'0'}, {'metered_cost':'-1','billed_cost':'0'}]:
            self.assertIn('недоступны', format_summary(payload))

if __name__ == '__main__':
    unittest.main()
