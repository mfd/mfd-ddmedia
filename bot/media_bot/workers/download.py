"""Run yt-dlp and FFmpeg in a process group controlled by the bot."""

from __future__ import annotations

import json
import sys
import time
import traceback
from pathlib import Path

from ..media.downloader import MediaError, download_media, video_from_cache
from .network_guard import install_public_network_guard
from .protocol import protocol_stream
from ..ops.user_errors import safe_error_detail, error_detail


_output = None


def emit(kind: str, **fields: object) -> None:
    print(json.dumps({"type": kind, **fields}, ensure_ascii=False), file=_output, flush=True)


def main() -> None:
    global _output
    _output = protocol_stream()
    install_public_network_guard()
    url, selection, directory, max_file, min_free, max_temp, apple_compatible, *clip = sys.argv[1:]
    clip_range = None
    if clip and not clip[0].startswith("--"):
        if len(clip) < 2:
            raise ValueError("Invalid clip range arguments")
        clip_range = (int(clip[0]), int(clip[1]))
        clip = clip[2:]
    mp3_quality = 192
    max_video_dimension = None
    cached_videos = []
    cache_only = False
    while clip:
        if len(clip) < 2:
            raise ValueError("Invalid download worker arguments")
        flag, value = clip[:2]
        clip = clip[2:]
        if flag == "--mp3-quality":
            mp3_quality = int(value)
        elif flag == "--max-video-dimension":
            max_video_dimension = int(value)
        elif flag == "--cached-video":
            cached_videos.append(Path(value))
        elif flag == "--cache-only":
            cache_only = value == "1"
        else:
            raise ValueError("Invalid download worker arguments")
    last_progress = 0.0

    def progress(amount: int, total: int | None) -> None:
        nonlocal last_progress
        now = time.monotonic()
        if now - last_progress >= 1 or (total and amount >= total):
            last_progress = now
            emit("progress", downloaded=amount, total=total)

    def conversion(amount: int, total: int | None) -> None:
        emit("conversion", processed=amount, total=total)

    try:
        job_dir = Path(directory)
        if cached_videos:
            job_dir.mkdir(parents=True, exist_ok=True)
            for source in cached_videos:
                cached = video_from_cache(source, job_dir, selection, clip_range, int(max_file),
                                          apple_compatible == "1", max_video_dimension, conversion, exact=True)
                if cached is not None:
                    emit("result", path=str(cached))
                    return
        if cache_only:
            raise MediaError("Сохранённое видео больше недоступно. Запросите фрагмент заново.")
        result = download_media(url, selection, Path(directory), int(max_file),
                                int(min_free), int(max_temp), progress, lambda: False,
                                apple_compatible == "1", clip_range, mp3_quality,
                                max_video_dimension, conversion_progress=conversion)
    except MediaError as exc:
        print(f"MediaError: {exc}", file=sys.stderr, flush=True)
        emit("error", message=str(exc)[:250], diagnostic=error_detail(exc))
    except Exception as exc:
        traceback.print_exc(file=sys.stderr)
        emit("error", message="Не удалось скачать или подготовить файл.",
             diagnostic=safe_error_detail(f"{type(exc).__name__}: {exc}"))
    else:
        emit("result", path=str(result))


if __name__ == "__main__":
    main()
