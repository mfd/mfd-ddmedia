"""Isolated metadata extraction with a hard process timeout in the bot."""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.parse
import urllib.request
from urllib.parse import urlparse

from ..media.downloader import MediaError, extract_metadata
from ..media.yandex_music import fallback_search_url
from .network_guard import install_public_network_guard
from .protocol import protocol_stream


def _safe_diagnostic(value: str) -> str:
    """Return a bounded diagnostic without signed URLs, query strings or credentials."""
    value = re.sub(r"https?://[^\s\])}]+", "[url]", value)
    value = re.sub(r"(?i)\b(token|auth|key|signature|sign)=([^\s&]+)", r"\1=[redacted]", value)
    return value[:500]


def _diagnostic(exc: Exception) -> str:
    return _safe_diagnostic(f"{type(exc).__name__}: {exc}")


def _yandex_access_status(exc: Exception) -> str | None:
    """Recognize API access refusals without exposing response bodies or tokens."""
    for candidate in (exc.__cause__, exc):
        if candidate is None:
            continue
        match = re.search(r"\((401|403|451)\)(?=:)", str(candidate))
        if match:
            return match.group(1)
    return None


def _spotify_search_urls(url: str) -> tuple[str | None, str | None]:
    """Build searches from Spotify's public embed title, without requiring login."""
    endpoint = "https://open.spotify.com/oembed?" + urllib.parse.urlencode({"url": url})
    request = urllib.request.Request(endpoint, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            payload = json.loads(response.read(256_000))
        title = str(payload.get("title") or "").strip()
        author = str(payload.get("author_name") or "").strip()
        query = " ".join(part for part in (author, title) if part)
        if not query:
            return None, None
        encoded = urllib.parse.quote_plus(query)
        return (f"https://www.youtube.com/results?search_query={encoded}",
                f"https://music.yandex.ru/search?text={encoded}")
    except Exception:
        return None, None


def main() -> None:
    output = protocol_stream()
    install_public_network_guard()
    try:
        host = (urlparse(sys.argv[1]).hostname or "").lower()
        if (host in {"music.yandex.ru", "music.yandex.com", "www.music.yandex.ru", "www.music.yandex.com"}
                and not os.environ.get("YANDEX_MUSIC_TOKEN", "").strip()):
            raise MediaError("Yandex Music is not configured")
        result = {"ok": True, "info": extract_metadata(sys.argv[1])}
    except MediaError as exc:
        host = (urlparse(sys.argv[1]).hostname or "").lower()
        if host in {"music.yandex.ru", "music.yandex.com", "www.music.yandex.ru", "www.music.yandex.com"}:
            if not os.environ.get("YANDEX_MUSIC_TOKEN", "").strip():
                result = {"ok": False, "error_code": "yandex_not_configured",
                          "diagnostic": "YANDEX_MUSIC_TOKEN is not configured"}
            else:
                status = _yandex_access_status(exc)
                result = {"ok": False,
                          "error_code": "yandex_access_error" if status else "yandex_metadata_error",
                          "diagnostic": f"Yandex API HTTP {status}" if status else _safe_diagnostic(exc.diagnostic or _diagnostic(exc)),
                          "youtube_search_url": fallback_search_url(sys.argv[1])}
        elif host in {"open.spotify.com", "spotify.link"} or host.endswith(".spotify.com"):
            youtube_url, yandex_url = _spotify_search_urls(sys.argv[1])
            result = {"ok": False, "error_code": "spotify_unavailable",
                      "diagnostic": _safe_diagnostic(exc.diagnostic or _diagnostic(exc)),
                      "youtube_search_url": youtube_url,
                      "yandex_search_url": yandex_url}
        else:
            result = {"ok": False, "error": str(exc),
                      "error_code": exc.code,
                      "diagnostic": _safe_diagnostic(exc.diagnostic or _diagnostic(exc))}
    except Exception as exc:
        host = (urlparse(sys.argv[1]).hostname or "").lower()
        is_yandex = host in {"music.yandex.ru", "music.yandex.com", "www.music.yandex.ru", "www.music.yandex.com"}
        status = _yandex_access_status(exc) if is_yandex else None
        code = "yandex_access_error" if status else "yandex_metadata_error" if is_yandex else "metadata_error"
        result = {"ok": False, "error_code": code,
                  "diagnostic": f"Yandex API HTTP {status}" if status else _diagnostic(exc)}
        if is_yandex:
            result["youtube_search_url"] = fallback_search_url(sys.argv[1])
    print(json.dumps(result, ensure_ascii=False), file=output, flush=True)


if __name__ == "__main__":
    main()
