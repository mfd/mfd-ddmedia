"""Additional music separation on Modal, using the existing vocal or instrumental stem."""
import hmac
import io
import os
import subprocess
import tempfile
import threading
import zipfile
from pathlib import Path

import modal

VOCAL_MODEL = "mel_band_roformer_karaoke_aufr33_viperx_sdr_10.1956.ckpt"
MODEL_DIR = "/models"
MAX_BYTES = 32 * 1024**2
STEMS = ("drums", "bass", "guitar", "piano", "other")

vocal_image = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install("ffmpeg")
    .pip_install("audio-separator[gpu]", "fastapi[standard]", "python-multipart")
    .pip_install("audioread")
    .run_commands("mkdir -p /models",
                  f"audio-separator --model_filename {VOCAL_MODEL} --model_file_dir /models --download_model_only")
)
instrument_image = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install("ffmpeg")
    .pip_install("torch==2.5.1", "torchaudio==2.5.1", "demucs==4.0.1",
                 "fastapi[standard]", "python-multipart")
    .run_commands("python -c \"from demucs.pretrained import get_model; get_model('htdemucs_6s')\"")
)

with vocal_image.imports():
    from fastapi import File, Header, HTTPException, UploadFile
    from fastapi.responses import Response

app = modal.App("mfd-ddmedia-stem-details")
auth = [modal.Secret.from_name("vocal-remover-auth")]


def save_input(file, authorization, folder: Path) -> Path:
    token = os.environ.get("API_TOKEN", "")
    try:
        if not token or not hmac.compare_digest(authorization or "", "Bearer " + token):
            raise HTTPException(401, "Unauthorized")
        source = folder / "input.mp3"
        with source.open("wb") as target:
            while chunk := file.file.read(1024 * 1024):
                if target.tell() + len(chunk) > MAX_BYTES:
                    raise HTTPException(413, "Audio too large")
                target.write(chunk)
        if not source.stat().st_size:
            raise HTTPException(400, "Empty file")
        return source
    finally:
        file.file.close()


def zip_response(folder: Path, names: tuple[str, ...]) -> Response:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED) as archive:
        for name in names:
            path = folder / (name + ".mp3")
            if not path.is_file() or not 0 < path.stat().st_size <= MAX_BYTES:
                raise HTTPException(500, "Expected stem unavailable")
            archive.write(path, name + ".mp3")
    return Response(output.getvalue(), media_type="application/zip")


@app.cls(image=vocal_image, gpu="L4", scaledown_window=5, timeout=900, max_containers=1, secrets=auth)
class VocalDetails:
    @modal.enter()
    def load_model(self):
        from audio_separator.separator import Separator
        self.lock = threading.Lock()
        self.separator = Separator(model_file_dir=MODEL_DIR, output_format="MP3", output_bitrate="320k")
        self.separator.load_model(model_filename=VOCAL_MODEL)

    @modal.fastapi_endpoint(method="POST")
    def separate(self, file: UploadFile = File(...), authorization: str | None = Header(None)):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            source = save_input(file, authorization, folder)
            with self.lock:
                self.separator.output_dir = directory
                self.separator.model_instance.output_dir = directory
                self.separator.separate(str(source),
                                        custom_output_names={"Vocals": "lead", "Instrumental": "backing"})
            return zip_response(folder, ("lead", "backing"))


@app.cls(image=instrument_image, gpu="L4", scaledown_window=5, timeout=900, max_containers=1, secrets=auth)
class InstrumentDetails:
    @modal.fastapi_endpoint(method="POST")
    def separate(self, file: UploadFile = File(...), authorization: str | None = Header(None)):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            source = save_input(file, authorization, folder)
            subprocess.run(
                ["python", "-m", "demucs", "-n", "htdemucs_6s", "-d", "cuda", "--shifts", "0",
                 "--mp3", "--mp3-bitrate", "320", "-o", directory, str(source)],
                check=True, timeout=840,
            )
            return zip_response(folder / "htdemucs_6s" / "input", STEMS)
