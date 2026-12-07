#!/usr/bin/env bash
# Run from ~/mfd-ddmedia on the existing server as the bot's regular user.
set -euo pipefail
root="$(cd "$(dirname "$0")/../.." && pwd)"
home_dir="$HOME"
test -d "$home_dir/media-bot-app"
test ! -e "$root/data/jobs.sqlite3"
# Prepare a new venv before stopping production. Never move an existing venv.
python3 -m venv "$root/venv"
"$root/venv/bin/pip" install -r "$root/bot/requirements.txt"
python3 -m venv "$root/services/modal/venv"
"$root/services/modal/venv/bin/pip" install modal "fastapi[standard]" python-multipart python-dotenv
sudo -v
backup="$root/deploy/relocation-backup"
mkdir -p "$backup"
chmod 700 "$root/deploy" "$backup"
systemctl cat media-bot.service > "$backup/media-bot.service"
systemctl cat telegram-bot-api.service > "$backup/telegram-bot-api.service"
# Unit files above include systemctl's filename comment, which systemd accepts.
moved=0
complete=0
rollback() {
  rm -f "$home_dir/media-bot-data/maintenance" "$root/data/maintenance"
  if (( moved && ! complete )); then
    echo 'Relocation failed. Services stopped; data and pre-migration SQLite/env are preserved in deploy/relocation-backup.' >&2
    sudo systemctl stop media-bot.service telegram-bot-api.service || true
    echo "See $root/specs/MIGRATION.md for rollback instructions." >&2
  fi
}
trap rollback EXIT
touch "$home_dir/media-bot-data/maintenance"
python3 - "$home_dir" "$root" <<'PY'
import sqlite3,sys
from pathlib import Path
home,root=map(Path,sys.argv[1:])
db=sqlite3.connect(f'file:{home}/media-bot-data/jobs.sqlite3?mode=ro',uri=True)
if db.execute("SELECT count(*) FROM jobs WHERE status IN ('queued','downloading','processing','uploading')").fetchone()[0]:
    raise SystemExit('Active jobs exist; wait for completion and rerun.')
PY
sudo systemctl stop media-bot.service telegram-bot-api.service
moved=1
python3 - "$home_dir" "$root" <<'PY'
import os,shutil,sqlite3,sys
from pathlib import Path
home,root=map(Path,sys.argv[1:])
sys.path.insert(0,str(root/'bot/scripts'))
from server_layout import LEGACY, replacements, rewrite, rewrite_database
backup=root/'deploy/relocation-backup'
source=home/'.config/youtube-bot/secrets.env'
if not source.exists(): source=home/'media-bot-app/secrets.env'
shutil.copyfile(source,backup/'secrets.env'); (backup/'secrets.env').chmod(0o600)
shutil.copyfile(source,root/'secrets.env'); (root/'secrets.env').chmod(0o600)
# Keep old code and venv for rollback until the new installation is verified.
for old,new in LEGACY.items():
    if old in {'media-bot-app','media-bot-venv'}: continue
    if old=='media-bot-deploy':
        if (home/old).exists(): shutil.move(str(home/old),str(backup/'old-deploy'))
        continue
    src=home/old; dst=root/new
    if not src.exists(): continue
    if old=='.config/media-bot/tls':
        # The parent can belong to root even when the certificate files are
        # readable. Copy now; remove the legacy directory with sudo only after
        # the new services are verified.
        shutil.copytree(src,dst,dirs_exist_ok=True)
        (dst/'privkey.pem').chmod(0o600)
        continue
    dst.parent.mkdir(parents=True,exist_ok=True)
    if dst.exists():
        if any(dst.iterdir()):
            raise RuntimeError(f'Destination not empty: {dst}')
        dst.rmdir()
    shutil.move(str(src),str(dst))
# Snapshot SQLite consistently, after both services stopped.
src=sqlite3.connect(root/'data/jobs.sqlite3')
with sqlite3.connect(backup/'jobs.sqlite3') as target: src.backup(target)
src.close()
mapping=replacements(home,root)
(root/'secrets.env').write_text(rewrite((root/'secrets.env').read_text(),mapping))
rewrite_database(root/'data/jobs.sqlite3',mapping)
PY
python3 "$root/bot/scripts/server_layout.py" configure --root "$root"
bash "$root/bot/scripts/activate_services.sh"
complete=1
echo "Relocated into $root. Old app/venv remain for rollback until validation."
echo 'Run bot/scripts/modal_cli.sh app list to use credentials from secrets.env.'
