"""Private admin pilot: recorder audio -> language card -> Modal -> text/WebVTT."""
from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import os
import secrets
import shutil
import tempfile
import time
from pathlib import Path

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramRetryAfter
from aiogram.filters import Command
from aiogram.types import (BufferedInputFile, CallbackQuery, FSInputFile, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message, ReplyParameters)

from .modal_http import ModalRequestError, upload_audio
from .modal_summary import summarize
from .modal_vocals import (AUDIO_EXTENSIONS, audio_duration, VocalTestError,
                           separate_with_status, unpack_transcription_vocals,
                           cache_vocals, cached_vocals)

LANGUAGES = {'ru-gigaam': 'Русский · GigaAM', 'ru-quality': 'Русский · Large v3',
             'ru': 'Русский · Turbo', 'en': 'Английский', 'tt': 'Татарский', 'auto': 'Автоопределение'}
RUSSIAN_MODELS = {
    'ru-gigaam': ('MODAL_TRANSCRIBE_GIGAAM_URL', 'GigaAM v3 E2E-RNN-T'),
    'ru-quality': ('MODAL_TRANSCRIBE_RU_URL', 'Whisper large-v3'),
}
MAX_BYTES = 50 * 1024**2
MAX_DURATION = 90 * 60
CHUNK_DURATION = 15 * 60
MAX_VOCAL_DURATION = 60 * 60
VOCAL_CHUNK_DURATION = 150
MAX_SOURCE_BYTES = 500 * 1024**2
VIDEO_EXTENSIONS = {'.mp4', '.m4v', '.mov', '.mkv', '.webm', '.avi'}
TTL = 7200
log = logging.getLogger(__name__)


async def retry_telegram(operation, *args, **kwargs):
    while True:
        try:
            return await operation(*args, **kwargs)
        except TelegramRetryAfter as error:
            await asyncio.sleep(error.retry_after + 0.5)


def default_language() -> str:
    return next((code for code, (setting, _) in RUSSIAN_MODELS.items() if os.environ.get(setting)), 'ru')


def transcription_model(language: str) -> tuple[str, str, str]:
    setting, label = RUSSIAN_MODELS.get(language, ('MODAL_TRANSCRIBE_URL', 'Whisper large-v3-turbo'))
    return setting, label, 'ru' if language in RUSSIAN_MODELS else language


def is_vocal_stem(*names: str | None) -> bool:
    """Recognize the bot's own vocal labels and download filenames."""
    for name in names:
        if not name:
            continue
        basename = str(name).replace('\\', '/').rsplit('/', 1)[-1].strip()
        if (re.match(r'^\[(?:vocal|vocals|вокал)\]', basename, re.IGNORECASE)
                or re.search(r'[-_]vocals\.(?:mp3|m4a|wav|flac|ogg|opus)$', basename, re.IGNORECASE)):
            return True
    return False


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


def is_video_attachment(message: Message) -> bool:
    document = message.document
    return bool(message.video or (document and (
        Path(document.file_name or '').suffix.lower() in VIDEO_EXTENSIONS
        or (document.mime_type or '').startswith('video/'))))


async def extract_video_audio(source: Path, target: Path, *,
                              offset: int = 0, length: int | None = None,
                              for_separation: bool = False) -> None:
    seek = ['-ss', str(offset)] if offset else []
    limit = ['-t', str(length)] if length is not None else []
    process = await asyncio.create_subprocess_exec(
        'ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin', '-y', *seek, '-i', str(source), *limit,
        '-vn', '-ac', '2' if for_separation else '1',
        '-ar', '44100' if for_separation else '16000', '-threads', '1', '-c:a', 'libmp3lame',
        '-b:a', '192k' if for_separation else '64k', str(target),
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
                     for code, label in LANGUAGES.items()
                     if code not in RUSSIAN_MODELS or os.environ.get(RUSSIAN_MODELS[code][0])])
    if private or choosing:
        back = 'menu:home' if private else f'a2t:back:{key}'
        rows.append([InlineKeyboardButton(text='← Назад', callback_data=back)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def progress_markup(key: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text='Отменить', callback_data=f'a2t:cancel:{key}')]])


