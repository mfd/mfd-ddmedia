"""Access and archive boundaries for the private Modal integration."""
import asyncio
import io
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from media_bot.integrations.modal_vocals import create_router, audio_attachment, unpack_stems, VocalTestError
from media_bot.app import result_buttons


def archive_bytes(names):
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, 'w') as archive:
        for name in names:
            archive.writestr(name, b'fixture audio')
    return payload.getvalue()


class ModalAdminTests(unittest.IsolatedAsyncioTestCase):
    async def test_non_owner_and_groups_cannot_create_card(self):
        with tempfile.TemporaryDirectory() as d:
            router = create_router(1, Path(d))
            handler = router.message.handlers[0].callback
            for user,chat_type,chat_id in [(2,'private',2),(1,'group',-1)]:
                message=SimpleNamespace(from_user=SimpleNamespace(id=user),
                                        chat=SimpleNamespace(type=chat_type,id=chat_id),answer=AsyncMock())
                await handler(message)
                message.answer.assert_not_awaited()
            self.assertEqual(list(Path(d).iterdir()), [])

    async def test_audio_card_waits_for_explicit_choice(self):
        with tempfile.TemporaryDirectory() as d:
            router = create_router(1, Path(d))
            handler = router.message.handlers[0].callback
            audio=SimpleNamespace(file_id='fixture',file_name='test.mp3',file_size=10,
                                  title='Track',performer='Artist',duration=90,thumbnail=None)
            message=SimpleNamespace(from_user=SimpleNamespace(id=1),chat=SimpleNamespace(type='private',id=1),
                                    audio=audio,document=None,video=None,video_note=None,answer=AsyncMock())
            with patch.dict('os.environ',{'MODAL_VOCAL_URL':'https://example.com','MODAL_VOCAL_TOKEN':'fixture'}):
                await handler(message)
            markup=message.answer.await_args.kwargs['reply_markup']
            choices=[button.callback_data for row in markup.inline_keyboard for button in row]
            self.assertEqual(len(choices),2)
            self.assertTrue(any(value.startswith('vtest:full:') for value in choices))
            self.assertTrue(any(value.startswith('a2t:source:') for value in choices))

    async def test_callback_rejects_non_owner(self):
        with tempfile.TemporaryDirectory() as d:
            router = create_router(1, Path(d))
            handler=router.callback_query.handlers[0].callback
            query=SimpleNamespace(message=SimpleNamespace(chat=SimpleNamespace(type='private',id=2)),
                                  from_user=SimpleNamespace(id=2),answer=AsyncMock(),data='vtest:open')
            await handler(query, SimpleNamespace())
            self.assertTrue(query.answer.await_args.kwargs['show_alert'])


    async def test_stage_timer_does_not_repeat_model_request(self):
        from media_bot.integrations import modal_vocals as module
        status=SimpleNamespace(edit_text=AsyncMock())
        async def inference(*args, on_event, transcription=False):
            await on_event({"completed": 1, "total": 4, "remaining_seconds": 3})
            await asyncio.sleep(.025)
            return b'zip'
        with patch.object(module, 'separate_excerpt', AsyncMock(side_effect=inference)) as request:
            result=await module.separate_with_status(Path('unused'), 'https://test.modal.run', 'fixture',
                                                     status, 180, refresh_seconds=.005)
        self.assertEqual(result,b'zip')
        request.assert_awaited_once()
        self.assertGreater(status.edit_text.await_count,1)
        self.assertIn('BS-RoFormer',status.edit_text.await_args.args[0])
        self.assertIn('Прошло:',status.edit_text.await_args.args[0])
        self.assertIn('25%', status.edit_text.await_args.args[0])


    async def test_result_is_three_audio_players_and_download_buttons(self):
        import json
        from media_bot.integrations import modal_vocals as module
        with tempfile.TemporaryDirectory() as d:
            data=Path(d)
            router=create_router(1,data)
            key='a'*32
            root=data/'modal-tests';root.mkdir()
            (root/(key+'.json')).write_text(json.dumps({
                'file_id':'fixture','suffix':'.mp3','title':'Song','artist':'Artist',
                'expires_at':9999999999,'thumbnail':None}))
            status=SimpleNamespace(edit_text=AsyncMock(), delete=AsyncMock())
            message=SimpleNamespace(chat=SimpleNamespace(type='private',id=1),
                                    answer=AsyncMock(return_value=status))
            query=SimpleNamespace(message=message,from_user=SimpleNamespace(id=1),
                                  answer=AsyncMock(),data='vtest:preview:'+key)
            async def download(_id,destination,**kwargs):
                destination.write_bytes(b'input')
            async def prepare(_source,target,seconds):
                target.write_bytes(b'original')
            bot=SimpleNamespace(download=AsyncMock(side_effect=download),send_media_group=AsyncMock())
            with patch.dict('os.environ',{'MODAL_VOCAL_URL':'https://example.com','MODAL_VOCAL_TOKEN':'fixture'}), \
                 patch.object(module,'audio_duration',new=AsyncMock(return_value=60)), \
                 patch.object(module,'prepare_excerpt',new=AsyncMock(side_effect=prepare)), \
                 patch.object(module,'separate_excerpt',new=AsyncMock(return_value=archive_bytes(['vocals.mp3','instrumental.mp3']))), \
                 patch.object(module,'write_audio_tags'):
                await router.callback_query.handlers[0].callback(query,bot)
            media=bot.send_media_group.await_args.kwargs['media']
            self.assertEqual(len(media),3)
            self.assertEqual([item.title for item in media], ['[orig]- Song', '[vocal]- Song', '[inst]- Song'])
            self.assertTrue(all(item.performer=='Artist' for item in media))
            self.assertTrue(all((root/key/name).is_file() for name in ['original.mp3','vocals.mp3','instrumental.mp3']))
            markup=message.answer.await_args.kwargs['reply_markup']
            self.assertEqual(len(markup.inline_keyboard[0]),3)
            self.assertEqual(markup.inline_keyboard[1][0].text, 'Разобрать вокал')
            self.assertEqual(markup.inline_keyboard[2][0].text, 'Разобрать инструментал')
            self.assertEqual(markup.inline_keyboard[-1][0].text, '← Назад')
            self.assertEqual(markup.inline_keyboard[-1][0].callback_data, 'menu:home')
            self.assertEqual(markup.inline_keyboard[0][2].text, 'Инструментал')
            metadata_messages=[call.args[0] for call in message.answer.await_args_list
                               if call.kwargs.get('parse_mode')=='HTML']
            self.assertIn('<b>Артист:</b> Artist', metadata_messages[0])
            status.delete.assert_awaited_once()

    async def test_vocal_details_reuses_cached_stem_and_results(self):
        import json
        from media_bot.integrations import modal_vocals as module
        with tempfile.TemporaryDirectory() as d:
            data = Path(d)
            key = 'a' * 32
            folder = data / 'modal-tests' / key
            folder.mkdir(parents=True)
            (folder.parent / (key + '.json')).write_text(json.dumps({
                'title': 'Track', 'artist': 'Artist', 'expires_at': 9999999999}))
            source = folder / 'vocals.mp3'
            source.write_bytes(b'vocal')
            status = SimpleNamespace(edit_text=AsyncMock())
            message = SimpleNamespace(chat=SimpleNamespace(type='private', id=1),
                                      answer=AsyncMock(return_value=status))
            query = SimpleNamespace(message=message, from_user=SimpleNamespace(id=1),
                                    answer=AsyncMock(), data='vtest:vocal-detail:' + key)
            bot = SimpleNamespace(send_media_group=AsyncMock())
            handler = create_router(1, data).callback_query.handlers[0].callback
            with patch.dict('os.environ', {'MODAL_VOCAL_DETAILS_URL': 'https://example.com',
                                           'MODAL_VOCAL_TOKEN': 'fixture'}), \
                 patch.object(module, 'audio_duration', AsyncMock(return_value=60)), \
                 patch.object(module, 'detect_active_stems', AsyncMock(return_value=['Основной вокал'])), \
                 patch.object(module, 'upload_audio', AsyncMock(return_value=archive_bytes(
                     ['lead.mp3', 'backing.mp3']))) as upload:
                await handler(query, bot)
                await handler(query, bot)
            upload.assert_awaited_once()
            self.assertEqual(upload.await_args.args[0], source)
            self.assertEqual(bot.send_media_group.await_count, 2)
            self.assertEqual(len(bot.send_media_group.await_args.kwargs['media']), 2)
            edits = [call.args[0] for call in status.edit_text.await_args_list]
            self.assertTrue(any('2/4.' in text for text in edits))
            self.assertTrue(any('3/4.' in text for text in edits))
            self.assertTrue(any('4/4.' in text for text in edits))
            self.assertIn('Обнаружено голосов: 1', edits[-1])

    def test_stem_player_button_and_group_resolution(self):
        import json
        from media_bot.integrations.modal_vocals import stem_player_button
        from media_bot.web.stem_player import render_stem_player_html, resolve_stem_group
        key = 'b' * 32
        with patch.dict('os.environ', {'PUBLIC_BASE_URL': 'https://bot.example.com'}):
            button = stem_player_button(key, 'main')
            self.assertIsNotNone(button)
            self.assertEqual(button.text, '🎛 Показать дорожки')
            self.assertEqual(button.web_app.url, f'https://bot.example.com/stems/{key}/main')
        with patch.dict('os.environ', {'PUBLIC_BASE_URL': 'http://insecure.example.com'}):
            self.assertIsNone(stem_player_button(key, 'main'))
        with tempfile.TemporaryDirectory() as d:
            data = Path(d)
            folder = data / 'modal-tests' / key
            folder.mkdir(parents=True)
            (folder.parent / (key + '.json')).write_text(json.dumps({
                'title': 'Мины', 'artist': 'Андрей Катиков', 'expires_at': 9999999999}))
            (folder / 'vocals.mp3').write_bytes(b'v')
            (folder / 'instrumental.mp3').write_bytes(b'i')
            resolved = resolve_stem_group(data, key, 'main')
            self.assertIsNotNone(resolved)
            card, _, stems = resolved
            self.assertEqual([s['id'] for s in stems], ['vocals', 'instrumental'])
            page = render_stem_player_html(card, stems)
            self.assertIn('telegram-web-app.js', page)
            self.assertIn('Андрей Катиков — Мины', page)
            self.assertIsNone(resolve_stem_group(data, 'bad-key', 'main'))


