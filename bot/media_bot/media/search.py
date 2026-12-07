"""Find concrete public tracks for Spotify fallback choices."""

from __future__ import annotations

import os
import re

import yt_dlp


def candidates(query: str, source: str) -> list[dict[str, str]]:
    query = query.strip()[:200]
    if not query:
        return []
    if source == "youtube":
        options = {"quiet": True, "no_warnings": True, "extract_flat": "in_playlist",
                   "skip_download": True, "socket_timeout": 12, "retries": 1,
                   "playlistend": 3}
        with yt_dlp.YoutubeDL(options) as ydl:
            result = ydl.extract_info("ytsearch3:" + query, download=False) or {}
        return [{"title": str(item.get("title") or "Видео")[:160],
                 "url": "https://www.youtube.com/watch?v=" + str(item["id"])}
                for item in (result.get("entries") or [])[:3]
                if item and re.fullmatch(r"[A-Za-z0-9_-]{11}", str(item.get("id") or ""))]
    if source == "yandex":
        from yandex_music import Client

        token = os.environ.get("YANDEX_MUSIC_TOKEN", "").strip()
        if not token:
            raise ValueError("Яндекс Музыка не подключена.")
        result = Client(token).init().search(query, type_="track")
        tracks = (result.tracks.results if result and result.tracks else []) or []
        found = []
        for track in tracks[:3]:
            track_id = str(getattr(track, "id", "") or "")
            if not track_id.isdigit():
                continue
            artist = ", ".join(str(artist.name) for artist in (track.artists or [])
                               if getattr(artist, "name", None))
            title = " - ".join(part for part in (artist, str(track.title or "Трек")) if part)
            found.append({"title": title[:160], "url": f"https://music.yandex.ru/track/{track_id}"})
        return found
    raise ValueError("Неизвестный источник поиска.")
