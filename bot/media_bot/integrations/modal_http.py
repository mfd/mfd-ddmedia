"""Bounded Modal uploads with safe 303 result retrieval (one inference only)."""
from __future__ import annotations

import asyncio
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import aiohttp


class ModalRequestError(Exception):
    """Safe description without credentials, audio or result URLs."""


def result_url(endpoint: str, current: str, location: str) -> str:
    target = urljoin(current, location)
    original, parsed = urlsplit(endpoint), urlsplit(target)
    if (not location or parsed.scheme != 'https' or parsed.username or parsed.password
            or parsed.netloc != original.netloc or (parsed.path or '/') != (original.path or '/')):
        raise ModalRequestError('Modal вернул недопустимый адрес результата.')
    return target


async def upload_audio(path: Path, url: str, token: str, *, fields: dict[str, str] | None = None,
                       max_bytes: int = 64 * 1024**2, timeout: int = 720) -> bytes:
    if not url.startswith('https://') or not token:
        raise ModalRequestError('Не настроены HTTPS-адрес Modal и токен доступа.')
    # One overall deadline, including all 303 GETs. Never retry the POST.
    async def request() -> bytes:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, connect=30)) as session:
            with path.open('rb') as audio:
                form = aiohttp.FormData()
                for name, value in (fields or {}).items():
                    form.add_field(name, value)
                form.add_field('file', audio, filename=path.name, content_type='application/octet-stream')
                response = await session.post(url, data=form,
                                              headers={'Authorization': f'Bearer {token}'},
                                              allow_redirects=False)
                current = url
                try:
                    for _ in range(10):
                        if response.status != 303:
                            break
                        current = result_url(url, current, response.headers.get('Location', ''))
                        response.release()
                        # Same origin/path validated above; retain auth only there.
                        response = await session.get(current,
                                                     headers={'Authorization': f'Bearer {token}'},
                                                     allow_redirects=False)
                    if response.status != 200:
                        raise ModalRequestError(f'Modal вернул HTTP {response.status}. Попробуйте позже.')
                    output = bytearray()
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        if len(output) + len(chunk) > max_bytes:
                            raise ModalRequestError('Ответ Modal превысил допустимый размер.')
                        output.extend(chunk)
                    return bytes(output)
                finally:
                    response.release()

    return await asyncio.wait_for(request(), timeout=timeout)
