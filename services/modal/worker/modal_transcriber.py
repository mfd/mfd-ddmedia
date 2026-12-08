"""Authenticated multilingual speech transcription; model weights baked into image."""
from __future__ import annotations

import hmac
import logging
import os
import subprocess
import tempfile
import threading
from pathlib import Path

import modal

MODEL = 'mobiuslabsgmbh/faster-whisper-large-v3-turbo'
MAX_BYTES = 50 * 1024**2
MAX_SECONDS = 1800
LANGUAGES = {'ru', 'en', 'tt', 'auto'}
image = (
    modal.Image.debian_slim(python_version='3.12')
    .apt_install('ffmpeg')
    .pip_install('faster-whisper==1.2.1', 'fastapi[standard]', 'python-multipart',
                 'nvidia-cublas-cu12', 'nvidia-cudnn-cu12==9.*')
    # PyAV 19 removed metadata_errors, still passed by faster-whisper 1.2.1.
    .pip_install('av==16.0.1')
    .env({'LD_LIBRARY_PATH': '/usr/local/lib/python3.12/site-packages/nvidia/cublas/lib:'
                            '/usr/local/lib/python3.12/site-packages/nvidia/cudnn/lib'})
    .run_commands(
        'python -c "from huggingface_hub import snapshot_download; '
        f"snapshot_download('{MODEL}', local_dir='/models/whisper-turbo')\""
    )
)
with image.imports():
    from fastapi import File, Form, Header, HTTPException, UploadFile

app = modal.App('mfd-ddmedia-transcriber')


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
        self.model = WhisperModel('/models/whisper-turbo', device='cuda', compute_type='float16',
                                  local_files_only=True)

    @modal.fastapi_endpoint(method='POST')
    def transcribe(self, file: UploadFile = File(...), language: str = Form('ru'),
                   authorization: str | None = Header(None)) -> dict:
        try:
            if not hmac.compare_digest((authorization or '').encode(), self.authorization):
                raise HTTPException(401, 'Unauthorized', headers={'WWW-Authenticate': 'Bearer'})
            if language not in LANGUAGES:
                raise HTTPException(400, 'Unsupported language')
            with self.lock, tempfile.TemporaryDirectory(prefix='transcribe-') as directory:
                source = Path(directory) / 'input.audio'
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
                segments, info = self.model.transcribe(
                    str(source), language=None if language == 'auto' else language,
                    task='transcribe', beam_size=5, vad_filter=True,
                    condition_on_previous_text=False)
                result = [{'start': segment.start, 'end': segment.end, 'text': segment.text.strip()}
                          for segment in segments]
                return {'text': '\n'.join(part['text'] for part in result if part['text']),
                        'language': info.language, 'duration': duration, 'segments': result}
        except HTTPException:
            raise
        except Exception as error:
            # Never log audio, transcript, credentials or uploaded filename.
            logging.getLogger(__name__).exception('Transcription failed: %s', type(error).__name__)
            raise HTTPException(500, 'Transcription failed') from None
        finally:
            file.file.close()
