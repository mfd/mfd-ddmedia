"""Private admin pilot: recorder audio -> language card -> Modal -> text/SRT."""
from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import os
import secrets
import tempfile
import time
from pathlib import Path

from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.types import (BufferedInputFile, CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message, ReplyParameters)

from .modal_http import ModalRequestError, upload_audio
from .modal_vocals import AUDIO_EXTENSIONS, audio_duration, VocalTestError

LANGUAGES = {'ru': 'Русский', 'en': 'Английский', 'tt': 'Татарский', 'auto': 'Автоопределение'}
MAX_BYTES = 50 * 1024**2
MAX_DURATION = 90 * 60
CHUNK_DURATION = 15 * 60
MAX_SOURCE_BYTES = 500 * 1024**2
VIDEO_EXTENSIONS = {'.mp4', '.m4v', '.mov', '.mkv', '.webm', '.avi'}
TTL = 7200
log = logging.getLogger(__name__)


def attachment(message: Message | None):
    if message is None or message.video or message.video_note:
        return message.video if message and message.video else None
    if message.audio or message.voice:
        return message.audio or message.voice
    document = message.document
    if document and (Path(document.file_name or '').suffix.lower() in AUDIO_EXTENSIONS
                     or (document.mime_type or '').startswith('audio/')
                     or Path(document.file_name or '').suffix.lower() in VIDEO_EXTENSIONS
                     or (document.mime_type or '').startswith('video/')):
        return document
    return None


async def extract_video_audio(source: Path, target: Path, *,
                              offset: int = 0, length: int | None = None) -> None:
    seek = ['-ss', str(offset)] if offset else []
    limit = ['-t', str(length)] if length is not None else []
    process = await asyncio.create_subprocess_exec(
        'ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin', '-y', *seek, '-i', str(source), *limit,
        '-vn', '-ac', '1', '-ar', '16000', '-threads', '1', '-c:a', 'libmp3lame',
        '-b:a', '64k', str(target),
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    try:
        await asyncio.wait_for(process.wait(), timeout=300)
    except BaseException:
        if process.returncode is None:
            process.kill()
            await process.wait()
        raise
    if process.returncode or not target.is_file() or target.stat().st_size == 0:
        raise ModalRequestError('Не удалось подготовить звуковую дорожку.')
    if target.stat().st_size > MAX_BYTES:
        raise ModalRequestError('Извлечённая аудиодорожка превышает лимит 50 МБ.')


def card_markup(key: str, language: str, choosing: bool = False, *, private: bool = True) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text='Транскрибировать', callback_data=f'a2t:run:{key}')],
            [InlineKeyboardButton(text=f'Язык: {LANGUAGES[language]}', callback_data=f'a2t:languages:{key}')]]
    if choosing:
        rows.extend([[InlineKeyboardButton(text=('✓ ' if code == language else '') + label,
                                          callback_data=f'a2t:{code}:{key}')]
                     for code, label in LANGUAGES.items()])
    if private or choosing:
        back = 'menu:home' if private else f'a2t:back:{key}'
        rows.append([InlineKeyboardButton(text='← Назад', callback_data=back)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def progress_markup(key: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text='Отменить', callback_data=f'a2t:cancel:{key}')]])


