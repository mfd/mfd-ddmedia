#!/usr/bin/env bash
set -euo pipefail

# Run on your computer: bash bot/scripts/prepare_new_server.sh USER@NEW_IP
new_host="${1:?Usage: bash bot/scripts/prepare_new_server.sh USER@NEW_IP}"
script_dir="$(cd "$(dirname "$0")" && pwd)"
remote_script="/tmp/mfd-install-new-server-$(date +%s).sh"
scp "$script_dir/install_new_server.sh" "$new_host:$remote_script"
ssh -tt "$new_host" "bash '$remote_script'; result=\$?; rm -f '$remote_script'; exit \$result"
