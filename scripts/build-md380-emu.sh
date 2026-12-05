#!/usr/bin/env bash
# 编译 md380-emu（narspt/md380tools，ARM32 静态，在 arm64 上原生运行）
set -euo pipefail

DEST=${1:-/opt/md380-emu}
SRC=${MD380_SRC:-/usr/local/src/md380tools}
HERE=$(cd "$(dirname "$0")" && pwd)

need() { command -v "$1" >/dev/null 2>&1 || { echo "缺少 $1"; exit 1; }; }
need git
need make
need arm-linux-gnueabihf-gcc
need unzip

if [ ! -d "$SRC/.git" ]; then
  mkdir -p "$(dirname "$SRC")"
  git clone --depth 1 https://github.com/narspt/md380tools "$SRC"
fi

python3 "$HERE/patch-md380tools.py" "$SRC"

# 抓 firmware（Makefile 的 unzip 路径不可靠，自己解）
mkdir -p "$SRC/firmware/bin" "$SRC/firmware/dl"
if [ ! -s "$SRC/firmware/bin/D002.032.bin" ]; then
  cd "$SRC/firmware"
  ( make bin/D002.032.bin >/dev/null 2>&1 || true )
  if [ ! -s bin/D002.032.bin ]; then
    cd "$SRC/firmware"
    python3 - "$PWD" <<'PY'
import os, sys, zipfile, glob
firmware = sys.argv[1]
zips = glob.glob(os.path.join(firmware, "dl", "*.zip"))
if not zips:
    raise SystemExit("firmware zip 下载失败（检查网络）")
z = sorted(zips)[-1]
with zipfile.ZipFile(z) as zf:
    names = [n for n in zf.namelist()
             if n.lower().endswith(".bin") and "__MACOSX" not in n]
    if not names:
        raise SystemExit("zip 里没有 .bin: %s" % z)
    name = names[0]
    out = os.path.join(firmware, "bin", "D002.032.bin")
    with zf.open(name) as src, open(out, "wb") as dst:
        dst.write(src.read())
    print("extracted %s -> %s" % (name, out))
PY
  fi
fi

cd "$SRC/emulator"
make clean >/dev/null 2>&1 || true
make
install -d "$DEST"
install -m 0755 md380-emu "$DEST/md380-emu"
echo "md380-emu installed to $DEST/md380-emu"
file "$DEST/md380-emu"
