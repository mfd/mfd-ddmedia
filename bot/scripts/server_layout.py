"""Shared layout operations for installation, relocation and migration (no credentials printed)."""
from __future__ import annotations
import argparse
import os
import pwd
import re
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LEGACY = {
    'media-bot-app': 'bot', 'media-bot-data': 'data', 'media-bot-deploy': 'deploy',
    'media-bot-venv': 'venv', 'media-bot-api-bin': 'telegram-api/bin',
    'media-bot-api-data': 'telegram-api/data', 'media-bot-api-root': 'telegram-api/root',
    'media-bot-api-tmp': 'telegram-api/tmp', '.config/media-bot/tls': 'config/tls',
}

def replacements(old_home: Path, new_root: Path) -> dict[str, str]:
    return {str(old_home / old): str(new_root / new) for old, new in LEGACY.items()} | {
        str(old_home / '.config/youtube-bot/secrets.env'): str(new_root / 'secrets.env'),
        str(old_home / 'media-bot-app/secrets.env'): str(new_root / 'secrets.env'),
    }

def rewrite(value: str, mapping: dict[str, str]) -> str:
    for old, new in sorted(mapping.items(), key=lambda pair: len(pair[0]), reverse=True):
        value = value.replace(old, new).replace(old.replace('/', '\\/'), new.replace('/', '\\/'))
    return value

def rewrite_database(path: Path, mapping: dict[str, str]) -> None:
    if not path.exists(): return
    db = sqlite3.connect(path)
    with db:
        for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall():
            quote = lambda name: '"' + name.replace('"', '""') + '"'
            columns = db.execute(f'PRAGMA table_info({quote(table)})').fetchall()
            for col in columns:
                name = quote(col[1])
                for old, new in sorted(mapping.items(), key=lambda pair: len(pair[0]), reverse=True):
                    db.execute(f'UPDATE {quote(table)} SET {name}=replace({name}, ?, ?) '
                               f"WHERE typeof({name})='text' AND instr({name}, ?) > 0", (old,new,old))
        if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            raise RuntimeError('SQLite integrity check failed')
    db.close()

def configure(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for name in ['data', 'deploy', 'telegram-api/bin', 'telegram-api/data', 'telegram-api/root', 'telegram-api/tmp', 'config/tls']:
        path = root / name
        path.mkdir(parents=True, exist_ok=True)
        path.chmod(0o700)
    env = root / 'secrets.env'
    if not env.exists():
        text = (root / 'config.example.env').read_text()
        for key, value in {'DATA_DIR':root/'data', 'TLS_CERT_FILE':root/'config/tls/fullchain.pem',
                           'TLS_KEY_FILE':root/'config/tls/privkey.pem'}.items():
            text = re.sub(rf'(?m)^{key}=.*$', f'{key}={value}', text)
        fd = os.open(env, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, 'w') as stream: stream.write(text)
    env.chmod(0o600)
    (root / 'deploy/systemd').mkdir(exist_ok=True)
    account = pwd.getpwuid(os.getuid())
    base = f'''[Unit]
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User={account.pw_name}
Group={__import__('grp').getgrgid(account.pw_gid).gr_name}
EnvironmentFile={env}
Environment=BOT_ENV_FILE={env}
Environment=PYTHONUNBUFFERED=1
Environment=PATH={root}/venv/bin:/usr/local/bin:/usr/bin:/bin
Restart=always
RestartSec=5
NoNewPrivileges=true
ProtectSystem=full
'''
    bot = base + f'''WorkingDirectory={root}/bot
ExecStart={root}/venv/bin/python {root}/bot/main.py
ReadWritePaths={root}/data {env}
PrivateTmp=true

[Install]
WantedBy=multi-user.target
'''
    api = base + f'''Environment=LD_LIBRARY_PATH={root}/telegram-api/root/usr/lib:{root}/telegram-api/root/lib
WorkingDirectory={root}/telegram-api/data
ExecStart={root}/telegram-api/bin/telegram-bot-api --local --http-ip-address=127.0.0.1 --http-port=8081 --dir={root}/telegram-api/data --temp-dir={root}/telegram-api/tmp
ReadWritePaths={root}/telegram-api/data {root}/telegram-api/tmp

[Install]
WantedBy=multi-user.target
'''
    for name, text in [('media-bot.service',bot), ('telegram-bot-api.service',api)]:
        (root/'deploy/systemd'/name).write_text(text)

if __name__ == '__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('command', choices=['configure', 'rewrite'])
    parser.add_argument('--root', type=Path, default=ROOT)
    parser.add_argument('--old-root', type=Path)
    parser.add_argument('--legacy-home', type=Path)
    args=parser.parse_args()
    if args.command=='configure': configure(args.root)
    else:
        mapping = replacements(args.legacy_home, args.root) if args.legacy_home else {str(args.old_root):str(args.root)}
        env=args.root/'secrets.env'
        env.write_text(rewrite(env.read_text(),mapping)); env.chmod(0o600)
        rewrite_database(args.root/'data/jobs.sqlite3',mapping)
