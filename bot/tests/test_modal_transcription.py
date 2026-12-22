"""Consent, language selection, duplicate submission and Modal redirect regression tests."""
import asyncio
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SendDocument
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
    async def test_music_separates_vocals_before_whisper(self):
        await self.check_music_transcription(12)

    async def test_music_transcribes_all_vocal_parts_with_original_timestamps(self):
        await self.check_music_transcription(3600)

    async def check_music_transcription(self, duration):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            router = module.create_router(1, root)
            message = self.message()
            message.audio = SimpleNamespace(file_id='fixture', file_size=20, file_name='song.mp3',
                                            performer='Исполнитель')
            await router.message.handlers[0].callback(message)
            key = next((root / 'transcription').glob('*.json')).stem
            status = SimpleNamespace(edit_text=AsyncMock(), edit_reply_markup=AsyncMock())
            message.answer = AsyncMock(return_value=status)
            message.answer_document = AsyncMock()
            query = SimpleNamespace(message=message, from_user=message.from_user,
                                    answer=AsyncMock(), data=f'a2t:run:{key}')
            calls = []

            async def download(file_id, destination, **kwargs):
                destination.write_bytes(b'mix')

            async def separate(path, *args, **kwargs):
                calls.append(('separate', path.name))
                self.assertTrue(kwargs['transcription'])
                payload = io.BytesIO()
                with zipfile.ZipFile(payload, 'w') as archive:
                    archive.writestr('vocals.flac', b'vocals')
                return payload.getvalue()

            async def extract(source, target, *, offset, length, for_separation):
                self.assertTrue(for_separation)
                self.assertEqual(length, module.VOCAL_CHUNK_DURATION)
                calls.append(('extract', offset))
                target.write_bytes(b'mix-part')

            async def transcribe(path, *args, **kwargs):
                calls.append(('transcribe', path.name))
                self.assertEqual(path.read_bytes(), b'vocals')
                return json.dumps({'text': 'Тест', 'language': 'ru', 'segments': [
                    {'start': 0, 'end': 1, 'text': 'Тест'}]}).encode()

            with patch.dict('os.environ', {'MODAL_TRANSCRIBE_URL': 'https://test.modal.run/',
                                           'MODAL_TRANSCRIBE_TOKEN': 'fixture',
                                           'MODAL_VOCAL_URL': 'https://vocal.modal.run/',
                                           'MODAL_VOCAL_TOKEN': 'fixture'}), \
                 patch.object(module, 'audio_duration', AsyncMock(return_value=duration)), \
                 patch.object(module, 'extract_video_audio', side_effect=extract), \
                 patch.object(module, 'separate_with_status', side_effect=separate), \
                 patch.object(module, 'upload_audio', side_effect=transcribe):
                await router.callback_query.handlers[0].callback(
                    query, SimpleNamespace(download=AsyncMock(side_effect=download)))
            if duration == 12:
                self.assertEqual(calls, [('separate', 'recording.mp3'), ('transcribe', 'vocals.flac')])
            else:
                offsets = range(0, duration, module.VOCAL_CHUNK_DURATION)
                preparation = [call for offset in offsets
                               for call in [('extract', offset), ('separate', 'input.mp3')]]
                self.assertEqual(calls, preparation + [('transcribe', 'vocals.flac')] * len(offsets))
                vtt = message.answer_document.await_args.args[0].data.decode()
                self.assertIn('00:57:30.000 --> 00:57:31.000', vtt)

    def test_recognizes_existing_vocal_stems(self):
        self.assertTrue(module.is_vocal_stem('[vocal]-Последняя дискотека'))
        self.assertTrue(module.is_vocal_stem('Монеточка-Последняя-дискотека-vocals.mp3'))
        self.assertFalse(module.is_vocal_stem('[orig]-Последняя дискотека'))
        self.assertFalse(module.is_vocal_stem('Vocal jazz.mp3'))

    async def test_vocal_audio_skips_separation_even_when_music_selected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            router = module.create_router(1, root)
            message = self.message()
            message.audio = SimpleNamespace(file_id='fixture', file_size=20, file_name='track.mp3',
                                            title='[vocal]-Трек', performer='Исполнитель')
            await router.message.handlers[0].callback(message)
            card = json.loads(next((root / 'transcription').glob('*.json')).read_text())
            self.assertTrue(card['vocal'])
            self.assertFalse(card['music'])

    def message(self, user=1, **kwargs):
        return SimpleNamespace(message_id=201, from_user=SimpleNamespace(id=user),
            chat=SimpleNamespace(id=user, type='private'), audio=None, voice=None, document=None,
            video=None, video_note=None, reply_to_message=None, answer=AsyncMock(), **kwargs)

    async def test_card_defaults_to_russian_and_does_not_submit(self):
        with tempfile.TemporaryDirectory() as directory:
            router = module.create_router(1, Path(directory))
            message = self.message()
            message.audio = SimpleNamespace(file_id='fixture', file_size=20, file_name='recording.m4a',
                                            performer='Исполнитель')
            await router.message.handlers[0].callback(message)
            markup = message.answer.await_args.kwargs['reply_markup']
            self.assertEqual(markup.inline_keyboard[0][0].text, 'Транскрибировать')
            self.assertEqual(markup.inline_keyboard[1][0].text, f'Язык: {module.LANGUAGES[module.default_language()]}')
            cards = list((Path(directory) / 'transcription').glob('*.json'))
            self.assertEqual(json.loads(cards[0].read_text())['language'], module.default_language())

    def test_russian_defaults_to_large_when_configured(self):
        with patch.dict('os.environ', {'MODAL_TRANSCRIBE_RU_URL': 'https://example.test',
                                      'MODAL_TRANSCRIBE_GIGAAM_URL': ''}):
            self.assertEqual(module.default_language(), 'ru-quality')
        with patch.dict('os.environ', {'MODAL_TRANSCRIBE_RU_URL': '', 'MODAL_TRANSCRIBE_GIGAAM_URL': ''}):
            self.assertEqual(module.default_language(), 'ru')

    def test_russian_defaults_to_gigaam_when_both_models_are_configured(self):
        with patch.dict('os.environ', {'MODAL_TRANSCRIBE_GIGAAM_URL': 'https://gigaam.test',
                                      'MODAL_TRANSCRIBE_RU_URL': 'https://whisper.test'}):
            self.assertEqual(module.default_language(), 'ru-gigaam')
            self.assertEqual(module.transcription_model('ru-gigaam'),
                             ('MODAL_TRANSCRIBE_GIGAAM_URL', 'GigaAM v3 E2E-RNN-T', 'ru'))

    async def test_non_owner_cannot_create_task_and_video_is_supported(self):
        with tempfile.TemporaryDirectory() as directory:
            router = module.create_router(1, Path(directory))
            message = self.message(user=2)
            await router.message.handlers[0].callback(message)
            message.answer.assert_not_awaited()
            message = self.message(); message.video = object()
            self.assertIs(module.attachment(message), message.video)

    async def test_uncaptioned_video_upload_offers_transcription(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            router = module.create_router(1, root)
            message = self.message(caption=None)
            message.video = SimpleNamespace(file_id='video', file_size=377_000_000, file_name=None)
            handler = router.message.handlers[2]
            matched, _ = await handler.check(message)
            self.assertTrue(matched)
            await handler.callback(message)
            card = json.loads(next((root / 'transcription').glob('*.json')).read_text())
            self.assertEqual(card['source_kind'], 'video')
            self.assertEqual(card['source_message_id'], message.message_id)
            self.assertFalse(card['music'])
            self.assertEqual(message.answer.await_args.kwargs['reply_markup'].inline_keyboard[0][0].text,
                             'Транскрибировать')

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
            status = SimpleNamespace(edit_text=AsyncMock(), edit_reply_markup=AsyncMock())
            message.answer = AsyncMock(return_value=status); message.answer_document = AsyncMock()
            query = SimpleNamespace(message=message, from_user=message.from_user, answer=AsyncMock(), data=f'a2t:run:{path.stem}')
            async def download(file_id, destination, **kwargs):
                destination.write_bytes(b'audio')
            with patch.dict('os.environ', {'MODAL_TRANSCRIBE_URL':'https://test.modal.run/', 'MODAL_TRANSCRIBE_TOKEN':'fixture',
                                          'MODAL_SUMMARY_URL':'https://summary.modal.run/'}), \
                 patch.object(module, 'audio_duration', AsyncMock(return_value=12)), \
                 patch.object(module, 'upload_audio', AsyncMock(return_value=json.dumps({'text':'Тест <речи>', 'language':'ru', 'segments': [
                     {'start': 0, 'end': 2, 'text': 'Тест <речи>'}]}).encode())) as upload:
                await router.callback_query.handlers[0].callback(query, SimpleNamespace(download=AsyncMock(side_effect=download)))
                await router.callback_query.handlers[0].callback(query, SimpleNamespace())
            upload.assert_awaited_once()
            self.assertEqual(upload.await_args.args[0].name, 'recording.m4a')
            self.assertEqual(upload.await_args.kwargs['fields'], {'language':'ru', 'stream':'true'})
            message.answer_document.assert_awaited_once()
            self.assertEqual(message.answer.await_args.kwargs['reply_parameters'].message_id,201)
            self.assertEqual(message.answer_document.await_args.kwargs['reply_parameters'].message_id,201)
            button = message.answer_document.await_args.kwargs['reply_markup'].inline_keyboard[0][0]
            self.assertEqual(button.callback_data, f'a2t:summary:{path.stem}')
            self.assertEqual(message.answer_document.await_args.args[0].data.decode(),
                             'WEBVTT\n\n1\n00:00:00.000 --> 00:00:02.000\nТест &lt;речи&gt;\n\n')
            self.assertIn('&lt;речи&gt;', status.edit_text.await_args.args[0])
            self.assertEqual(json.loads(path.read_text())['state'], 'done')
            self.assertEqual(list((root / 'transcription').glob('processing-*')), [])

    async def test_group_reuses_cached_vtt_and_retries_flood_control(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            router = module.create_router(1, root)
            message = self.message()
            message.chat = SimpleNamespace(type='group', id=-100)
            message.audio = SimpleNamespace(file_id='fixture', file_unique_id='unique', file_size=20,
                                            file_name='recording.m4a')
            await router.message.handlers[0].callback(message)
            old_path = next((root / 'transcription').glob('*.json'))
            old = json.loads(old_path.read_text())
            vtt = 'WEBVTT\n\n1\n00:00:00.000 --> 00:00:02.000\nТест\n\n'
            old.update(state='done', transcript='00:00 - Тест', vtt=vtt, detected_language='ru')
            old_path.write_text(json.dumps(old))
            message.message_id = 202
            message.audio.file_id = 'forwarded'
            await router.message.handlers[0].callback(message)
            path = next(p for p in (root / 'transcription').glob('*.json') if p != old_path)
            status = SimpleNamespace(edit_text=AsyncMock(), edit_reply_markup=AsyncMock())
            message.answer = AsyncMock(return_value=status)
            message.answer_document = AsyncMock(side_effect=[
                TelegramRetryAfter(SendDocument(chat_id=-100, document='test'), 'Flood control', 0), None])
            query = SimpleNamespace(message=message, from_user=message.from_user,
                                    answer=AsyncMock(), data=f'a2t:run:{path.stem}')
            bot = SimpleNamespace(download=AsyncMock())
            with (
                patch.dict('os.environ', {'MODAL_TRANSCRIBE_URL': 'https://test.modal.run/',
                                          'MODAL_TRANSCRIBE_TOKEN': 'fixture'}),
                patch.object(module, 'upload_audio', AsyncMock()) as upload,
            ):
                await router.callback_query.handlers[0].callback(query, bot)
            bot.download.assert_not_awaited()
            upload.assert_not_awaited()
            self.assertEqual(message.answer_document.await_count, 2)
            self.assertEqual(message.answer_document.await_args.args[0].data.decode(), vtt)
            self.assertEqual(message.answer_document.await_args.kwargs['reply_parameters'].message_id, 202)
            self.assertEqual(json.loads(path.read_text())['state'], 'done')


class TimestampTests(unittest.TestCase):
    def test_legacy_subtitles_recovered_from_start_times(self):
        self.assertIn('00:25:16.000 --> 00:25:45.000',
                      module.recover_subtitles('25:16 - Первая\n25:45 - Вторая'))

    def test_video_results_offer_burned_subtitles(self):
        with patch.dict('os.environ', {'MODAL_SUMMARY_URL': 'https://summary.test/'}):
            video = module.result_markup('test', video_subtitles=True)
            audio = module.result_markup('test', video_subtitles=False)
        self.assertEqual([row[0].callback_data for row in video.inline_keyboard],
                         ['a2t:summary:test', 'a2t:burn:test'])
        self.assertEqual([row[0].callback_data for row in audio.inline_keyboard], ['a2t:summary:test'])

    def test_txt_preserves_model_segment_times(self):
        result = {'text': 'one two', 'segments': [
            {'start': 12.3, 'end': 18.9, 'text': 'Первая реплика'},
            {'start': 3661.0, 'end': 3665.2, 'text': 'Вторая реплика'}]}
        self.assertEqual(module.transcript_with_timestamps(result),
                         '00:12 - Первая реплика\n01:01:01 - Вторая реплика')

    def test_filename_starts_with_source_audio_name(self):
        self.assertEqual(module.transcript_filename('Запись 001.m4a'), 'Запись 001_transcript.vtt')
        self.assertEqual(module.transcript_filename('../sample.wav'), 'sample_transcript.vtt')
        self.assertEqual(module.transcript_filename('a'*300+'.mp3'), 'a'*200+'_transcript.vtt')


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