class ModalFileTests(unittest.TestCase):
    def test_video_has_no_attachment_or_split_button(self):
        self.assertIsNone(audio_attachment(SimpleNamespace(video=object(),video_note=None,audio=None,document=None)))
        keyboard=result_buttons('fixture',False,owner_only=True)
        self.assertFalse(any(button.callback_data.startswith('vtest:') for row in keyboard.inline_keyboard for button in row))
        keyboard=result_buttons('fixture',True)
        self.assertFalse(any(button.callback_data.startswith('vtest:') for row in keyboard.inline_keyboard for button in row))
        keyboard=result_buttons('fixture',True,owner_only=True)
        self.assertTrue(any(button.callback_data=='vtest:open' for row in keyboard.inline_keyboard for button in row))
        labels=[button.text for row in keyboard.inline_keyboard for button in row]
        self.assertIn('Караоке (голос+инструментал)',labels)
        self.assertIn('Распознать текст',labels)

    def test_zip_paths_are_not_extracted(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(VocalTestError):
                unpack_stems(archive_bytes(['../vocals.mp3','instrumental.mp3']),Path(d))
            self.assertEqual(list(Path(d).iterdir()),[])
            vocals,inst=unpack_stems(archive_bytes(['vocals.mp3','instrumental.mp3']),Path(d))
            self.assertTrue(vocals.is_file() and inst.is_file())


class ModalPresentationTests(unittest.TestCase):
    def test_metadata_escapes_values_and_omits_unknown_fields(self):
        from media_bot.integrations.modal_vocals import result_details
        body=result_details({'title':'Song <demo>','artist':'Artist & Co','album':'Album',
                             'label':'Label','year':'2025'},'mfdmediabot')
        self.assertIn('Song &lt;demo&gt;',body)
        self.assertIn('Артист:</b> Artist &amp; Co',body)
        self.assertIn('Альбом:</b> Album',body)
        self.assertIn('Лейбл:</b> Label',body)
        self.assertIn('Год выпуска:</b> 2025',body)
        self.assertIn('https://t.me/mfdmediabot',body)
        self.assertNotIn('Альбом:',result_details({'title':'Song'}))


class ModalNavigationTests(unittest.IsolatedAsyncioTestCase):
    async def test_result_back_opens_main_menu(self):
        import media_bot.app as app
        message=SimpleNamespace(chat=SimpleNamespace(type='private'),edit_text=AsyncMock())
        query=SimpleNamespace(message=message,data='menu:home',
                              from_user=SimpleNamespace(id=1),answer=AsyncMock())
        storage=SimpleNamespace(settings=lambda _: {'language':'ru'})
        with patch.object(app,'storage',storage,create=True),patch.object(app,'allowed',return_value=True):
            await app.menu_callback(query)
        keyboard=message.edit_text.await_args.kwargs['reply_markup']
        self.assertIn('menu:files:all:0',[button.callback_data for row in keyboard.inline_keyboard for button in row])
        query.answer.assert_awaited_once()
