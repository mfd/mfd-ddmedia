"""Bounded, escaped technical details for Telegram expandable quotations."""
from __future__ import annotations

import html
import os
import re


def safe_error_detail(value: str, limit: int = 1200) -> str:
    value = re.sub(r'\x1b\[[0-9;]*[A-Za-z]', '', value)
    for key, secret in sorted(os.environ.items(), key=lambda item: len(item[1]), reverse=True):
        if len(secret) >= 4 and re.search(r'TOKEN|SECRET|PASSWORD|COOKIE|API_HASH|PRIVATE_KEY', key, re.I):
            value = value.replace(secret, '[скрыто]')
    value = re.sub(r'(?im)\b(authorization|proxy-authorization|cookie|set-cookie)\s*[:=][^\n]*',
                   r'\1: [скрыто]', value)
    value = re.sub(r'https?://[^\s<>\"\x27]+', '[URL скрыт]', value)
    value = re.sub(r'(?i)\b([\w-]*(?:token|secret|password|signature|api[_-]?key|api[_-]?hash)[\w-]*)\s*[:=]\s*[^\s,;&]+',
                   r'\1=[скрыто]', value)
    value = re.sub(r'(?<![\w:])/(?:home|Users|tmp|private|var|etc|opt|srv|usr)/[^\s\"\x27<>]+', '[путь скрыт]', value)
    value = re.sub(r'\b[A-Za-z]:[\\/][^\s\"\x27<>]+', '[путь скрыт]', value)
    value = ''.join(character for character in value if character in '\n\t' or ord(character) >= 32)
    return value.strip()[:limit]


def error_detail(error: Exception) -> str:
    diagnostic = str(getattr(error, 'diagnostic', '') or '')
    if not diagnostic and error.__cause__ is not None:
        diagnostic = f'{type(error.__cause__).__name__}: {error.__cause__}'
    if not diagnostic and type(error).__name__ != 'MediaError':
        diagnostic = f'{type(error).__name__}: {error}'
    return safe_error_detail(diagnostic)


def error_html(error: Exception, summary: str | None = None) -> str:
    text = html.escape(safe_error_detail(str(error) if summary is None else summary))
    detail = error_detail(error)
    if detail:
        text += '\n\n<blockquote expandable>Подробности ошибки\n\n' + html.escape(detail) + '</blockquote>'
    return text
