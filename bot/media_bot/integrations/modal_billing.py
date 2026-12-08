"""Admin-only Modal usage and calculated remaining monthly budget."""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime
from zoneinfo import ZoneInfo
from decimal import Decimal, InvalidOperation
from pathlib import Path

_cache: tuple[str, float] = ('', 0)
_lock = asyncio.Lock()


def format_summary(payload: dict) -> str:
    try:
        metered = Decimal(str(payload['metered_cost']))
        if not metered.is_finite() or metered < 0:
            raise ValueError('Invalid billing amount')
    except (KeyError, ValueError, InvalidOperation):
        return 'Modal: баланс и расход недоступны через API.'
    budget = Decimal('30')
    remaining = max(Decimal(0), budget - metered)
    today = datetime.now(ZoneInfo('Asia/Yekaterinburg'))
    return (
        f'<b>AI-models@Modal:</b>\n01-{today:%d.%m.%Y}\n'
        f'Расход вычислений и сервисов: ${metered:.4f} из ${budget}\n'
        f'Остаток: ${remaining:.2f}\n'
        '<a href="https://modal.com/settings/adobaspam2/usage">Usage &amp; billing</a>'
    )


async def billing_status(project_root: Path) -> str:
    global _cache
    async with _lock:
        if _cache[1] > time.monotonic():
            return _cache[0]
        process = None
        try:
            script = project_root / 'bot/scripts/modal_cli.sh'
            if not (project_root / 'services/modal/venv/bin/modal').is_file():
                raise OSError('Modal CLI not installed')
            process = await asyncio.create_subprocess_exec(
                'bash', str(script), 'billing', 'summary', '--json',
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            output, _ = await asyncio.wait_for(process.communicate(), timeout=12)
            if process.returncode or len(output) > 1024**2:
                raise ValueError('Billing API unavailable')
            payload = json.loads(output)
            if not isinstance(payload, dict):
                raise ValueError('Unexpected billing schema')
            result = format_summary(payload)
        except (OSError, ValueError, asyncio.TimeoutError):
            result = 'Modal: баланс и расход недоступны через API. Проверьте кабинет Modal.'
        finally:
            if process is not None and process.returncode is None:
                process.kill()
                await process.wait()
        _cache = (result, time.monotonic() + 300)
        return _cache[0]
