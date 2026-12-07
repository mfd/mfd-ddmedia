#!/usr/bin/env bash
set -euo pipefail
root="$(cd "$(dirname "$0")/../.." && pwd)"
exec "$root/services/modal/venv/bin/python" "$root/bot/scripts/modal_cli.py" "$@"
