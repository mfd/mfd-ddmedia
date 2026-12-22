"""Modal GPU endpoint: multipart audio in, ZIP with two MP3 stems out."""

from __future__ import annotations

import base64
import json
import queue
import time
from unittest.mock import patch

import hmac
import io
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING

import modal

if TYPE_CHECKING:
    from audio_separator.separator import Separator

MODEL_NAME = "model_bs_roformer_ep_317_sdr_12.9755.ckpt"
MODEL_DIR = "/models"
logger = logging.getLogger(__name__)

image = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install("ffmpeg")
    .pip_install("audio-separator[gpu]", "fastapi[standard]", "python-multipart")
    # audio-separator imports audioread directly, but newer librosa releases
    # no longer install it transitively.
    .pip_install("audioread")
    .run_commands(
        "mkdir -p /models",
        f"audio-separator --model_filename {MODEL_NAME} "
        "--model_file_dir /models --download_model_only",
    )
)

# These dependencies are installed in the remote image, not required by the CLI.
with image.imports():
    from fastapi import File, Form, Header, HTTPException, UploadFile
    from fastapi.responses import Response, StreamingResponse

app = modal.App("mfd-ddmedia-bs-roformer")


@app.cls(
    image=image,
    gpu="L4",
    scaledown_window=5,
    timeout=300,
    secrets=[modal.Secret.from_name("vocal-remover-auth")],
)
class VocalRemover:
    separator: Separator

    @modal.enter()
    def load_model(self) -> None:
        from audio_separator.separator import Separator

        token = os.environ.get("API_TOKEN", "")
        if not token:
            raise RuntimeError("Secret vocal-remover-auth must contain a nonempty API_TOKEN")
        self.authorization = f"Bearer {token}".encode("utf-8")
        self.lock = threading.Lock()
        # Constructor output_dir must also live inside a temporary directory.
        with tempfile.TemporaryDirectory(prefix="vocal-init-") as directory:
            self.separator = Separator(
                model_file_dir=MODEL_DIR,
                output_dir=directory,
                output_format="MP3",
                output_bitrate="320k",
            )
            self.separator.load_model(model_filename=MODEL_NAME)

    @modal.fastapi_endpoint(method="POST")
    def separate(
        self,
        file: UploadFile = File(...),
        authorization: str | None = Header(default=None),
        stream: bool = Form(False),
        transcription: bool = Form(False),
    ) -> Response:
        if not hmac.compare_digest((authorization or "").encode(), self.authorization):
            file.file.close()
            raise HTTPException(status_code=401, detail="Unauthorized")
        temporary = tempfile.TemporaryDirectory(prefix="vocal-request-")
        root = Path(temporary.name)
        suffix = Path(file.filename or "").suffix.lower()
        if suffix not in {".wav", ".flac", ".mp3", ".ogg", ".opus", ".m4a", ".aiff", ".ac3"}:
            suffix = ".wav"
        source = root / f"input{suffix}"
        try:
            with source.open("wb") as destination:
                shutil.copyfileobj(file.file, destination, length=1024 * 1024)
            if not source.stat().st_size:
                raise HTTPException(status_code=400, detail="Audio file is empty")
        except BaseException:
            temporary.cleanup()
            raise
        finally:
            file.file.close()
        if not stream:
            with temporary:
                payload = self.run_separation(source, transcription=transcription)
            return Response(payload, media_type="application/zip",
                            headers={"Content-Disposition": 'attachment; filename="stems.zip"'})

        events = queue.Queue()

        def run():
            try:
                with temporary:
                    payload = self.run_separation(source, events.put, transcription=transcription)
                events.put({"type": "result", "data": {"zip": base64.b64encode(payload).decode("ascii")}})
            except Exception:
                logger.exception("Audio separation failed")
                events.put({"type": "error"})

        def stream_events():
            threading.Thread(target=run, daemon=True).start()
            while True:
                event = events.get()
                yield json.dumps(event).encode() + b"\n"
                if event["type"] != "progress":
                    return

        return StreamingResponse(stream_events(), media_type="application/x-ndjson")

    def run_separation(self, source: Path, publish=None, *, transcription: bool = False) -> bytes:
        from audio_separator.separator.architectures import mdxc_separator

        root = source.parent
        directory = str(root)
        with self.lock:
            original = mdxc_separator.tqdm

            def tracked(iterable, *args, **kwargs):
                total = len(iterable)
                started = time.monotonic()
                last = started
                publish({"type": "progress", "completed": 0, "total": total})
                for completed, item in enumerate(original(iterable, *args, **kwargs), 1):
                    yield item
                    now = time.monotonic()
                    if completed == total or now - last >= 2:
                        last = now
                        publish({"type": "progress", "completed": completed, "total": total,
                                 "remaining_seconds": (now - started) * (total - completed) / completed})

            model = self.separator.model_instance
            if model is None:
                raise RuntimeError("Separation model is not initialized")
            previous_dir = self.separator.output_dir
            previous_model_dir = model.output_dir
            previous_format = self.separator.output_format
            previous_model_format = model.output_format
            try:
                # The architecture retains its own copy of output_dir.
                self.separator.output_dir = directory
                model.output_dir = directory
                if transcription:
                    self.separator.output_format = "WAV"
                    model.output_format = "WAV"
                with patch.object(mdxc_separator, "tqdm", tracked if publish else original):
                    self.separator.separate(
                        str(source),
                        custom_output_names={"Vocals": "vocals", "Instrumental": "instrumental"},
                    )
                if transcription:
                    # Keep the separator output lossless until the 16 kHz mono ASR conversion.
                    subprocess.run(
                        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                         "-i", str(root / "vocals.wav"), "-vn", "-ac", "1", "-ar", "16000",
                         "-c:a", "flac", str(root / "vocals.flac")],
                        check=True, timeout=120, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                archive = io.BytesIO()
                with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as output:
                    for name in (("vocals.flac",) if transcription else ("vocals.mp3", "instrumental.mp3")):
                        stem = root / name
                        if not stem.is_file() or stem.stat().st_size == 0:
                            raise RuntimeError(f"Model did not produce {name}")
                        output.write(stem, arcname=name)
                payload = archive.getvalue()
            finally:
                self.separator.output_dir = previous_dir
                model.output_dir = previous_model_dir
                self.separator.output_format = previous_format
                model.output_format = previous_model_format

        return payload
