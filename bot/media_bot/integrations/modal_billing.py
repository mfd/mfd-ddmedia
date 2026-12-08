"""Admin-only actual Modal billing summary; unavailable data is never estimated."""
from __future__ import annotations

import asyncio
import json
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path

_cache: tuple[str, float] = ('', 0)
_lock = asyncio.Lock()


def format_summary(payload: dict) -> str:
    def amount(key: str) -> str:
        value = Decimal(str(payload[key]))
        if not value.is_finite() or value < 0:
            raise ValueError('Invalid billing amount')
        return f'${value:.4f}'
    try:
        metered = amount('metered_cost')
        billed = amount('billed_cost')
    except (KeyError, ValueError, InvalidOperation):
        return 'Modal: баланс и расход недоступны через API.'
    credits = ''
    try:
        used = -Decimal(str(payload.get('adjustments', {})['credits']))
        if used.is_finite() and used >= 0:
            credits = f'Списано кредитов: ${used:.4f}\n'
    except (KeyError, TypeError, InvalidOperation):
        pass
    # Summary reports consumption/adjustments, not remaining promotional credits.
    return (f'Modal · текущий месяц:\nРасход вычислений и сервисов: {metered}\n'
            f'К оплате с учётом корректировок: {billed}\n'
            + credits +
            'Остаток кредитов: доступен в кабинете Modal.')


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
        _cache = (result + '\nДанные Modal могут обновляться с задержкой.', time.monotonic() + 300)
        return _cache[0]