def result_markup(key: str, *, video_subtitles: bool) -> InlineKeyboardMarkup | None:
    rows = []
    if os.environ.get('MODAL_SUMMARY_URL'):
        rows.append([InlineKeyboardButton(text='📝 Сделать саммари', callback_data=f'a2t:summary:{key}')])
    if video_subtitles:
        rows.append([InlineKeyboardButton(text='Вставить субтитры в видео', callback_data=f'a2t:burn:{key}')])
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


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
        return f'{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}.{milliseconds:03d}'

    return 'WEBVTT\n\n' + ''.join(
        f'{index}\n{timecode(start)} --> {timecode(end)}\n{html.escape(" ".join(text.split()), quote=False)}\n\n'
        for index, (start, end, text) in enumerate(segments, 1)
    )


def recover_subtitles(text: str) -> str:
    """Reconstruct legacy subtitles when only the rounded start times survived."""
    starts = []
    for line in text.splitlines():
        match = re.match(r'^(\d{2}:\d{2}(?::\d{2})?) - (.+)$', line)
        if match:
            parts = [int(value) for value in match[1].split(':')]
            seconds = sum(value * 60**index for index, value in enumerate(reversed(parts)))
            starts.append((seconds, match[2]))
        elif starts:
            starts[-1] = (starts[-1][0], starts[-1][1] + ' ' + line)
    segments = [(start, max(start + 0.001, starts[index + 1][0]) if index + 1 < len(starts)
                 else start + 3, text) for index, (start, text) in enumerate(starts)]
    return subtitle_file(segments) if segments else ''


def transcript_filename(title: str) -> str:
    name = str(title).replace('\\', '/').rsplit('/', 1)[-1]
    if Path(name).suffix.lower() in AUDIO_EXTENSIONS | VIDEO_EXTENSIONS:
        name = Path(name).stem
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', name).strip('. ')
    while len(name.encode('utf-8')) > 200:
        name = name[:-1]
    return (name or 'audio') + '_transcript.vtt'


