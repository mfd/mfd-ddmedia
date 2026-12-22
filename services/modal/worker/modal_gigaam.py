"""Russian speech recognition with GigaAM v3 E2E-RNN-T on Modal."""
import hmac
import os
import subprocess
import tempfile
import time
import wave
from pathlib import Path

import modal


MODEL_NAME = "v3_e2e_rnnt"
MODEL_DIR = "/models/gigaam"
MAX_BYTES = 50 * 1024**2
MAX_SECONDS = 901  # Allow encoder padding on the bot's 15-minute chunks.
UPSTREAM = "323ca6982c2238f9a7dd728e769dce09e1bcb908"
image = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install("ffmpeg", "git", "libsndfile1")
    .pip_install("torch==2.6.0", "torchaudio==2.6.0",
                 f"gigaam @ git+https://github.com/salute-developers/GigaAM.git@{UPSTREAM}")
    .run_commands(
        "python -c \"import gigaam; "
        f"gigaam.load_model('{MODEL_NAME}', device='cpu', download_root='{MODEL_DIR}'); "
        f"gigaam.load_model('vad', device='cpu', download_root='{MODEL_DIR}')\""
    )
    .pip_install("fastapi[standard]")
)
with image.imports():
    from fastapi import File, Header, HTTPException, UploadFile

app = modal.App("mfd-ddmedia-gigaam-v3-e2e-rnnt")


@app.cls(image=image, gpu="L4", scaledown_window=5, timeout=600, max_containers=1,
         secrets=[modal.Secret.from_name("transcriber-auth")])
class GigaAMTranscriber:
    @modal.enter()
    def load(self) -> None:
        import gigaam

        self.model = gigaam.load_model(MODEL_NAME, device="cuda", download_root=MODEL_DIR)

    @modal.method()
    def transcribe(self, audio: bytes) -> dict:
        return self.recognize(audio)

    @modal.fastapi_endpoint(method="POST")
    def transcribe_audio(self, file: UploadFile = File(...),
                         authorization: str | None = Header(None)) -> dict:
        token = os.environ.get("API_TOKEN", "")
        try:
            if not token or not hmac.compare_digest((authorization or "").encode(), f"Bearer {token}".encode()):
                raise HTTPException(401, "Unauthorized")
            audio = file.file.read(MAX_BYTES + 1)
        finally:
            file.file.close()
        if not 0 < len(audio) <= MAX_BYTES:
            raise HTTPException(413, "Invalid audio size")
        try:
            return self.recognize(audio)
        except (ValueError, subprocess.SubprocessError) as error:
            raise HTTPException(422, "Unable to decode audio within the supported limits") from error

    def recognize(self, audio: bytes) -> dict:
        if not 0 < len(audio) <= MAX_BYTES:
            raise ValueError("Audio must be nonempty and at most 50 MiB")
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "input.audio"
            wav = Path(directory) / "input.wav"
            source.write_bytes(audio)
            subprocess.run(
                ["ffmpeg", "-v", "error", "-nostdin", "-i", str(source), "-t", str(MAX_SECONDS + 1),
                 "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav)],
                check=True, timeout=90, capture_output=True,
            )
            with wave.open(str(wav), "rb") as decoded:
                duration = decoded.getnframes() / decoded.getframerate()
            if not 0 < duration <= MAX_SECONDS:
                raise ValueError("Audio must be at most 15 minutes long")

            started = time.monotonic()
            result = self.model.transcribe_longform(
                str(wav), vad_model_path=f"{MODEL_DIR}/vad.ckpt", fr_batch_size=4)
            segments = [
                {"start": float(segment.start), "end": float(segment.end), "text": segment.text.strip()}
                for segment in result.segments if segment.text.strip()
            ]
            return {"language": "ru", "duration": duration, "segments": segments,
                    "text": "\n".join(segment["text"] for segment in segments),
                    "inference_seconds": time.monotonic() - started}
