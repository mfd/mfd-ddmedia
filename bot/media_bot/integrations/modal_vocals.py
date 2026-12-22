"""Owner-only /vocaltest: a short audio attachment -> two MP3 stems via Modal."""
from __future__ import annotations

import asyncio
import base64
import binascii
import io
import html
import hashlib
import re
import json
import secrets
import shutil
import time
import logging
import os
import tempfile
import zipfile
from pathlib import Path

import mutagen
from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.types import (CallbackQuery, FSInputFile, InputMediaAudio, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message, WebAppInfo)

from ..media.filenames import audio_stem
from ..media.tags import write_audio_tags
from .modal_http import upload_audio, ModalRequestError

MAX_INPUT_BYTES = 20 * 1024**2
MAX_ZIP_BYTES = 64 * 1024**2
MAX_STEM_BYTES = 32 * 1024**2
TEST_SECONDS = 60
MAX_TRACK_SECONDS = 600
RESULT_TTL = 7200
STEM_PREFIXES = {'original': '[orig]-', 'vocals': '[vocal]-', 'instrumental': '[inst]-'}
DETAILS = {
    'vocal-detail': ('vocals', 'MODAL_VOCAL_DETAILS_URL', 'MelBand RoFormer Karaoke',
                     {'lead': 'Основной вокал', 'backing': 'Бэк-вокал'}),
    'inst-detail': ('instrumental', 'MODAL_INSTRUMENT_DETAILS_URL', 'Demucs htdemucs_6s',
                    {'drums': 'Ударные', 'bass': 'Бас', 'guitar': 'Гитара',
                     'piano': 'Клавишные', 'other': 'Другие инструменты'}),
}
AUDIO_EXTENSIONS = {'.mp3', '.m4a', '.wav', '.flac', '.ogg', '.opus', '.aac', '.aiff'}
log = logging.getLogger(__name__)


def cache_vocals(data_dir: Path, file_id: str, vocals: Path) -> None:
    """Cache only full-track vocals, keyed by Telegram's file ID."""
    root = data_dir / 'transcription-vocals'
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    now = time.time()
    for path in root.glob('*.mp3'):
        if path.stat().st_mtime < now - RESULT_TTL:
            path.unlink(missing_ok=True)
    target = root / (hashlib.sha256(file_id.encode()).hexdigest() + '.mp3')
    temporary = target.with_suffix('.tmp')
    shutil.copyfile(vocals, temporary)
    temporary.chmod(0o600)
    os.replace(temporary, target)


async def cached_vocals(data_dir: Path, file_id: str, duration: float) -> Path | None:
    target = data_dir / 'transcription-vocals' / (hashlib.sha256(file_id.encode()).hexdigest() + '.mp3')
    if target.is_file() and target.stat().st_mtime >= time.time() - RESULT_TTL:
        return target
    # Older karaoke runs stored stems with their source card. A preview is
    # eligible only when its original covers the entire requested recording.
    root = data_dir / 'modal-tests'
    for path in root.glob('*.json'):
        if not re.fullmatch(r'[0-9a-f]{32}', path.stem):
            continue
        try:
            card = json.loads(path.read_text())
            if card.get('file_id') != file_id or card.get('expires_at', 0) <= time.time():
                continue
            original, vocals = root / path.stem / 'original.mp3', root / path.stem / 'vocals.mp3'
            if original.is_file() and vocals.is_file() and abs(await audio_duration(original) - duration) <= 1:
                return vocals
        except (OSError, ValueError, VocalTestError):
            continue
    return None


def stem_filename(action: str, card: dict) -> str:
    name = audio_stem(card['title'], card.get('artist', ''))
    suffix = {'original': '', 'vocals': '-vocals', 'instrumental': '-instrumental'}[action]
    return f'{name}{suffix}.mp3'


class VocalTestError(Exception):
    """Safe user-facing error, without request headers or credentials."""