def progress_bar(percent: int) -> str:
    percent = max(0, min(100, percent))
    filled = min(10, percent // 10)
    return f"[{'■' * filled}{'□' * (10 - filled)}] {percent}%"


def format_time(seconds: float) -> str:
    seconds = max(0, int(seconds))
    return (f'{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}'
            if seconds >= 3600 else f'{seconds // 60:02d}:{seconds % 60:02d}')


def timed_segments(result: dict, offset: int = 0):
    for segment in result.get('segments') or []:
        try:
            start, end = float(segment['start']), float(segment['end'])
            text = str(segment['text']).strip()
            if 0 <= start <= end < 86400 and text:
                yield start + offset, end + offset, text
        except (KeyError, TypeError, ValueError, OverflowError):
            continue


def transcript_with_timestamps(result: dict, offset: int = 0) -> str:
    lines = [f'{format_time(start)} - {text}' for start, _, text in timed_segments(result, offset)]
    return '\n'.join(lines) if lines else str(result.get('text') or '')


def subtitle_file(segments: list[tuple[float, float, str]]) -> str:
    def timecode(value: float) -> str:
        seconds, milliseconds = divmod(round(value * 1000), 1000)
        return f'{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d},{milliseconds:03d}'

    return ''.join(
        f'{index}\n{timecode(start)} --> {timecode(end)}\n{" ".join(text.split())}\n\n'
        for index, (start, end, text) in enumerate(segments, 1)
    )


def transcript_filename(title: str) -> str:
    name = str(title).replace('\\', '/').rsplit('/', 1)[-1]
    if Path(name).suffix.lower() in AUDIO_EXTENSIONS | VIDEO_EXTENSIONS:
        name = Path(name).stem
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', name).strip('. ')
    while len(name.encode('utf-8')) > 200:
        name = name[:-1]
    return (name or 'audio') + '_transcript.srt'


def create_router(owner_id: int, data_dir: Path) -> Router:
    router = Router(name='admin_modal_transcription')
    pending: dict[int, float] = {}
    active_tasks: dict[str, asyncio.Task] = {}
    lock = asyncio.Lock()
    root = data_dir / 'transcription'

    def allowed(message: Message, user: int | None) -> bool:
        return bool(owner_id and user == owner_id and (
            message.chat.type in {'group', 'supergroup'}
            or (message.chat.type == 'private' and message.chat.id == owner_id)))

    def save(key: str, card: dict) -> None:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = root / f'{key}.json'
        temporary = path.with_suffix('.tmp')
        with os.fdopen(os.open(temporary, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600), 'w') as stream:
            json.dump(card, stream, ensure_ascii=False)
        os.replace(temporary, path)

    def load(key: str) -> dict:
        if len(key) != 32 or any(character not in '0123456789abcdef' for character in key):
            raise ModalRequestError('Карточка недоступна.')
        try:
            card = json.loads((root / f'{key}.json').read_text())
            if card['expires_at'] <= time.time():
                raise ValueError
            return card
        except (OSError, ValueError, KeyError) as error:
            raise ModalRequestError('Пришлите аудио заново: срок действия карточки истёк.') from error

    async def show_card(message: Message) -> None:
        source = message if attachment(message) else message.reply_to_message
        item = attachment(source)
        if item is None:
            pending[message.chat.id] = time.time() + 600
            await message.answer('Пришлите аудиофайл или голосовое сообщение. Также можно добавить '
                                 '/v2t в подпись к файлу либо ответить этой командой на аудио.')
            return
        is_video = bool(source.video or (source.document and (
            Path(source.document.file_name or '').suffix.lower() in VIDEO_EXTENSIONS
            or (source.document.mime_type or '').startswith('video/'))))
        max_size = MAX_SOURCE_BYTES
        if not item.file_size or not 0 < item.file_size <= max_size:
            await message.answer('Пришлите непустой файл до 500 МБ и длительностью до 90 минут.')
            return
        await show_source_card(message, item.file_id,
                               str(getattr(item, 'file_name', None)
                                   or ((source.caption or '').splitlines()[0] if is_video else 'Запись диктофона'))[:120],
                               getattr(source, 'message_id', None),
                               'video' if is_video else 'voice' if getattr(source, 'voice', None)
                               else 'audio' if getattr(source, 'audio', None) else 'document')

    async def show_source_card(message: Message, file_id: str, title: str,
                               source_message_id: int | None, source_kind: str = 'audio') -> None:
        if type(source_message_id) is not int or source_message_id <= 0:
            raise ModalRequestError('Ответьте командой /v2t на исходное аудио, чтобы связать тайминги с записью.')
        pending.pop(message.chat.id, None)
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        for path in root.glob('*.json'):
            if path.stat().st_mtime < time.time() - TTL:
                path.unlink(missing_ok=True)
        key = secrets.token_hex(16)
        save(key, {'file_id': file_id, 'title': title, 'language': 'ru',
                   'expires_at': time.time() + TTL, 'state': 'ready',
                   'source_message_id': source_message_id, 'source_kind': source_kind,
                   'chat_id': message.chat.id})
        label = 'Видео' if source_kind == 'video' else 'Аудио'
        await message.answer(f'{label}: {title}\nРаспознавание текста · до 90 минут\nОбработка: ИИ-модель Whisper large-v3-turbo',
                             parse_mode=None, reply_markup=card_markup(key, 'ru', private=message.chat.type == 'private'),
                             reply_parameters=ReplyParameters(message_id=source_message_id))

    @router.message(Command('v2t', 'a2t'))
    async def command(message: Message) -> None:
        if allowed(message, message.from_user.id if message.from_user else None):
            await show_card(message)

    @router.message(lambda message: bool(message.from_user and message.from_user.id == owner_id
                    and pending.get(message.chat.id, 0) > time.time() and attachment(message)))
    async def next_audio(message: Message) -> None:
        if allowed(message, message.from_user.id if message.from_user else None):
            await show_card(message)

    @router.callback_query(F.data.startswith('a2t:'))
    async def callback(query: CallbackQuery, bot: Bot) -> None:
        if not query.message or not allowed(query.message, query.from_user.id):
            await query.answer('Доступно только администратору.', show_alert=True)
            return
        if query.data == 'a2t:open':
            await query.answer()
            await show_card(query.message)
            return
        try:
            _, action, key = (query.data or '').split(':')
            if action == 'cancel':
                if load(key).get('chat_id', owner_id) != query.message.chat.id:
                    raise ModalRequestError('Карточка доступна только в исходном чате.')
                task = active_tasks.get(key)
                if task is None or task.done():
                    await query.answer('Распознавание уже завершено.')
                    return
                await query.answer('Отменяю распознавание…')
                task.cancel()
                return
            if action == 'source':
                if query.message.chat.type != 'private':
                    raise ModalRequestError('Ответьте /v2t на исходное сообщение в этом чате.')
                if len(key) != 32 or any(c not in '0123456789abcdef' for c in key):
                    raise ModalRequestError('Карточка недоступна.')
                try:
                    source = json.loads((data_dir / 'modal-tests' / f'{key}.json').read_text())
                    if source['expires_at'] <= time.time():
                        raise ValueError
                    file_id, title = source['file_id'], source.get('title', 'Аудио')
                except (OSError, ValueError, KeyError) as error:
                    raise ModalRequestError('Пришлите аудио заново: карточка недоступна.') from error
                await query.answer()
                await show_source_card(query.message, file_id, title, source.get('source_message_id'),
                                       source.get('source_kind', 'audio'))
                return
            card = load(key)
            if card.get('chat_id', owner_id) != query.message.chat.id:
                raise ModalRequestError('Карточка доступна только в исходном чате.')
            if action in {'languages', 'back'} or action in LANGUAGES:
                if card['state'] != 'ready':
                    raise ModalRequestError('Задача уже запущена. Пришлите аудио заново для нового распознавания.')
                if action in LANGUAGES:
                    card['language'] = action
                    save(key, card)
                await query.answer()
                await query.message.edit_reply_markup(
                    reply_markup=card_markup(key, card['language'], action == 'languages',
                                             private=query.message.chat.type == 'private'))
                return
            if action == 'run' and (type(card.get('source_message_id')) is not int
                                    or card['source_message_id'] <= 0):
                raise ModalRequestError('Карточка создана до обновления. Ответьте /v2t на исходное аудио.')
            if action != 'run':
                raise ModalRequestError('Неизвестная кнопка.')
            if card['state'] != 'ready':
                raise ModalRequestError('Задача уже запущена или завершена.')
            if lock.locked():
                raise ModalRequestError('Дождитесь завершения предыдущего распознавания.')
            if (data_dir / 'maintenance').exists():
                raise ModalRequestError('Идут технические работы. Попробуйте позже.')
            url, token = os.environ.get('MODAL_TRANSCRIBE_URL', ''), os.environ.get('MODAL_TRANSCRIBE_TOKEN', '')
            if not url or not token:
                raise ModalRequestError('Распознавание ещё не настроено на сервере.')
        except (ModalRequestError, ValueError) as error:
            await query.answer(str(error), show_alert=True)
            return
        await query.answer()
        async with lock:
            # Reload inside lock: a second queued click cannot submit another POST.
            card = load(key)
            if card['state'] != 'ready':
                return
            card['state'] = 'running'
            save(key, card)
            reply = ReplyParameters(message_id=card['source_message_id'])
            try:
                status = await query.message.answer('1/3. Готовлю данные для распознавания…',
                                                    reply_parameters=reply,
                                                    reply_markup=progress_markup(key))
            except Exception:
                card['state'] = 'ready'
                save(key, card)
                await query.message.answer('Не удалось ответить на исходное аудио. Проверьте, что сообщение доступно, и повторите /v2t.')
                return
            task = asyncio.current_task()
            if task is not None:
                active_tasks[key] = task
            try:
                with tempfile.TemporaryDirectory(prefix='processing-', dir=root) as directory:
                    is_video = card.get('source_kind') == 'video'
                    source = Path(directory) / ('recording.mp4' if is_video else 'recording.audio')
                    await bot.download(card['file_id'], destination=source, timeout=600)
                    max_size = MAX_SOURCE_BYTES
                    if not 0 < source.stat().st_size <= max_size:
                        raise ModalRequestError('Файл пустой или превышает допустимый размер.')
                    duration = await audio_duration(source)
                    if duration > MAX_DURATION:
                        raise ModalRequestError('Доступны записи до 90 минут.')
                    audio_source = source
                    if duration <= CHUNK_DURATION and (is_video or source.stat().st_size > MAX_BYTES):
                        await status.edit_text('2/4. Подготавливаю звуковую дорожку…',
                                               reply_markup=progress_markup(key))
                        audio_source = Path(directory) / 'recording.mp3'
                        await extract_video_audio(source, audio_source)
                    else:
                        await status.edit_text('2/4. Подготавливаю аудиофайл…',
                                               reply_markup=progress_markup(key))
                    started = time.monotonic()
                    progress_state: dict[str, float | int | None] = {
                        'percent': 0, 'processed_seconds': 0.0, 'remaining_seconds': None}
                    progress_edit_lock = asyncio.Lock()
                    await status.edit_text(
                        '3/4. ИИ-модель Whisper large-v3-turbo распознаёт речь…\n'
                        f'{progress_bar(0)}\nОбработано: 00:00 / {format_time(duration)}\n'
                        'Прошло: 0:00\nОставшееся время уточняется…',
                        reply_markup=progress_markup(key))
                    last_update = 0.0

                    async def render_progress() -> None:
                        percent = max(0, min(99, int(progress_state['percent'] or 0)))
                        processed = progress_state['processed_seconds']
                        processed = processed if isinstance(processed, (int, float)) else duration * percent / 100
                        remaining = progress_state['remaining_seconds']
                        if isinstance(remaining, (int, float)) and 0 <= remaining < 86400:
                            seconds = max(1, int(remaining))
                            estimate = f'Осталось примерно: {seconds // 60:02d}:{seconds % 60:02d}'
                        else:
                            estimate = 'Оставшееся время уточняется…'
                        elapsed = max(0, int(time.monotonic() - started))
                        async with progress_edit_lock:
                            await status.edit_text(
                                '3/4. ИИ-модель Whisper large-v3-turbo распознаёт речь\n'
                                f'{progress_bar(percent)}\n'
                                f'Обработано: {format_time(min(processed, duration))} / {format_time(duration)}\n'
                                f'Прошло: {elapsed // 60}:{elapsed % 60:02d}\n{estimate}',
                                reply_markup=progress_markup(key))

                    async def progress(event: dict) -> None:
                        nonlocal last_update
                        now = time.monotonic()
                        progress_state['percent'] = max(0, min(99, int(event.get('percent', 0))))
                        processed = event.get('processed_seconds')
                        if isinstance(processed, (int, float)) and processed >= 0:
                            progress_state['processed_seconds'] = processed
                        else:
                            progress_state['processed_seconds'] = duration * int(progress_state['percent']) / 100
                        remaining = event.get('remaining_seconds')
                        progress_state['remaining_seconds'] = (
                            remaining if isinstance(remaining, (int, float)) and 0 <= remaining < 86400 else None)
                        if last_update and now - last_update < 5:
                            return
                        last_update = now
                        try:
                            await render_progress()
                        except Exception as error:
                            log.warning('Could not update transcription progress: %s', type(error).__name__)

                    async def progress_heartbeat() -> None:
                        while True:
                            await asyncio.sleep(5)
                            try:
                                await render_progress()
                            except Exception as error:
                                log.warning('Could not refresh transcription progress: %s', type(error).__name__)

                    heartbeat = asyncio.create_task(progress_heartbeat())
                    transcripts: list[str] = []
                    subtitles: list[tuple[float, float, str]] = []
                    detected_language = card['language']
                    try:
                        for offset in range(0, max(1, duration), CHUNK_DURATION):
                            chunk_duration = min(CHUNK_DURATION, duration - offset)
                            chunk_source = audio_source
                            if duration > CHUNK_DURATION:
                                chunk_source = Path(directory) / f'chunk-{offset}.mp3'
                                await extract_video_audio(source, chunk_source, offset=offset,
                                                          length=CHUNK_DURATION)

                            async def chunk_progress(event: dict) -> None:
                                processed = event.get('processed_seconds')
                                if not isinstance(processed, (int, float)):
                                    processed = chunk_duration * event.get('percent', 0) / 100
                                overall = offset + max(0, min(chunk_duration, processed))
                                eta = ((time.monotonic() - started) * (duration - overall) / overall
                                       if overall and processed > 0 else None)
                                await progress({'percent': int(100 * overall / max(1, duration)),
                                                'processed_seconds': overall, 'remaining_seconds': eta})

                            payload = await upload_audio(
                                chunk_source, url, token,
                                fields={'language': card['language'], 'stream': 'true'},
                                max_bytes=8 * 1024**2, timeout=720,
                                on_event=chunk_progress if duration > CHUNK_DURATION else progress)
                            result = json.loads(payload)
                            if not isinstance(result.get('text'), str):
                                raise ModalRequestError('Modal вернул некорректный результат.')
                            subtitles.extend(timed_segments(result, offset))
                            transcript = transcript_with_timestamps(result, offset)
                            if transcript.strip():
                                if not transcripts:
                                    detected_language = result.get('language') or detected_language
                                transcripts.append(transcript)
                            if chunk_source != audio_source:
                                chunk_source.unlink()
                    finally:
                        heartbeat.cancel()
                        await asyncio.gather(heartbeat, return_exceptions=True)
                    await status.edit_text(f'4/4. Готово\n{progress_bar(100)}\nГотовлю текст и субтитры SRT…',
                                           reply_markup=None)
                    text = '\n'.join(transcripts)
                    if not text.strip():
                        await status.edit_text('Речь не обнаружена. Попробуйте другой язык или запись.')
                    else:
                        language = LANGUAGES.get(detected_language, detected_language)
                        # 1900 code points fit within 3800 UTF-16 units even with emoji.
                        remaining = f'Язык: {language}\n\n{text}'
                        first = True
                        while remaining:
                            end = len(remaining)
                            if end > 1900:
                                end = remaining.rfind('\n', 0, 1901) + 1 or 1900
                            chunk, remaining = remaining[:end], remaining[end:]
                            if first:
                                await status.edit_text(html.escape(chunk), parse_mode="HTML")
                                first = False
                            else:
                                await query.message.answer(html.escape(chunk), parse_mode="HTML",
                                                           reply_parameters=reply)
                        if subtitles:
                            await query.message.answer_document(
                                BufferedInputFile(subtitle_file(subtitles).encode('utf-8'),
                                                  filename=transcript_filename(card['title'])),
                                caption='Субтитры SRT', reply_parameters=reply)
                card['state'] = 'done'
            except asyncio.CancelledError:
                card['state'] = 'ready'
                await status.edit_text('Распознавание отменено. Можно запустить снова.',
                                       reply_markup=card_markup(key, card['language'],
                                                                private=query.message.chat.type == 'private'))
            except (ModalRequestError, VocalTestError) as error:
                card['state'] = 'failed'
                await status.edit_text(str(error), parse_mode=None)
            except asyncio.TimeoutError:
                card['state'] = 'failed'
                await status.edit_text('Время ожидания Modal истекло. Попробуйте более короткую запись.')
            except Exception as error:
                card['state'] = 'failed'
                log.error('Audio transcription failed: %s', type(error).__name__)
                await status.edit_text('Не удалось распознать аудио. Проверьте журнал сервера.')
            finally:
                active_tasks.pop(key, None)
                save(key, card)
    return router
