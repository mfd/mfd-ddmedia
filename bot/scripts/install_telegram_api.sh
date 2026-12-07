#!/usr/bin/env bash
# Build the official Telegram Bot API for the server's own architecture.
set -euo pipefail
root="$(cd "$(dirname "$0")/../.." && pwd)"
sudo apt-get install -y build-essential cmake gperf libssl-dev zlib1g-dev git
build="$(mktemp -d "$root/deploy/telegram-build-XXXXXX")"
trap 'rm -rf "$build"' EXIT
git clone --recursive https://github.com/tdlib/telegram-bot-api.git "$build/source"
cmake -S "$build/source" -B "$build/build" -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX="$root/telegram-api"
cmake --build "$build/build" --target install --parallel "${BUILD_JOBS:-1}"
echo 'Telegram Bot API installed. Build can require several GB RAM; enable swap on small VPS.'
