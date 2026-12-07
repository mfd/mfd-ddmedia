"""Modal GPU endpoint: multipart audio in, ZIP with two MP3 stems out."""

from __future__ import annotations

import hmac
import io
import logging
import os
import shutil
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
    from fastapi import File, Header, HTTPException, UploadFile
    from fastapi.responses import Response

app = modal.App("mfd-ddmedia-vocal-remover")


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
    ) -> Response:
        try:
            if not hmac.compare_digest(
                (authorization or "").encode("utf-8"), self.authorization
            ):
                raise HTTPException(
                    status_code=401,
                    detail="Unauthorized",
                    headers={"WWW-Authenticate": "Bearer"},
                )

            # Separator has mutable output paths; requests must not share them.
            with self.lock, tempfile.TemporaryDirectory(prefix="vocal-request-") as directory:
                root = Path(directory)
                # Only retain a known extension, never the client's path/name.
                suffix = Path(file.filename or "").suffix.lower()
                if suffix not in {".wav", ".flac", ".mp3", ".ogg", ".opus", ".m4a", ".aiff", ".ac3"}:
                    suffix = ".wav"
                source = root / f"input{suffix}"
                with source.open("wb") as destination:
                    shutil.copyfileobj(file.file, destination, length=1024 * 1024)
                if source.stat().st_size == 0:
                    raise HTTPException(status_code=400, detail="Audio file is empty")

                model = self.separator.model_instance
                if model is None:
                    raise RuntimeError("Separation model is not initialized")
                previous_dir = self.separator.output_dir
                previous_model_dir = model.output_dir
                try:
                    # The architecture retains its own copy of output_dir.
                    self.separator.output_dir = directory
                    model.output_dir = directory
                    self.separator.separate(
                        str(source),
                        custom_output_names={"Vocals": "vocals", "Instrumental": "instrumental"},
                    )
                    archive = io.BytesIO()
                    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as output:
                        for name in ("vocals.mp3", "instrumental.mp3"):
                            stem = root / name
                            if not stem.is_file() or stem.stat().st_size == 0:
                                raise RuntimeError(f"Model did not produce {name}")
                            output.write(stem, arcname=name)
                    payload = archive.getvalue()
                finally:
                    self.separator.output_dir = previous_dir
                    model.output_dir = previous_model_dir

            return Response(
                content=payload,
                media_type="application/zip",
                headers={"Content-Disposition": 'attachment; filename="stems.zip"'},
            )
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("Audio separation failed")
            raise HTTPException(status_code=500, detail="Audio separation failed") from exc
        finally:
            file.file.close()
