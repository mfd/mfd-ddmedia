"""Write music metadata into finished audio files."""

from __future__ import annotations

from pathlib import Path

from mutagen.easyid3 import EasyID3
from mutagen.id3 import ID3NoHeaderError
from mutagen.mp4 import MP4


def audio_tag_values(info: dict, fallback_title: str) -> dict[str, str]:
    return {
        "title": str(info.get("track") or fallback_title or "media").strip(),
        "artist": str(info.get("artist") or info.get("channel") or "").strip(),
        "album": str(info.get("album") or "").strip(),
    }


def write_audio_tags(path: Path, info: dict, fallback_title: str) -> None:
    values = audio_tag_values(info, fallback_title)
    if path.suffix.lower() == ".mp3":
        try:
            tags = EasyID3(path)
        except ID3NoHeaderError:
            tags = EasyID3()
        tags["title"] = values["title"]
        if values["artist"]:
            tags["artist"] = values["artist"]
        if values["album"]:
            tags["album"] = values["album"]
        tags.save(path)
    elif path.suffix.lower() == ".m4a":
        tags = MP4(path)
        if tags.tags is None:
            tags.add_tags()
        tags["\xa9nam"] = [values["title"]]
        if values["artist"]:
            tags["\xa9ART"] = [values["artist"]]
        if values["album"]:
            tags["\xa9alb"] = [values["album"]]
        tags.save()
    else:
        raise ValueError(f"Unsupported audio format: {path.suffix}")
