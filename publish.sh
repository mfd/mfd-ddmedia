#!/usr/bin/env bash
set -euo pipefail

# Run on your Mac from any directory: bash /path/to/bot/publish.sh
project_dir="$(cd "$(dirname "$0")" && pwd)"
python_bin="${PUBLISH_PYTHON:-python3}"
version="$(sed -n 's/^SCRIPT_VERSION = "\([^"]*\)"/\1/p' "$project_dir/media_bot/app.py")"
if [[ ! "$version" =~ ^[0-9]{4}\.[0-9]{2}\.[0-9]{2}\.[0-9]{2}\.[0-9]{2}$ ]]; then
  echo "Cannot read a valid SCRIPT_VERSION" >&2
  exit 1
fi

remote="mfd-bot"
remote_deploy_dir="/home/aiagent/media-bot-deploy"
temporary_dir="$(mktemp -d)"
trap 'rm -rf "$temporary_dir"' EXIT
archive="$temporary_dir/media-bot-release-$version.tar.gz"

PYTHONPYCACHEPREFIX="$temporary_dir/pycache" "$python_bin" -m compileall -q "$project_dir"
if [[ -n "${PUBLISH_PYTHON:-}" ]] || "$python_bin" -c \
    'import sys; assert sys.version_info >= (3, 12); import aiogram, yt_dlp, yandex_music' >/dev/null 2>&1; then
  (cd "$project_dir" && BOT_TOKEN='123:TEST' OWNER_ID=1 DATA_DIR="$temporary_dir/test-data" \
    PYTHONPYCACHEPREFIX="$temporary_dir/pycache" "$python_bin" -m unittest discover -s tests -q)
else
  echo "Local Python cannot run this project; the full suite runs on the server staging copy before activation."
fi
tar -czf "$archive" -C "$project_dir" \
  main.py notify.py yandex_auth.py deploy.sh deploy_remote.sh publish.sh CHANGELOG.txt \
  README.md README.ru.md INSTALLATION.md AGENTS.md .gitignore bugreports_cli.py \
  config.example.env requirements.txt media_bot tests docs scripts

ssh -o ConnectTimeout=15 "$remote" "mkdir -p '$remote_deploy_dir' && chmod 700 '$remote_deploy_dir'"
scp -O -o ConnectTimeout=15 "$archive" "$remote:$remote_deploy_dir/"
scp -O -o ConnectTimeout=15 "$project_dir/deploy_remote.sh" \
  "$remote:$remote_deploy_dir/deploy_remote-$version.sh"
ssh -o ConnectTimeout=15 -tt "$remote" \
  "bash '$remote_deploy_dir/deploy_remote-$version.sh' '$version'"
