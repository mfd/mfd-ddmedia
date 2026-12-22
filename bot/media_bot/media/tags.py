"""Write music metadata into finished audio files."""

from __future__ import annotations

from pathlib import Path

from mutagen.easyid3 import EasyID3
from mutagen.id3 import APIC, ID3, ID3NoHeaderError
from mutagen.mp4 import MP4, MP4Cover


def _cover_payload(cover_path: Path | None) -> tuple[bytes, str, int] | None:
    if cover_path is None or not cover_path.is_file():
        return None
    data = cover_path.read_bytes()
    if data.startswith(b"\xff\xd8\xff"):
        return data, "image/jpeg", MP4Cover.FORMAT_JPEG
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return data, "image/png", MP4Cover.FORMAT_PNG
    return None


def audio_tag_values(info: dict, fallback_title: str) -> dict[str, str]:
    return {
        "title": str(info.get("track") or fallback_title or "media").strip(),
        "artist": str(info.get("artist") or info.get("channel") or "").strip(),
        "album": str(info.get("album") or "").strip(),
    }


def write_audio_tags(path: Path, info: dict, fallback_title: str,
                     cover_path: Path | None = None) -> None:
    values = audio_tag_values(info, fallback_title)
    cover = _cover_payload(cover_path)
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
        tags.save(path, v2_version=3)
        if cover is not None:
            data, mime, _ = cover
            id3 = ID3(path)
            id3.delall("APIC")
            id3.add(APIC(encoding=3, mime=mime, type=3, desc="", data=data))
            id3.save(path, v2_version=3)
    elif path.suffix.lower() == ".m4a":
        tags = MP4(path)
        if tags.tags is None:
            tags.add_tags()
        tags["\xa9nam"] = [values["title"]]
        if values["artist"]:
            tags["\xa9ART"] = [values["artist"]]
        if values["album"]:
            tags["\xa9alb"] = [values["album"]]
        if cover is not None:
            data, _, mp4_format = cover
            tags["covr"] = [MP4Cover(data, imageformat=mp4_format)]
        tags.save()
    else:
        raise ValueError(f"Unsupported audio format: {path.suffix}")
