#!/usr/bin/env python3
"""Run on VPS: create private HTTP secret, deploy Whisper, persist returned URL."""
from pathlib import Path
import os
import secrets
import subprocess
import sys

from dotenv import dotenv_values, set_key

ROOT = Path(__file__).resolve().parents[2]


def main() -> None:
    env_path = ROOT / 'secrets.env'
    values = dotenv_values(env_path, interpolate=False)
    os.environ.update({key: value for key, value in values.items() if value is not None})
    if not os.environ.get('MODAL_TOKEN_ID') or not os.environ.get('MODAL_TOKEN_SECRET'):
        raise SystemExit('First authorize Modal on the VPS and import credentials into secrets.env.')
    import modal
    token = values.get('MODAL_TRANSCRIBE_TOKEN') or secrets.token_urlsafe(32)
    # Persist first so reruns use the same token; never print token or pass it in argv.
    set_key(env_path, 'MODAL_TRANSCRIBE_TOKEN', token)
    env_path.chmod(0o600)
    modal.Secret.objects.create('transcriber-auth', {'API_TOKEN': token}, allow_existing=True)
    command = [str(ROOT / 'services/modal/venv/bin/modal'), 'deploy',
               str(ROOT / 'services/modal/worker/modal_transcriber.py')]
    result = subprocess.run(command, cwd=ROOT, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, timeout=1800)
    print(result.stdout)
    if result.returncode:
        raise SystemExit(result.returncode)
    # CLI output may wrap URLs across lines. Resolve the deployed function itself.
    url = modal.Cls.from_name('mfd-ddmedia-transcriber', 'Transcriber')().transcribe.get_web_url()
    if not url or not url.startswith('https://'):
        raise SystemExit('Deployed, but endpoint has no HTTPS URL.')
    set_key(env_path, 'MODAL_TRANSCRIBE_URL', url)
    env_path.chmod(0o600)
    print('Whisper deployed; URL and HTTP token saved to secrets.env. Restart the bot to apply.')


if __name__ == '__main__':
    main()