async def prepare_excerpt(source: Path, target: Path, seconds: int = TEST_SECONDS) -> None:
    process = await asyncio.create_subprocess_exec(
        'ffmpeg', '-hide_banner', '-loglevel', 'error', '-y', '-i', str(source),
        '-t', str(seconds), '-vn', '-threads', '1', '-ar', '44100', '-ac', '2',
        '-c:a', 'libmp3lame', '-b:a', '320k', str(target),
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        await asyncio.wait_for(process.wait(), timeout=90)
    except BaseException:
        if process.returncode is None:
            process.kill()
            await process.wait()
        raise
    if process.returncode or not target.exists() or target.stat().st_size == 0:
        raise VocalTestError('Не удалось прочитать аудиофайл. Пришлите MP3, M4A, WAV или FLAC.')


async def separate_excerpt(path: Path, url: str, token: str, on_event=None, *,
                           transcription: bool = False) -> bytes:
    try:
        if on_event is None:
            return await upload_audio(path, url, token, max_bytes=MAX_ZIP_BYTES)
        fields = {'stream': 'true'}
        if transcription:
            fields['transcription'] = 'true'
        payload = await upload_audio(path, url, token, fields=fields,
                                     max_bytes=MAX_ZIP_BYTES * 4 // 3 + 1024**2, on_event=on_event)
        if payload.startswith(b'PK'):
            return payload  # Older worker returns ZIP directly.
        try:
            return base64.b64decode(json.loads(payload)['zip'], validate=True)
        except (KeyError, ValueError, TypeError, binascii.Error) as error:
            raise VocalTestError('Modal вернул некорректный архив.') from error
    except ModalRequestError as error:
        raise VocalTestError(str(error)) from error


def separation_estimate(seconds: int) -> str:
    """Broad estimate based on observed L4 runs, not measured percent progress."""
    lower = max(1, (seconds * 8 // 10 + 59) // 60)
    upper = max(lower, (seconds * 15 // 10 + 30 + 59) // 60)
    return f'{lower}–{upper} мин' if lower != upper else f'около {lower} мин'


async def separate_with_status(path: Path, url: str, token: str, status,
                               duration: int, refresh_seconds: float = 8, *,
                               transcription: bool = False, reply_markup=None,
                               part: tuple[int, int] | None = None) -> bytes:
    started = time.monotonic()
    completed = total = 0
    remaining = None

    async def progress(event: dict) -> None:
        nonlocal completed, total, remaining
        completed = event['completed']
        total = event['total']
        remaining = event.get('remaining_seconds')

    def message() -> str:
        elapsed = int(time.monotonic() - started)
        percent = min(100, 100 * completed // total) if total else 0
        filled = percent // 10
        details = f'Обработано: {completed} / {total} шагов\n' if total else ''
        if total and completed == total:
            estimate = 'Готовлю файлы дорожек…'
        elif remaining is not None:
            seconds = int(remaining)
            estimate = f'Осталось примерно: {seconds // 60:02d}:{seconds % 60:02d}'
        else:
            estimate = f'Оставшееся время уточняется… (обычно {separation_estimate(duration)})'
        stage = ('2/4. Отправил файл на очистку от шума и фоновых звуков\n'
                 'ИИ-модель: BS-RoFormer\n' if transcription else
                 '2/4. ИИ-модель BS-RoFormer разделяет трек\n')
        if part:
            stage += f'Часть {part[0]} из {part[1]}\n'
        return (stage
                +
                f"[{'■' * filled}{'□' * (10 - filled)}] {percent}%\n"
                f'{details}Прошло: {elapsed // 60:02d}:{elapsed % 60:02d}\n{estimate}')

    await status.edit_text(message(), reply_markup=reply_markup)
    task = asyncio.create_task(separate_excerpt(path, url, token, on_event=progress,
                                                transcription=transcription))
    try:
        while not task.done():
            done, _ = await asyncio.wait({task}, timeout=refresh_seconds)
            if done:
                break
            try:
                await status.edit_text(message(), reply_markup=reply_markup)
            except Exception as error:
                log.warning('Could not update separation stage: %s', type(error).__name__)
        return await task
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def unpack_stems(payload: bytes, root: Path) -> tuple[Path, Path]:
    """Extract only the two expected files, rejecting paths and oversized ZIP members."""
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            members = archive.infolist()
            if len(members) != 2 or {item.filename for item in members} != {'vocals.mp3', 'instrumental.mp3'}:
                raise VocalTestError('Modal не вернул две ожидаемые дорожки.')
            for member in members:
                if not 0 < member.file_size <= MAX_STEM_BYTES:
                    raise VocalTestError('Размер дорожки Modal выходит за пределы теста.')
                # Fixed names only; never extract an arbitrary ZIP path.
                (root / member.filename).write_bytes(archive.read(member))
    except (zipfile.BadZipFile, RuntimeError) as error:
        raise VocalTestError('Modal вернул повреждённый архив.') from error
    return root / 'vocals.mp3', root / 'instrumental.mp3'


def unpack_detail_stems(payload: bytes, folder: Path, names: dict[str, str]) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            members = archive.infolist()
            if len(members) != len(names) or {m.filename for m in members} != {
                    name + '.mp3' for name in names}:
                raise VocalTestError('Modal не вернул ожидаемые дорожки.')
            for member in members:
                if not 0 < member.file_size <= MAX_STEM_BYTES:
                    raise VocalTestError('Размер дорожки Modal выходит за пределы лимита.')
                (folder / member.filename).write_bytes(archive.read(member))
    except (zipfile.BadZipFile, RuntimeError) as error:
        raise VocalTestError('Modal вернул повреждённый архив.') from error


def unpack_transcription_vocals(payload: bytes, root: Path) -> Path:
    """Accept only the lossless mono vocal returned for transcription."""
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            members = archive.infolist()
            if (len(members) != 1 or members[0].filename != 'vocals.flac'
                    or not 0 < members[0].file_size <= MAX_STEM_BYTES):
                raise VocalTestError('Modal не вернул ожидаемую FLAC-дорожку вокала.')
            target = root / 'vocals.flac'
            target.write_bytes(archive.read(members[0]))
            return target
    except (zipfile.BadZipFile, RuntimeError) as error:
        raise VocalTestError('Modal вернул повреждённый архив вокала.') from error


def prune_results(root: Path) -> None:
    if not root.exists():
        return
    for path in root.glob('*.json'):
        try:
            expired = json.loads(path.read_text()).get('expires_at', 0) <= time.time()
        except (OSError, ValueError):
            expired = path.stat().st_mtime < time.time() - RESULT_TTL
        if expired and len(path.stem) == 32 and all(c in '0123456789abcdef' for c in path.stem):
            shutil.rmtree(root / path.stem, ignore_errors=True)
            path.unlink(missing_ok=True)


async def cleanup_results(data_dir: Path) -> None:
    while True:
        prune_results(data_dir / 'modal-tests')
        await asyncio.sleep(300)


def audio_attachment(message: Message | None):
    if message is None or message.video or message.video_note:
        return None
    if message.audio:
        return message.audio
    item = message.document
    if item and (Path(item.file_name or '').suffix.lower() in AUDIO_EXTENSIONS
                 or (item.mime_type or '').startswith('audio/')):
        return item
    return None


async def audio_duration(path: Path) -> int:
    process = await asyncio.create_subprocess_exec(
        'ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'json', str(path),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        output, _ = await asyncio.wait_for(process.communicate(), 30)
    except BaseException:
        if process.returncode is None:
            process.kill()
            await process.wait()
        raise
    try:
        value = float(json.loads(output)['format']['duration'])
        if value <= 0 or value != value:
            raise ValueError
        return round(value)
    except (ValueError, KeyError, TypeError, OverflowError) as error:
        raise VocalTestError('Не удалось определить длительность аудио.') from error



def track_metadata(path: Path, fallback: dict) -> dict:
    """Use embedded tags when present; never manufacture album/label/year."""
    result = dict(fallback)
    try:
        tagged = mutagen.File(path, easy=True)
        tags = tagged.tags if tagged is not None and tagged.tags else {}
        for field, names in {'title': ('title',), 'artist': ('artist',), 'album': ('album',),
                             'label': ('organization', 'label'), 'year': ('date', 'originaldate')}.items():
            value = next((tags.get(name) for name in names if tags.get(name)), None)
            if value:
                value = value[0] if isinstance(value, (list, tuple)) else value
                text = str(value).strip()
                if field == 'year':
                    match = re.search(r'\b\d{4}\b', text)
                    text = match.group() if match else ''
                if text:
                    result[field] = text[:200]
        raw = mutagen.File(path)
        if raw is not None and raw.tags and not result.get('label'):
            publisher = raw.tags.get('TPUB')
            if publisher:
                result['label'] = str(publisher)[:200]
    except (OSError, ValueError, mutagen.MutagenError):
        pass
    return result


def result_details(card: dict, bot_username: str = '') -> str:
    creator = (f'<a href="https://t.me/{html.escape(bot_username, quote=True)}">@{html.escape(bot_username)}</a>'
               if bot_username else 'MFD.ddmedia')
    lines = [f'<i>Создано в {creator}</i>', '']
    for key, label in [('artist', 'Артист'), ('title', 'Название песни'), ('album', 'Альбом'),
                       ('label', 'Лейбл'), ('year', 'Год выпуска')]:
        if card.get(key):
            lines.append(f'<b>{label}:</b> {html.escape(str(card[key])[:150])}')
    return '\n'.join(lines)


async def prepare_cover(source: Path, folder: Path, bot: Bot, thumbnail: str | None) -> tuple[Path | None, Path | None]:
    """Prefer embedded artwork, fall back to Telegram's audio thumbnail."""
    raw_image = folder / 'cover-source'
    try:
        tagged = mutagen.File(source)
        tags = tagged.tags if tagged is not None and tagged.tags else {}
        artwork = None
        if hasattr(tags, 'getall') and tags.getall('APIC'):
            artwork = tags.getall('APIC')[0].data
        elif tags.get('covr'):
            artwork = bytes(tags['covr'][0])
        elif tagged is not None and getattr(tagged, 'pictures', None):
            artwork = tagged.pictures[0].data
        if artwork and len(artwork) <= 8 * 1024**2:
            raw_image.write_bytes(artwork)
    except (OSError, ValueError, mutagen.MutagenError):
        pass
    if not raw_image.exists() and thumbnail:
        try:
            await bot.download(thumbnail, destination=raw_image, timeout=15)
        except Exception:
            return None, None
    if not raw_image.exists():
        return None, None
    files = [folder / 'cover.jpg', folder / 'thumbnail.jpg']
    for output, size in zip(files, (1280, 320)):
        process = await asyncio.create_subprocess_exec(
            'ffmpeg', '-hide_banner', '-loglevel', 'error', '-y', '-i', str(raw_image),
            '-frames:v', '1', '-threads', '1', '-vf',
            f'scale={size}:{size}:force_original_aspect_ratio=decrease', '-q:v', '4', str(output),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        try:
            await asyncio.wait_for(process.wait(), 30)
        except BaseException:
            if process.returncode is None:
                process.kill()
                await process.wait()
            raise
        if process.returncode or not output.is_file():
            return None, None
    return files[0], files[1] if files[1].stat().st_size < 200_000 else None


async def stem_levels(path: Path) -> tuple[float, float] | None:
    """Measure mean and peak volume in dB for an audio stem via ffmpeg."""
    process = await asyncio.create_subprocess_exec(
        'ffmpeg', '-hide_banner', '-i', str(path), '-af', 'volumedetect', '-f', 'null', '-',
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr = await asyncio.wait_for(process.communicate(), timeout=30)
    except BaseException:
        if process.returncode is None:
            process.kill()
            await process.wait()
        raise
    if process.returncode:
        return None
    output = stderr.decode('utf-8', errors='replace')
    mean_match = re.search(r'mean_volume:\s*(-?\d+(?:\.\d+)?)\s*dB', output)
    max_match = re.search(r'max_volume:\s*(-?\d+(?:\.\d+)?)\s*dB', output)
    if not mean_match or not max_match:
        return None
    return float(mean_match.group(1)), float(max_match.group(1))


async def detect_active_stems(folder: Path, names: dict[str, str]) -> list[str] | None:
    """Return labels of stems that contain audible signal above residual noise."""
    active_labels: list[str] = []
    for name, label in names.items():
        levels = await stem_levels(folder / (name + '.mp3'))
        if levels is None:
            return None
        mean_db, max_db = levels
        if max_db > -35.0 and mean_db > -55.0:
            active_labels.append(label)
    return active_labels


def format_detail_detection(action: str, names: dict[str, str], active_labels: list[str] | None) -> str:
    if active_labels is None:
        return ', '.join(names.values())
    if action == 'vocal-detail':
        count = len(active_labels)
        if count == len(names):
            return f'Обнаружено голосов: {count} ({", ".join(active_labels)})'
        if count == 1:
            missing = [label for label in names.values() if label not in active_labels]
            return f'Обнаружено голосов: 1 ({active_labels[0]}; {missing[0].lower()} почти не слышен)'
        return 'Обнаружено голосов: 0 (вокал в дорожке почти не слышен)'
    if active_labels:
        return f'Обнаружено дорожек: {len(active_labels)} из {len(names)} ({", ".join(active_labels)})'
    return f'Обнаружено дорожек: 0 из {len(names)}'


def stem_player_button(key: str, group: str) -> InlineKeyboardButton | None:
    base = os.environ.get('PUBLIC_BASE_URL', '').rstrip('/')
    if not base.startswith('https://'):
        return None
    return InlineKeyboardButton(text='🎛 Показать дорожки',
                                web_app=WebAppInfo(url=f'{base}/stems/{key}/{group}'))


def create_router(owner_id: int, data_dir: Path, bot_username: str = "", *,
                  active_work: dict[str, str] | None = None) -> Router:
    router = Router(name='admin_modal_vocal_test')
    active = active_work if active_work is not None else {}
    lock = asyncio.Lock()
    root = data_dir / 'modal-tests'

    def allowed(message: Message, user_id: int | None) -> bool:
        return bool(owner_id and user_id == owner_id and message.chat.type == 'private'
                    and message.chat.id == owner_id)

    def save(key: str, card: dict) -> None:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = root / (key + '.json')
        tmp = path.with_suffix('.tmp')
        fd = os.open(tmp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
        with os.fdopen(fd, 'w') as stream:
            json.dump(card, stream, ensure_ascii=False)
        os.replace(tmp, path)

    def load(key: str) -> dict:
        if len(key) != 32 or any(c not in '0123456789abcdef' for c in key):
            raise VocalTestError('Карточка недоступна.')
        try:
            card = json.loads((root / (key + '.json')).read_text())
        except (OSError, ValueError) as error:
            raise VocalTestError('Карточка недоступна. Пришлите аудио заново.') from error
        if card['expires_at'] <= time.time():
            raise VocalTestError('Срок хранения дорожек истёк. Пришлите аудио заново.')
        return card

    def buttons(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=text, callback_data=data) for text, data in row] for row in rows])

    async def show_card(message: Message, actor_id: int | None = None, *,
                        start_directly: bool = False) -> str | None:
        if not allowed(message, actor_id or (message.from_user.id if message.from_user else None)):
            return
        source = message if audio_attachment(message) else message.reply_to_message
        item = audio_attachment(source)
        if not item:
            await message.answer('Пришлите аудиофайл в этот чат или ответьте на аудио командой /vocaltest. '
                                 'Разделение доступно только для аудио.')
            return
        if not item.file_size or not 0 < item.file_size <= MAX_INPUT_BYTES:
            await message.answer('Для теста пришлите непустое аудио до 20 МБ.')
            return
        if not os.environ.get('MODAL_VOCAL_URL') or not os.environ.get('MODAL_VOCAL_TOKEN'):
            await message.answer('Modal не настроен: нужны MODAL_VOCAL_URL и MODAL_VOCAL_TOKEN.')
            return
        prune_results(root)
        key = secrets.token_hex(16)
        title = str(getattr(item, 'title', None) or Path(item.file_name or 'Трек').stem)[:100]
        artist = str(getattr(item, 'performer', None) or '')[:100]
        card = {'source_message_id': getattr(source, 'message_id', None),
                'source_kind': 'audio' if getattr(source, 'audio', None) else 'document',
                'file_id': item.file_id, 'suffix': Path(item.file_name or '').suffix.lower(),
                'title': title, 'artist': artist, 'expires_at': time.time() + RESULT_TTL,
                'thumbnail': getattr(getattr(item, 'thumbnail', None), 'file_id', None)}
        save(key, card)
        if start_directly:
            return key
        body = f'🎵 {title}\n' + (f'Исполнитель: {artist}\n' if artist else '')
        duration = getattr(item, 'duration', None)
        if duration:
            body += f'Длительность: {duration // 60:02d}:{duration % 60:02d}\n'
        body += '\nРазделение: 2 дорожки — вокал и инструментал\nФормат: MP3 · 320 kbps\nОбработка: ИИ-модель BS-RoFormer'
        await message.answer(body, reply_markup=buttons([
            [('Караоке (голос+инструментал)', f'vtest:full:{key}')],
            [('Распознать текст', f'a2t:source:{key}')],
        ]))
        return key

    @router.message(Command('vocaltest'))
    async def command(message: Message) -> None:
        await show_card(message)

    # Plain audio uploads also open the card, but video never matches this filter.
    @router.message(lambda message: audio_attachment(message) is not None)
    async def uploaded_audio(message: Message) -> None:
        await show_card(message)

    @router.callback_query(F.data.startswith('vtest:'))
    async def callback(query: CallbackQuery, bot: Bot) -> None:
        if not query.message or not allowed(query.message, query.from_user.id):
            await query.answer('Доступно только администратору.', show_alert=True)
            return
        if query.data == 'vtest:help':
            await query.answer()
            await query.message.answer('Отправьте аудио в этот чат или ответьте на готовый аудиотрек '
                                       'командой /vocaltest. Появится карточка разделения.')
            return
        direct = query.data == 'vtest:open'
        if direct:
            if lock.locked() or (data_dir / 'maintenance').exists():
                await query.answer('Бот занят. Попробуйте немного позже.', show_alert=True)
                return
            await query.answer()
            key = await show_card(query.message, query.from_user.id, start_directly=True)
            if key is None:
                return
            parts = ['vtest', 'full', key]
        else:
            parts = (query.data or '').split(':')
        if len(parts) != 3:
            await query.answer('Неверная кнопка', show_alert=True)
            return
        _, action, key = parts
        try:
            card = load(key)
        except VocalTestError as error:
            await query.answer(str(error), show_alert=True)
            return
        if action in {'original', 'vocals', 'instrumental'}:
            path = root / key / (action + '.mp3')
            if not path.is_file():
                await query.answer('Файл больше не хранится на сервере.', show_alert=True)
                return
            await query.answer()
            await query.message.answer_document(FSInputFile(path, filename=stem_filename(action, card)))
            return
        if action in DETAILS:
            source_name, env_key, model, names = DETAILS[action]
            endpoint = os.environ.get(env_key)
            source = root / key / (source_name + '.mp3')
            if not source.is_file():
                await query.answer('Файл больше не хранится на сервере.', show_alert=True)
                return
            if not endpoint or not os.environ.get('MODAL_VOCAL_TOKEN'):
                await query.answer('Модель ещё не настроена.', show_alert=True)
                return
            if lock.locked() or (data_dir / 'maintenance').exists():
                await query.answer('Бот занят. Попробуйте немного позже.', show_alert=True)
                return
            await query.answer()
            async with lock:
                active['vocals'] = f"разделение дорожек ({card['title'][:60]})"
                started = time.monotonic()
                status = await query.message.answer(f'1/4. Готовлю дорожку для разбора ({model})…')
                try:
                    card['expires_at'] = time.time() + RESULT_TTL
                    save(key, card)
                    result = root / key / action
                    if not all((result / (name + '.mp3')).is_file() for name in names):
                        def detail_progress() -> str:
                            elapsed = int(time.monotonic() - started)
                            return (f'2/4. ИИ-модель {model} разделяет дорожку…\n'
                                    f'Прошло: {elapsed // 60:02d}:{elapsed % 60:02d}')
                        await status.edit_text(detail_progress())
                        with tempfile.TemporaryDirectory(prefix='details-', dir=root) as directory:
                            temp = Path(directory)
                            upload_task = asyncio.create_task(upload_audio(
                                source, endpoint, os.environ['MODAL_VOCAL_TOKEN'],
                                max_bytes=len(names) * MAX_STEM_BYTES + 1024**2,
                                timeout=1000))
                            try:
                                while not upload_task.done():
                                    done, _ = await asyncio.wait({upload_task}, timeout=8)
                                    if done:
                                        break
                                    try:
                                        await status.edit_text(detail_progress())
                                    except Exception:
                                        pass
                                payload = await upload_task
                            finally:
                                if not upload_task.done():
                                    upload_task.cancel()
                                    await asyncio.gather(upload_task, return_exceptions=True)
                            unpack_detail_stems(payload, temp, names)
                            result.mkdir(mode=0o700, exist_ok=True)
                            for name in names:
                                os.replace(temp / (name + '.mp3'), result / (name + '.mp3'))
                    else:
                        await status.edit_text(f'2/4. Нашёл готовые дорожки на сервере ({model})…')
                    await status.edit_text('3/4. Анализирую выделенные голоса…' if action == 'vocal-detail'
                                           else '3/4. Проверяю выделенные дорожки…')
                    active_labels = await detect_active_stems(result, names)
                    detection_line = format_detail_detection(action, names, active_labels)
                    await status.edit_text(f'4/4. {detection_line}\nОтправляю дорожки в Telegram…')
                    duration = await audio_duration(source)
                    media = []
                    for name, label in names.items():
                        path = result / (name + '.mp3')
                        title = f'[{label}] {card["title"]}'
                        media.append(InputMediaAudio(
                            media=FSInputFile(path, filename=f'{audio_stem(card["title"], card.get("artist", ""))}-{name}.mp3'),
                            title=title[:64], performer=card.get('artist', '')[:64] or None,
                            duration=duration))
                    await bot.send_media_group(query.message.chat.id, media=media, request_timeout=180)
                    elapsed = int(time.monotonic() - started)
                    preview = stem_player_button(key, action)
                    markup = InlineKeyboardMarkup(inline_keyboard=[[preview]]) if preview else None
                    await status.edit_text(f'Готово · {model} · MP3 320k · {elapsed} сек\n{detection_line}',
                                           reply_markup=markup)
                except (VocalTestError, ModalRequestError) as error:
                    await status.edit_text(str(error))
                except asyncio.TimeoutError:
                    await status.edit_text('Modal не успел ответить. Попробуйте позже.')
                except Exception:
                    log.exception('Additional stem separation failed')
                    await status.edit_text('Не удалось разобрать дорожку. Попробуйте позже.')
                finally:
                    active.pop('vocals', None)
            return
        if action not in {'preview', 'full'}:
            await query.answer('Неверная кнопка', show_alert=True)
            return
        if (data_dir / 'maintenance').exists():
            await query.answer('Идут технические работы. Попробуйте после уведомления о завершении.', show_alert=True)
            return
        if not direct:
            await query.answer()
        if lock.locked():
            await query.message.answer('Разделение уже выполняется. Дождитесь результата.')
            return
        async with lock:
            active['vocals'] = f"разделение аудио ({card['title'][:60]})"
            status = await query.message.answer('1/4. Готовлю аудио для разделения…')
            started = time.monotonic()
            try:
                with tempfile.TemporaryDirectory(prefix='processing-', dir=root) as directory:
                    temp = Path(directory)
                    suffix = card['suffix'] if card['suffix'] in AUDIO_EXTENSIONS else '.mp3'
                    source = temp / ('input' + suffix)
                    await bot.download(card['file_id'], destination=source, timeout=120)
                    if not 0 < source.stat().st_size <= MAX_INPUT_BYTES:
                        raise VocalTestError('Аудиофайл пустой или превышает 20 МБ.')
                    card = track_metadata(source, card)
                    duration = await audio_duration(source)
                    if action == 'full' and duration > MAX_TRACK_SECONDS:
                        raise VocalTestError('Для админ-теста весь трек должен быть не длиннее 10 минут. '
                                             'Пришлите более короткий фрагмент.')
                    clip = temp / 'original.mp3'
                    seconds = TEST_SECONDS if action == 'preview' else MAX_TRACK_SECONDS
                    await prepare_excerpt(source, clip, seconds)
                    duration = await audio_duration(clip)
                    payload = await separate_with_status(clip, os.environ['MODAL_VOCAL_URL'],
                                                         os.environ['MODAL_VOCAL_TOKEN'], status, duration)
                    await status.edit_text('3/4. Готовлю дорожки: вокал и инструментал…')
                    vocals, instrumental = unpack_stems(payload, temp)
                    # Persist only finished files for download buttons; incoming files are temporary.
                    result = root / key
                    result.mkdir(mode=0o700, exist_ok=True)
                    for detail in DETAILS:
                        shutil.rmtree(result / detail, ignore_errors=True)
                    names = [('original', clip, 'Оригинал'), ('vocals', vocals, 'Вокал'),
                             ('instrumental', instrumental, 'Инструментал')]
                    media = []
                    cover, thumb = await prepare_cover(source, temp, bot, card.get('thumbnail'))
                    for name, path, label in names:
                        track_title = f'{STEM_PREFIXES[name]} {card["title"]}'
                        write_audio_tags(path, {'track': track_title, 'artist': card['artist'],
                                                'album': card.get('album', '')}, track_title,
                                         cover_path=cover)
                        target = result / (name + '.mp3')
                        shutil.copyfile(path, target)
                        target.chmod(0o600)
                        media.append(InputMediaAudio(
                            media=FSInputFile(target, filename=stem_filename(name, card)), title=track_title[:64],
                            performer=card['artist'][:64] or None, duration=duration,
                            thumbnail=FSInputFile(thumb) if thumb else None))
                    if action == 'full':
                        cache_vocals(data_dir, card['file_id'], result / 'vocals.mp3')
                    details = result_details(card, bot_username)
                    await status.edit_text('4/4. Отправляю результат в Telegram…')
                    if cover:
                        await bot.send_photo(query.message.chat.id, FSInputFile(cover),
                                             caption=details, parse_mode='HTML')
                    else:
                        await query.message.answer(details, parse_mode='HTML', disable_web_page_preview=True)
                    await bot.send_media_group(query.message.chat.id, media=media, request_timeout=180)
                    card['expires_at'] = time.time() + RESULT_TTL
                    save(key, card)
                    result_rows = [
                        [InlineKeyboardButton(text='Оригинал', callback_data=f'vtest:original:{key}'),
                         InlineKeyboardButton(text='Вокал', callback_data=f'vtest:vocals:{key}'),
                         InlineKeyboardButton(text='Инструментал', callback_data=f'vtest:instrumental:{key}')],
                        [InlineKeyboardButton(text='Разобрать вокал', callback_data=f'vtest:vocal-detail:{key}')],
                        [InlineKeyboardButton(text='Разобрать инструментал', callback_data=f'vtest:inst-detail:{key}')],
                    ]
                    preview = stem_player_button(key, 'main')
                    if preview:
                        result_rows.append([preview])
                    result_rows.append([InlineKeyboardButton(text='← Назад', callback_data='menu:home')])
                    await query.message.answer(
                        f'{duration // 60:02d}:{duration % 60:02d} · MP3 320k · '
                        f'Обработка: {time.monotonic() - started:.0f} сек\n'
                        'Скачать дорожки (файлы хранятся 2 часа):',
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=result_rows))
                    try:
                        await status.delete()
                    except Exception:
                        pass
            except VocalTestError as error:
                await status.edit_text(str(error))
            except asyncio.TimeoutError:
                await status.edit_text('Modal не успел ответить. Попробуйте тест первых 60 секунд.')
            except Exception as error:
                log.error('Admin Modal test failed: %s', type(error).__name__)
                await status.edit_text('Не удалось выполнить тест Modal. Проверьте журнал сервера.')
            finally:
                active.pop('vocals', None)

    return router
