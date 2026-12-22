#!/usr/bin/env python3
"""Run on VPS: create private HTTP secret, deploy Whisper, persist returned URL."""
import argparse
from pathlib import Path
import os
import secrets
import subprocess
import sys

from dotenv import dotenv_values, set_key

ROOT = Path(__file__).resolve().parents[2]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--russian-quality', action='store_true')
    parser.add_argument('--worker', type=Path, default=ROOT / 'services/modal/worker/modal_transcriber.py')
    parser.add_argument('--root', type=Path, default=ROOT)
    args = parser.parse_args()
    root = args.root.resolve()
    app_name = 'mfd-ddmedia-whisper-large-v3' if args.russian_quality else 'mfd-ddmedia-whisper-large-v3-turbo'
    url_key = 'MODAL_TRANSCRIBE_RU_URL' if args.russian_quality else 'MODAL_TRANSCRIBE_URL'
    env_path = root / 'secrets.env'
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
    command = [str(root / 'services/modal/venv/bin/modal'), 'deploy',
               str(args.worker.resolve())]
    deploy_env = dict(os.environ, MFD_WHISPER_VARIANT='ru-quality' if args.russian_quality else 'turbo')
    result = subprocess.run(command, cwd=root, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, timeout=1800, env=deploy_env)
    print(result.stdout)
    if result.returncode:
        raise SystemExit(result.returncode)
    # CLI output may wrap URLs across lines. Resolve the deployed function itself.
    url = modal.Cls.from_name(app_name, 'Transcriber')().transcribe.get_web_url()
    if not url or not url.startswith('https://'):
        raise SystemExit('Deployed, but endpoint has no HTTPS URL.')
    set_key(env_path, url_key, url)
    env_path.chmod(0o600)
    print('Whisper deployed; URL and HTTP token saved to secrets.env. Restart the bot to apply.')


if __name__ == '__main__':
    main()
