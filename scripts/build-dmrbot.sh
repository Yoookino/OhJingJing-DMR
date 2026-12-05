#!/usr/bin/env bash
# 编译 DMRBot（narspt/DMRBot + 本项目补丁）
set -euo pipefail

DEST=${1:-/opt/dmrbot}
SRC=${DMRBOT_SRC:-/usr/local/src/DMRBot}
HERE=$(cd "$(dirname "$0")" && pwd)

command -v gcc >/dev/null || { echo "缺少 gcc"; exit 1; }

if [ ! -d "$SRC/.git" ]; then
  mkdir -p "$(dirname "$SRC")"
  git clone --depth 1 https://github.com/narspt/DMRBot "$SRC"
fi

python3 "$HERE/patch-dmrbot.py" "$SRC/dmrbot.c"

install -d "$DEST"
gcc -O2 -w -o "$DEST/dmrbot" "$SRC/dmrbot.c"
echo "dmrbot installed to $DEST/dmrbot"
file "$DEST/dmrbot"
