"""Stream a private, layout-independent migration archive; never include source code."""
from __future__ import annotations
import argparse
import io
import json
import os
import platform
import tarfile
from pathlib import Path
from server_layout import ROOT, replacements, rewrite, rewrite_database

ALLOWED={'secrets.env','data','telegram-api','config','migration.json'}

def export() -> None:
    home=Path.home()
    modern=(ROOT/'data/jobs.sqlite3').exists()
    paths={'secrets.env':ROOT/'secrets.env' if modern else home/'.config/youtube-bot/secrets.env',
           'data':ROOT/'data' if modern else home/'media-bot-data',
           'telegram-api/bin':ROOT/'telegram-api/bin' if modern else home/'media-bot-api-bin',
           'telegram-api/data':ROOT/'telegram-api/data' if modern else home/'media-bot-api-data',
           'telegram-api/root':ROOT/'telegram-api/root' if modern else home/'media-bot-api-root',
           'config/tls':ROOT/'config/tls' if modern else home/'.config/media-bot/tls'}
    if not paths['secrets.env'].exists(): paths['secrets.env']=home/'media-bot-app/secrets.env'
    for key in ['secrets.env','data','telegram-api/bin','config/tls']:
        if not paths[key].exists(): raise SystemExit('Missing migration source: '+key)
    manifest=json.dumps({'home':str(home),'root':str(ROOT),'arch':platform.machine(),'layout':2}).encode()
    with tarfile.open(fileobj=__import__('sys').stdout.buffer,mode='w|gz',dereference=True) as archive:
        info=tarfile.TarInfo('migration.json'); info.size=len(manifest); info.mode=0o600
        archive.addfile(info,io.BytesIO(manifest))
        for name,path in paths.items():
            if path.exists(): archive.add(path,arcname=name)

def restore(archive_path: Path) -> None:
    if (ROOT/'data/jobs.sqlite3').exists(): raise SystemExit('Destination already has a database')
    if (ROOT/'secrets.env').exists() and (ROOT/'secrets.env').stat().st_size:
        # Installer creates an unconfigured example; do not overwrite configured credentials.
        text=(ROOT/'secrets.env').read_text()
        if any(line.startswith('BOT_TOKEN=') and line.partition('=')[2].strip() for line in text.splitlines()):
            raise SystemExit('Destination already has a BOT_TOKEN; restore into a fresh installation')
    with tarfile.open(archive_path,'r:gz') as archive:
        manifest=json.load(archive.extractfile('migration.json'))
        if manifest['arch']!=platform.machine(): raise SystemExit('Telegram API binary architecture differs')
        for member in archive.getmembers():
            parts=Path(member.name).parts
            if not parts or parts[0] not in ALLOWED or Path(member.name).is_absolute() or '..' in parts:
                raise SystemExit('Unsafe archive entry')
        archive.extractall(ROOT,filter='data')
    (ROOT/'secrets.env').chmod(0o600)
    mapping=replacements(Path(manifest['home']),ROOT)
    mapping[str(manifest['root'])]=str(ROOT)
    env=ROOT/'secrets.env'; env.write_text(rewrite(env.read_text(),mapping)); env.chmod(0o600)
    rewrite_database(ROOT/'data/jobs.sqlite3',mapping)
    (ROOT/'migration.json').unlink()

if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('command',choices=['export','import'])
    parser.add_argument('archive',nargs='?',type=Path)
    args=parser.parse_args()
    if args.command=='export': export()
    elif args.archive: restore(args.archive)
    else: parser.error('archive path required')
