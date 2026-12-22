"""Summarize transcript text via the dedicated Modal worker."""
from __future__ import annotations

import asyncio
import json

import aiohttp

from .modal_http import ModalRequestError, result_url


def split_text(text: str, limit: int = 10000) -> list[str]:
    parts = []
    while len(text) > limit:
        end = text.rfind('\n', 0, limit + 1)
        if end < limit // 2:
            end = limit
        parts.append(text[:end].strip())
        text = text[end:].lstrip()
    if text.strip():
        parts.append(text.strip())
    return parts


async def request_summary(text: str, mode: str, url: str, token: str) -> str:
    if not url.startswith('https://') or not token:
        raise ModalRequestError('Саммари ещё не настроено на сервере.')
    async def request():
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, connect=30)) as session:
            headers = {'Authorization': f'Bearer {token}'}
            response = await session.post(url, json={'text': text, 'mode': mode},
                                          headers=headers, allow_redirects=False)
            try:
                current = url
                for _ in range(10):
                    if response.status != 303:
                        break
                    current = result_url(url, current, response.headers.get('Location', ''))
                    response.release()
                    response = await session.get(current, headers=headers, allow_redirects=False)
                if response.status != 200:
                    raise ModalRequestError(f'Modal вернул HTTP {response.status} при создании саммари.')
                data = bytearray()
                async for chunk in response.content.iter_chunked(16384):
                    data.extend(chunk)
                    if len(data) > 128 * 1024:
                        raise ModalRequestError('Ответ саммари слишком большой.')
                result = json.loads(data).get('summary')
                if not isinstance(result, str) or not result.strip():
                    raise ModalRequestError('Modal вернул пустое саммари.')
                return result.strip()
            finally:
                response.release()
    return await asyncio.wait_for(request(), timeout=720)


async def summarize(text: str, url: str, token: str, progress) -> str:
    parts = split_text(text)
    if not parts:
        raise ModalRequestError('Расшифровка пуста.')
    # Hierarchical reduction keeps each request within the worker limit.
    for _ in range(8):
        if len('\n\n'.join(parts)) <= 10000:
            await progress('Формирую итоговое саммари…')
            return await request_summary('\n\n'.join(parts), 'final', url, token)
        notes = []
        for index, part in enumerate(parts, 1):
            await progress(f'Конспектирую часть {index}/{len(parts)}…')
            notes.append(await request_summary(part, 'part', url, token))
        combined = '\n\n'.join(notes)
        if len(combined) >= sum(map(len, parts)):
            raise ModalRequestError('Не удалось сократить расшифровку для саммари.')
        parts = split_text(combined)
    raise ModalRequestError('Расшифровка слишком длинная для саммари.')
