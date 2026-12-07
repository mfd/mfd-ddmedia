#!/usr/bin/env bash
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
remote="${DEPLOY_HOST:-mfd-bot}"
version="$(sed -n 's/^SCRIPT_VERSION = "\([^"]*\)"/\1/p' "$root/bot/media_bot/app.py")"
[[ "$version" =~ ^[0-9.]+$ ]] || exit 1
remote_root="$(ssh "$remote" 'printf %s "$HOME/mfd-ddmedia"')"
[[ "$remote_root" =~ ^/[A-Za-z0-9._/-]+$ ]] || exit 1
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
archive="$tmp/release-$version.tar.gz"
# Explicit entries: runtime data and secrets never enter the deployment archive.
COPYFILE_DISABLE=1 tar --exclude=__pycache__ --exclude=.DS_Store --exclude=secrets.env --exclude=.env --exclude=.venv --exclude=venv --exclude=tree.txt \
  -czf "$archive" -C "$root" bot services/modal/worker specs config.example.env README.md .gitignore
ssh "$remote" "mkdir -p '$remote_root/deploy' && chmod 700 '$remote_root/deploy'"
scp -O "$archive" "$remote:$remote_root/deploy/"
scp -O "$root/bot/deploy_remote.sh" "$remote:$remote_root/deploy/deploy-release.sh"
ssh -tt "$remote" "bash '$remote_root/deploy/deploy-release.sh' '$version'"
