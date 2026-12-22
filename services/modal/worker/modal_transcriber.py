"""Authenticated multilingual speech transcription; model weights baked into image."""
from __future__ import annotations

import hmac
import logging
import json
import time
import os
import subprocess
import tempfile
import threading
from pathlib import Path

import modal

RUSSIAN_QUALITY = os.environ.get('MFD_WHISPER_VARIANT') == 'ru-quality'
MODEL = ('Systran/faster-whisper-large-v3' if RUSSIAN_QUALITY
         else 'mobiuslabsgmbh/faster-whisper-large-v3-turbo')
MODEL_DIR = '/models/whisper-large-v3' if RUSSIAN_QUALITY else '/models/whisper-turbo'
MAX_BYTES = 50 * 1024**2
MAX_SECONDS = 1800
LANGUAGES = {'ru'} if RUSSIAN_QUALITY else {'ru', 'en', 'tt', 'auto'}
image = (
    modal.Image.debian_slim(python_version='3.12')
    .apt_install('ffmpeg')
    .pip_install('faster-whisper==1.2.1', 'fastapi[standard]', 'python-multipart',
                 'nvidia-cublas-cu12', 'nvidia-cudnn-cu12==9.*')
    # PyAV 19 removed metadata_errors, still passed by faster-whisper 1.2.1.
    .pip_install('av==16.0.1')
    .env({'MFD_WHISPER_VARIANT': 'ru-quality' if RUSSIAN_QUALITY else 'turbo',
          'LD_LIBRARY_PATH': '/usr/local/lib/python3.12/site-packages/nvidia/cublas/lib:'
                            '/usr/local/lib/python3.12/site-packages/nvidia/cudnn/lib'})
    .run_commands(
        'python -c "from huggingface_hub import snapshot_download; '
        f"snapshot_download('{MODEL}', local_dir='{MODEL_DIR}')\""
    )
)
with image.imports():
    from fastapi import File, Form, Header, HTTPException, UploadFile
    from fastapi.responses import Response, JSONResponse, StreamingResponse

app = modal.App('mfd-ddmedia-whisper-large-v3' if RUSSIAN_QUALITY else 'mfd-ddmedia-whisper-large-v3-turbo')


@app.cls(image=image, gpu='L4', scaledown_window=5, timeout=600, max_containers=1,
         secrets=[modal.Secret.from_name('transcriber-auth')])
class Transcriber:
    @modal.enter()
    def load_model(self) -> None:
        from faster_whisper import WhisperModel
        token = os.environ.get('API_TOKEN', '')
        if not token:
            raise RuntimeError('transcriber-auth must contain API_TOKEN')
        self.authorization = f'Bearer {token}'.encode()
        self.lock = threading.Lock()
        self.model = WhisperModel(MODEL_DIR, device='cuda', compute_type='float16',
                                  local_files_only=True)

    @modal.fastapi_endpoint(method='POST')
    def transcribe(self, file: UploadFile = File(...), language: str = Form('ru'),
                   stream: bool = Form(False), authorization: str | None = Header(None)) -> Response:
        temporary = tempfile.TemporaryDirectory(prefix='transcribe-')
        source = Path(temporary.name) / 'input.audio'
        try:
            if not hmac.compare_digest((authorization or '').encode(), self.authorization):
                raise HTTPException(401, 'Unauthorized', headers={'WWW-Authenticate': 'Bearer'})
            if language not in LANGUAGES:
                raise HTTPException(400, 'Unsupported language')
            size = 0
            with source.open('wb') as output:
                while chunk := file.file.read(1024 * 1024):
                    size += len(chunk)
                    if size > MAX_BYTES:
                        raise HTTPException(413, 'Audio exceeds 50 MiB')
                    output.write(chunk)
            if not size:
                raise HTTPException(400, 'Audio file is empty')
            probe = subprocess.run(
                ['ffprobe', '-v', 'error', '-show_entries', 'format=duration',
                 '-of', 'default=noprint_wrappers=1:nokey=1', str(source)],
                capture_output=True, timeout=30, check=False)
            try:
                duration = float(probe.stdout)
                if probe.returncode or not 0 < duration <= MAX_SECONDS:
                    raise ValueError
            except ValueError:
                raise HTTPException(400, 'Unreadable audio or duration exceeds 30 minutes')
        except BaseException:
            temporary.cleanup()
            raise
        finally:
            file.file.close()

        def events():
            try:
                with self.lock:
                    started = time.monotonic()
                    yield {'type': 'progress', 'percent': 0, 'processed_seconds': 0,
                           'duration': duration, 'remaining_seconds': None}
                    segments, info = self.model.transcribe(
                        str(source), language=None if language == 'auto' else language,
                        task='transcribe', beam_size=5, vad_filter=True,
                        condition_on_previous_text=False)
                    result = []
                    processed = 0.0
                    for segment in segments:
                        result.append({'start': segment.start, 'end': segment.end, 'text': segment.text.strip()})
                        processed = min(duration, max(processed, float(segment.end)))
                        elapsed = time.monotonic() - started
                        remaining = elapsed * (duration - processed) / processed if processed > 0 else None
                        yield {'type': 'progress', 'percent': min(99, int(processed / duration * 100)),
                               'processed_seconds': processed, 'duration': duration,
                               'remaining_seconds': remaining}
                    yield {'type': 'result', 'data': {
                        'text': '\n'.join(part['text'] for part in result if part['text']),
                        'language': info.language, 'duration': duration, 'segments': result}}
            except Exception as error:
                logging.getLogger(__name__).exception('Transcription failed: %s', type(error).__name__)
                yield {'type': 'error', 'message': 'Transcription failed'}
            finally:
                temporary.cleanup()

        def encoded_events():
            iterator = events()
            try:
                for event in iterator:
                    yield (json.dumps(event, ensure_ascii=False) + '\n').encode('utf-8')
            finally:
                iterator.close()

        if stream:
            # Progress shares this inference request; no polling GPU functions.
            return StreamingResponse(encoded_events(), media_type='application/x-ndjson',
                                     headers={'Cache-Control': 'no-store'})
        for event in events():
            if event['type'] == 'result':
                return JSONResponse(event['data'], headers={'Cache-Control': 'no-store'})
            if event['type'] == 'error':
                raise HTTPException(500, 'Transcription failed')
        raise HTTPException(500, 'Transcription returned no result')