async def burn_subtitles(source: Path, target: Path, max_bytes: int) -> None:
    # Fixed local filename keeps subtitle filter arguments independent of user input.
    process = await asyncio.create_subprocess_exec(
        'ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin', '-i', source.name,
        '-map', '0:v:0', '-map', '0:a:0?', '-vf', 'subtitles=subtitles.vtt',
        '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '23', '-pix_fmt', 'yuv420p',
        '-threads', '2', '-filter_threads', '2', '-c:a', 'aac', '-b:a', '128k',
        '-movflags', '+faststart', '-fs', str(max_bytes), target.name,
        cwd=source.parent, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    try:
        await asyncio.wait_for(process.wait(), timeout=3600)
    except BaseException:
        if process.returncode is None:
            process.kill()
            await process.wait()
        raise
    if process.returncode or not target.is_file() or not target.stat().st_size:
        raise ModalRequestError('FFmpeg не смог вставить субтитры в это видео.')
    if target.stat().st_size >= max_bytes or abs(await audio_duration(source) - await audio_duration(target)) > 1:
        raise ModalRequestError('Видео с субтитрами превысило лимит отправки.')


def create_router(owner_id: int, data_dir: Path, *,
                  active_work: dict[str, str] | None = None) -> Router:
    router = Router(name='admin_modal_transcription')
    pending: dict[int, float] = {}
    active_tasks: dict[str, asyncio.Task] = {}
    active = active_work if active_work is not None else {}
    lock = asyncio.Lock()
    summary_lock = asyncio.Lock()
    subtitle_lock = asyncio.Lock()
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

    def cached_transcription(card: dict) -> dict | None:
        legacy = None
        for path in sorted(root.glob('*.json'), key=lambda item: item.stat().st_mtime, reverse=True):
            try:
                cached = load(path.stem)
            except ModalRequestError:
                continue
            same_file = (cached.get('file_id') == card['file_id'] or
                         (card.get('file_unique_id') and cached.get('file_unique_id') == card['file_unique_id']))
            if (same_file and cached.get('chat_id') == card.get('chat_id')
                    and cached.get('language') == card.get('language')
                    and all(bool(cached.get(field)) == bool(card.get(field)) for field in ('music', 'vocal'))
                    and cached.get('source_kind') == card.get('source_kind')
                    and cached.get('state') in {'done', 'failed', 'ready'}
                    and cached.get('transcript')):
                if cached.get('vtt') and not cached.get('approximate_vtt'):
                    return cached
                if legacy is None:
                    legacy = cached
        return legacy

    async def deliver_transcription(message, status, card, key, *, cached=False):
        reply = ReplyParameters(message_id=card['source_message_id'])
        vtt = card.get('vtt', '')
        buttons = result_markup(key, video_subtitles=bool(card.get('source_kind') == 'video' and vtt))
        if vtt:
            caption = 'Субтитры WebVTT'
            if card.get('approximate_vtt'):
                caption += ' · восстановлены из текста, границы реплик приблизительные'
            await retry_telegram(message.answer_document,
                                 BufferedInputFile(vtt.encode('utf-8'), filename=transcript_filename(card['title'])),
                                 caption=caption, reply_parameters=reply, reply_markup=buttons)
        language = card.get('detected_language') or transcription_model(card['language'])[2]
        language = 'Русский' if language == 'ru' else LANGUAGES.get(language, language)
        _, model, _ = transcription_model(card['language'])
        header = 'Использована сохранённая расшифровка\n' if cached else ''
        remaining = f'{header}Язык: {language}\nМодель: {model}\n\n{card["transcript"]}'
        first = True
        while remaining:
            end = len(remaining)
            if end > 1900:
                end = remaining.rfind('\n', 0, 1901) + 1 or 1900
            chunk, remaining = remaining[:end], remaining[end:]
            if first:
                await retry_telegram(status.edit_text, html.escape(chunk), parse_mode="HTML")
                first = False
            else:
                await retry_telegram(message.answer, html.escape(chunk), parse_mode="HTML", reply_parameters=reply)
        if buttons:
            await retry_telegram(status.edit_reply_markup, reply_markup=buttons)

    async def show_card(message: Message, *, music: bool = False) -> None:
        source = message if attachment(message) else message.reply_to_message
        item = attachment(source)
        if item is None:
            pending[message.chat.id] = time.time() + 600
            await message.answer('Пришлите видео, аудиофайл или голосовое сообщение. Также можно добавить '
                                 '/v2t в подпись к файлу либо ответить этой командой на запись.')
            return
        is_video = is_video_attachment(source)
        max_size = MAX_SOURCE_BYTES
        if not item.file_size or not 0 < item.file_size <= max_size:
            await message.answer('Пришлите непустой файл до 500 МБ и длительностью до 90 минут.')
            return
        vocal = is_vocal_stem(getattr(item, 'title', None), getattr(item, 'file_name', None))
        caption = (getattr(source, 'caption', None) or '').strip().splitlines()
        fallback_title = (caption[0] if is_video and caption else 'Видео' if is_video else 'Запись диктофона')
        await show_source_card(message, item.file_id,
                               str(getattr(item, 'file_name', None) or getattr(item, 'title', None)
                                   or fallback_title)[:120],
                               getattr(source, 'message_id', None),
                               'video' if is_video else 'voice' if getattr(source, 'voice', None)
                               else 'audio' if getattr(source, 'audio', None) else 'document',
                               music=bool(music or getattr(getattr(source, 'audio', None), 'performer', None)),
                               vocal=vocal, file_unique_id=getattr(item, 'file_unique_id', None))

    async def show_source_card(message: Message, file_id: str, title: str,
                               source_message_id: int | None, source_kind: str = 'audio', *,
                               music: bool = False, vocal: bool = False, file_unique_id: str | None = None) -> None:
        if type(source_message_id) is not int or source_message_id <= 0:
            raise ModalRequestError('Ответьте командой /v2t на исходное аудио, чтобы связать тайминги с записью.')
        pending.pop(message.chat.id, None)
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        for path in root.glob('*.json'):
            if path.stat().st_mtime < time.time() - TTL:
                path.unlink(missing_ok=True)
        key = secrets.token_hex(16)
        vocal = vocal or is_vocal_stem(title)
        language = default_language()
        save(key, {'file_id': file_id, 'file_unique_id': file_unique_id, 'title': title, 'language': language,
                   'expires_at': time.time() + TTL, 'state': 'ready',
                   'source_message_id': source_message_id, 'source_kind': source_kind,
                   'chat_id': message.chat.id, 'music': music and not vocal, 'vocal': vocal})
        label = 'Видео' if source_kind == 'video' else 'Аудио'
        _, model, _ = transcription_model(language)
        processing = f'BS-RoFormer → {model}' if music and not vocal else model
        await message.answer(f'{label}: {title}\nРаспознавание текста · до 90 минут\nОбработка: {processing}',
                             parse_mode=None, reply_markup=card_markup(key, language, private=message.chat.type == 'private'),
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

    @router.message(F.chat.type == 'private', F.from_user.id == owner_id, is_video_attachment)
    async def uploaded_video(message: Message) -> None:
        if allowed(message, message.from_user.id if message.from_user else None):
            await show_card(message)

    async def send_summary(message: Message, card: dict, url: str, token: str) -> None:
        async with summary_lock:
            active['summary'] = f"саммари ({card['title'][:60]})"
            status = await message.answer('Готовлю саммари с помощью Qwen3-8B…',
                reply_parameters=ReplyParameters(message_id=card['source_message_id']))
            async def update(message: str) -> None:
                try:
                    await status.edit_text('Qwen3-8B · ' + message)
                except Exception:
                    pass
            try:
                result = await summarize(card['transcript'], url, token, update)
                pieces = [result[i:i + 1900] for i in range(0, len(result), 1900)]
                await status.edit_text('📝 Саммари · Qwen3-8B\n\n' + pieces[0], parse_mode=None)
                for piece in pieces[1:]:
                    await message.answer(piece, parse_mode=None,
                        reply_parameters=ReplyParameters(message_id=card['source_message_id']))
            except (ModalRequestError, asyncio.TimeoutError):
                await status.edit_text('Не удалось создать саммари. Попробуйте позже.')
            except Exception as error:
                log.warning('Summary failed: %s', type(error).__name__)
                await status.edit_text('Не удалось создать саммари. Проверьте журнал сервера.')
            finally:
                active.pop('summary', None)

    @router.message(Command('summary'))
    async def summary_command(message: Message) -> None:
        if not allowed(message, message.from_user.id if message.from_user else None):
            return
        reply = message.reply_to_message
        if not reply:
            await message.answer('Ответьте командой /summary на исходное аудио или видео.')
            return
        url = os.environ.get('MODAL_SUMMARY_URL', '')
        token = os.environ.get('MODAL_TRANSCRIBE_TOKEN', '')
        if not url or not token:
            await message.answer('Саммари ещё не настроено на сервере.')
            return
        if summary_lock.locked():
            await message.answer('Дождитесь завершения предыдущего саммари.')
            return
        for path in sorted(root.glob('*.json'), key=lambda path: path.stat().st_mtime, reverse=True):
            try:
                card = load(path.stem)
            except ModalRequestError:
                continue
            if (card.get('chat_id', owner_id) == message.chat.id and card.get('state') in {'done', 'failed'}
                    and card.get('source_message_id') == reply.message_id and card.get('transcript')):
                await send_summary(message, card, url, token)
                return
        await message.answer('Сохранённая расшифровка недоступна. Запустите распознавание через /v2t.')

    @router.message(Command('vtt'))
    async def vtt_command(message: Message) -> None:
        if not allowed(message, message.from_user.id if message.from_user else None):
            return
        reply = message.reply_to_message
        if not reply:
            await message.answer('Ответьте командой /vtt на исходное аудио или видео.')
            return
        match = None
        for path in sorted(root.glob('*.json'), key=lambda item: item.stat().st_mtime, reverse=True):
            try:
                card = load(path.stem)
            except ModalRequestError:
                continue
            if (card.get('chat_id') == message.chat.id and card.get('source_message_id') == reply.message_id
                    and card.get('state') in {'done', 'failed', 'ready'} and card.get('transcript')):
                if match is None or (card.get('vtt') and not card.get('approximate_vtt')):
                    match = (path.stem, card)
                if card.get('vtt') and not card.get('approximate_vtt'):
                    break
        if match is None:
            await message.answer('Сохранённая расшифровка недоступна.')
            return
        key, card = match
        vtt = card.get('vtt') or recover_subtitles(card['transcript'])
        if not vtt:
            await message.answer('В сохранённой расшифровке отсутствуют таймкоды.')
            return
        approximate = card.get('approximate_vtt') or not card.get('vtt')
        card.update(vtt=vtt, approximate_vtt=bool(approximate), expires_at=time.time() + TTL)
        save(key, card)
        caption = 'Субтитры WebVTT'
        if approximate:
            caption += ' · восстановлены из текста, границы реплик приблизительные'
        await retry_telegram(message.answer_document,
                             BufferedInputFile(vtt.encode('utf-8'), filename=transcript_filename(card['title'])),
                             caption=caption, reply_parameters=ReplyParameters(message_id=reply.message_id),
                             reply_markup=result_markup(key, video_subtitles=card.get('source_kind') == 'video'))

    @router.callback_query(F.data.startswith('a2t:'))
    async def callback(query: CallbackQuery, bot: Bot) -> None:
        if not query.message or not allowed(query.message, query.from_user.id):
            await query.answer('Доступно только администратору.', show_alert=True)
            return
        if query.data == 'a2t:open':
            await query.answer()
            await show_card(query.message, music=bool(query.message.audio or
                (query.message.reply_to_message and query.message.reply_to_message.audio)))
            return
        try:
            _, action, key = (query.data or '').split(':')
            if action == 'cancel':
                if load(key).get('chat_id', owner_id) != query.message.chat.id:
                    raise ModalRequestError('Карточка доступна только в исходном чате.')
                task = active_tasks.get(key)
                if task is None or task.done():
                    await query.answer('Обработка уже завершена.')
                    return
                await query.answer('Отменяю обработку…')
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
                                       source.get('source_kind', 'audio'), music=True)
                return
            card = load(key)
            if card.get('chat_id', owner_id) != query.message.chat.id:
                raise ModalRequestError('Карточка доступна только в исходном чате.')
            if action == 'burn':
                if card.get('state') != 'done' or card.get('source_kind') != 'video' or not card.get('vtt'):
                    raise ModalRequestError('Для вставки субтитров сначала распознайте исходное видео.')
                if subtitle_lock.locked():
                    raise ModalRequestError('Дождитесь завершения предыдущей обработки видео.')
                if (data_dir / 'maintenance').exists():
                    raise ModalRequestError('Идут технические работы. Попробуйте позже.')
                async with subtitle_lock:
                    await query.answer()
                    reply = ReplyParameters(message_id=card['source_message_id'])
                    status = await query.message.answer('Загружаю исходное видео…', reply_parameters=reply,
                                                        reply_markup=progress_markup(key))
                    active_tasks[key] = asyncio.current_task()
                    active['subtitles'] = f"субтитры ({card['title'][:60]})"
                    try:
                        with tempfile.TemporaryDirectory(prefix='processing-', dir=root) as directory:
                            folder = Path(directory)
                            min_free = 1024**3
                            if shutil.disk_usage(folder).free < MAX_SOURCE_BYTES + min_free:
                                raise ModalRequestError('На сервере недостаточно места для видео с субтитрами.')
                            source, target = folder / 'source.mp4', folder / 'subtitled.mp4'
                            await bot.download(card['file_id'], destination=source, timeout=600)
                            (folder / 'subtitles.vtt').write_text(card['vtt'], encoding='utf-8')
                            upload_limit = MAX_SOURCE_BYTES if os.environ.get('LOCAL_API_URL') else 49_000_000
                            max_bytes = min(upload_limit, shutil.disk_usage(folder).free - min_free)
                            if max_bytes <= 0:
                                raise ModalRequestError('На сервере недостаточно места для видео с субтитрами.')
                            await status.edit_text('Вставляю субтитры в видео…', reply_markup=progress_markup(key))
                            await burn_subtitles(source, target, max_bytes)
                            await status.edit_text('Отправляю видео с субтитрами…', reply_markup=progress_markup(key))
                            filename = transcript_filename(card['title']).removesuffix('_transcript.vtt') + '_subtitled.mp4'
                            await bot.send_video(query.message.chat.id, FSInputFile(target, filename=filename),
                                                 supports_streaming=True, reply_parameters=reply, request_timeout=1800)
                        await status.edit_text('Видео с субтитрами готово.', reply_markup=None)
                    except asyncio.CancelledError:
                        await status.edit_text('Обработка видео отменена.', reply_markup=None)
                    except (ModalRequestError, VocalTestError) as error:
                        await status.edit_text(str(error), parse_mode=None, reply_markup=None)
                    except Exception as error:
                        log.warning('Subtitle rendering failed: %s', type(error).__name__)
                        await status.edit_text('Не удалось подготовить или отправить видео с субтитрами.',
                                               reply_markup=None)
                    finally:
                        active.pop('subtitles', None)
                        active_tasks.pop(key, None)
                return
            if action == 'summary':
                if card.get('state') not in {'done', 'failed'} or not card.get('transcript'):
                    raise ModalRequestError('Расшифровка ещё недоступна.')
                url = os.environ.get('MODAL_SUMMARY_URL', '')
                token = os.environ.get('MODAL_TRANSCRIBE_TOKEN', '')
                if not url or not token:
                    raise ModalRequestError('Саммари ещё не настроено на сервере.')
                if summary_lock.locked():
                    raise ModalRequestError('Дождитесь завершения предыдущего саммари.')
                await query.answer()
                await send_summary(query.message, card, url, token)
                return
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
            url_key, model_label, request_language = transcription_model(card['language'])
            url, token = os.environ.get(url_key, ''), os.environ.get('MODAL_TRANSCRIBE_TOKEN', '')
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
            cached = cached_transcription(card)
            card['state'] = 'running'
            save(key, card)
            reply = ReplyParameters(message_id=card['source_message_id'])
            try:
                steps = 4 if card.get('music') and not card.get('vocal') else 3
                initial = ('Нашёл сохранённую расшифровку. Готовлю файлы…' if cached
                           else f'1/{steps}. Готовлю данные для распознавания…')
                status = await retry_telegram(query.message.answer, initial, reply_parameters=reply,
                                              reply_markup=progress_markup(key))
            except Exception:
                card['state'] = 'ready'
                save(key, card)
                await query.message.answer('Не удалось ответить на исходное аудио. Проверьте, что сообщение доступно, и повторите /v2t.')
                return
            task = asyncio.current_task()
            if task is not None:
                active_tasks[key] = task
            active['transcription'] = f"распознавание ({card['title'][:60]})"
            try:
                if cached:
                    card['transcript'] = cached['transcript']
                    card['detected_language'] = cached.get('detected_language')
                    card['vtt'] = cached.get('vtt') or recover_subtitles(cached['transcript'])
                    card['approximate_vtt'] = bool(card['vtt'] and
                                                   (cached.get('approximate_vtt') or not cached.get('vtt')))
                    save(key, card)
                    await deliver_transcription(query.message, status, card, key, cached=True)
                    card['state'] = 'done'
                    return
                with tempfile.TemporaryDirectory(prefix='processing-', dir=root) as directory:
                    is_video = card.get('source_kind') == 'video'
                    suffix = Path(card['title']).suffix.lower()
                    if suffix not in AUDIO_EXTENSIONS | VIDEO_EXTENSIONS:
                        suffix = '.mp4' if is_video else '.mp3' if card.get('music') else '.audio'
                    source = Path(directory) / ('recording' + suffix)
                    await bot.download(card['file_id'], destination=source, timeout=600)
                    max_size = MAX_SOURCE_BYTES
                    if not 0 < source.stat().st_size <= max_size:
                        raise ModalRequestError('Файл пустой или превышает допустимый размер.')
                    duration = await audio_duration(source)
                    if duration > MAX_DURATION:
                        raise ModalRequestError('Доступны записи до 90 минут.')
                    audio_source = source
                    chunk_size = CHUNK_DURATION
                    vocal_parts: dict[int, Path] = {}
                    cached = None
                    if not card.get('vocal') and not is_vocal_stem(card.get('title')):
                        cached = await cached_vocals(data_dir, card['file_id'], duration)
                    if cached:
                        audio_source = cached
                        await status.edit_text('Использую ранее выделенный вокал. Передаю в Whisper…',
                                               reply_markup=progress_markup(key))
                    elif card.get('music') and not card.get('vocal') and not is_vocal_stem(card.get('title')):
                        if duration > MAX_VOCAL_DURATION:
                            raise ModalRequestError('Для выделения вокала пришлите запись длительностью до 1 часа.')
                        vocal_url = os.environ.get('MODAL_VOCAL_URL', '')
                        vocal_token = os.environ.get('MODAL_VOCAL_TOKEN', '')
                        if not vocal_url or not vocal_token:
                            raise ModalRequestError('Разделение вокала ещё не настроено на сервере.')
                        chunk_size = VOCAL_CHUNK_DURATION
                        offsets = range(0, max(1, duration), chunk_size)
                        for index, offset in enumerate(offsets, start=1):
                            part_duration = min(chunk_size, duration - offset)
                            part_dir = Path(directory) / f'vocals-{offset}'
                            part_dir.mkdir()
                            part_source = source
                            if len(offsets) > 1 or source.stat().st_size > MAX_BYTES:
                                part_source = part_dir / 'input.mp3'
                                await extract_video_audio(source, part_source, offset=offset,
                                                          length=chunk_size, for_separation=True)
                            payload = await separate_with_status(
                                part_source, vocal_url, vocal_token, status, part_duration, transcription=True,
                                reply_markup=progress_markup(key),
                                part=(index, len(offsets)) if len(offsets) > 1 else None)
                            vocal_parts[offset] = unpack_transcription_vocals(payload, part_dir)
                            if part_source != source:
                                part_source.unlink()
                        if len(offsets) == 1:
                            cache_vocals(data_dir, card['file_id'], vocal_parts[0])
                        await status.edit_text('3/4. Передаю вокал в Whisper…',
                                               reply_markup=progress_markup(key))
                    elif duration <= CHUNK_DURATION and (is_video or source.stat().st_size > MAX_BYTES):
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
                        f'3/4. ИИ-модель {model_label} распознаёт речь…\n'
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
                                f'3/4. ИИ-модель {model_label} распознаёт речь\n'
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
                    detected_language = request_language
                    try:
                        for offset in range(0, max(1, duration), chunk_size):
                            chunk_duration = min(chunk_size, duration - offset)
                            chunk_source = vocal_parts.get(offset, audio_source)
                            if not vocal_parts and duration > chunk_size:
                                chunk_source = Path(directory) / f'chunk-{offset}.mp3'
                                await extract_video_audio(audio_source, chunk_source, offset=offset,
                                                          length=chunk_size)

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
                                fields={'language': request_language, 'stream': 'true'},
                                max_bytes=8 * 1024**2, timeout=720,
                                on_event=chunk_progress if duration > chunk_size else progress)
                            result = json.loads(payload)
                            if not isinstance(result.get('text'), str):
                                raise ModalRequestError('Modal вернул некорректный результат.')
                            if card['language'] == 'ru-gigaam' and duration > chunk_size:
                                await chunk_progress({'processed_seconds': chunk_duration})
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
                    text = '\n'.join(transcripts)
                    if not text.strip():
                        await retry_telegram(status.edit_text, 'Речь не обнаружена. Попробуйте другой язык или запись.',
                                             reply_markup=None)
                    else:
                        card['transcript'] = text
                        card['detected_language'] = detected_language
                        card['vtt'] = subtitle_file(subtitles) if subtitles else ''
                        save(key, card)
                        await deliver_transcription(query.message, status, card, key)
                card['state'] = 'done'
            except asyncio.CancelledError:
                card['state'] = 'done' if card.get('transcript') else 'ready'
                await retry_telegram(status.edit_text, 'Обработка отменена. Можно запустить снова.',
                                     reply_markup=card_markup(key, card['language'],
                                                              private=query.message.chat.type == 'private'))
            except (ModalRequestError, VocalTestError) as error:
                card['state'] = 'failed'
                await status.edit_text(str(error), parse_mode=None)
            except asyncio.TimeoutError:
                card['state'] = 'failed'
                await status.edit_text('Время ожидания Modal истекло. Попробуйте более короткую запись.')
            except Exception as error:
                card['state'] = 'done' if card.get('transcript') else 'failed'
                log.error('Audio transcription failed: %s', type(error).__name__)
                message = ('Расшифровка сохранена. Повторите /v2t для получения результата.'
                           if card.get('transcript') else 'Не удалось распознать аудио. Проверьте журнал сервера.')
                await retry_telegram(status.edit_text, message)
            finally:
                active.pop('transcription', None)
                active_tasks.pop(key, None)
                card['expires_at'] = time.time() + TTL
                save(key, card)
    return router
