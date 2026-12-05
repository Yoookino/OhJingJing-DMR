#!/usr/bin/env bash
#
# DMR AI Gateway 一键安装（VPS 侧）
#
#   sudo ./install.sh                 # 交互式
#   sudo INSTALL_ENV=./install.env ./install.sh   # 从文件读参数
#   sudo ./install.sh --no-build      # 跳过 HBlink/DMRBot/md380-emu 编译
#
# 可选参数（也可以写在 install.env 里）：
#   CALLSIGN HOTSPOT_DMR_ID BOT_DMR_ID PRIVATE_TG VPS_PUBLIC_IP
#   HBLINK_PASSPHRASE WEB_PASSWORD
#   LLM_BASE_URL LLM_API_KEY LLM_MODEL
#   ALIYUN_ACCESS_KEY_ID ALIYUN_ACCESS_KEY_SECRET ALIYUN_NLS_APPKEY
#   FISH_API_KEY FISH_REFERENCE_ID FISH_MODEL
#
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
SRC_ROOT=${SRC_ROOT:-/usr/local/src}
BUILD=1
FORCE=0

for a in "$@"; do
  case "$a" in
    --no-build) BUILD=0 ;;
    --force) FORCE=1 ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
  esac
done

if [ -r "${INSTALL_ENV:-$ROOT/install.env}" ]; then
  set -a
  # shellcheck disable=SC1090
  . "${INSTALL_ENV:-$ROOT/install.env}"
  set +a
fi

CALLSIGN=${CALLSIGN:-}
HOTSPOT_DMR_ID=${HOTSPOT_DMR_ID:-}
BOT_DMR_ID=${BOT_DMR_ID:-7654321}
PRIVATE_TG=${PRIVATE_TG:-114514}
HBLINK_PORT=${HBLINK_PORT:-54000}
WEB_PORT=${WEB_PORT:-8080}

c_ok=$'\033[32m'; c_warn=$'\033[33m'; c_err=$'\033[31m'; c_off=$'\033[0m'
step() { printf "\n${c_ok}==>${c_off} %s\n" "$*"; }
warn() { printf "${c_warn}[warn]${c_off} %s\n" "$*"; }
die()  { printf "${c_err}[err]${c_off} %s\n" "$*" >&2; exit 1; }

[ "$(id -u)" = "0" ] || die "请用 root 或 sudo 运行"
[ -f "$ROOT/opt/dmrbot.py" ] || die "请在仓库根目录运行 install.sh"

# ---------------------------------------------------------------- 参数
if [ -z "$VPS_PUBLIC_IP" ]; then
  VPS_PUBLIC_IP=$(curl -4 -fsS -m 8 https://api.ipify.org 2>/dev/null || true)
fi
[ -n "$VPS_PUBLIC_IP" ] || die "无法探测公网 IP，请设置 VPS_PUBLIC_IP"

if [ -t 0 ]; then
  [ -n "$CALLSIGN" ] || read -r -p "呼号（如 N0CALL）: " CALLSIGN
  [ -n "$HOTSPOT_DMR_ID" ] || read -r -p "热点 DMR ID（7 位）: " HOTSPOT_DMR_ID
  read -r -p "机器人 DMR ID [$BOT_DMR_ID]: " _x; BOT_DMR_ID=${_x:-$BOT_DMR_ID}
fi
[ -n "$CALLSIGN" ] || die "缺少 CALLSIGN"
[ -n "$HOTSPOT_DMR_ID" ] || die "缺少 HOTSPOT_DMR_ID"
[ ${#BOT_DMR_ID} -le 8 ] || die "BOT_DMR_ID 必须是 7 位"

HBLINK_PASSPHRASE=${HBLINK_PASSPHRASE:-$(openssl rand -base64 24 | tr -d '/+=\n' | cut -c1-32)}
WEB_PASSWORD=${WEB_PASSWORD:-$(openssl rand -base64 12 | tr -d '/+=\n' | cut -c1-16)}

step "参数：VPS=$VPS_PUBLIC_IP  CALLSIGN=$CALLSIGN  HOTSPOT=$HOTSPOT_DMR_ID  BOT=$BOT_DMR_ID  TG=$PRIVATE_TG"

# ---------------------------------------------------------------- 1. 依赖
step "安装系统依赖"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
PKGS="git build-essential python3 python3-venv python3-dev ffmpeg curl jq ufw fail2ban \
ca-certificates unzip gcc-arm-linux-gnueabihf libc6-dev-armhf-cross"
apt-get install -y -qq $PKGS

ARCH=$(uname -m)
case "$ARCH" in
  aarch64|armv7l|armv8l) MD380_PREFIX="" ;;
  *)
    apt-get install -y -qq qemu-user-static
    MD380_PREFIX="/usr/bin/qemu-arm-static "
    ;;
esac

timedatectl set-timezone "${VPS_TIMEZONE:-Asia/Shanghai}" || true
timedatectl set-ntp true || true

# ---------------------------------------------------------------- 2. 用户与目录
step "创建用户与目录"
id dmrbot >/dev/null 2>&1 || useradd -m -s /bin/bash dmrbot
passwd -l dmrbot >/dev/null 2>&1 || true
mkdir -p /opt/hblink3 /opt/dmrbot /opt/md380-emu /opt/dmrweb \
         /etc/hblink3 /etc/dmrbot /etc/dmrweb \
         /var/log/hblink3 /var/log/dmrbot /var/lib/dmrweb/backups \
         /var/lib/dmrbot/conv /var/lib/dmrbot/profiles \
         /var/lib/dmrweb/ssh
chown -R dmrbot:dmrbot /opt/hblink3 /opt/dmrbot /opt/md380-emu /opt/dmrweb \
         /etc/hblink3 /etc/dmrbot /etc/dmrweb \
         /var/log/hblink3 /var/log/dmrbot /var/lib/dmrweb /var/lib/dmrbot
chmod 700 /etc/hblink3 /etc/dmrbot /etc/dmrweb /var/lib/dmrweb /var/lib/dmrbot

# ---------------------------------------------------------------- 3. 配置
step "写入配置"
if [ -f /etc/dmrbot/dmrbot.env ] && [ "$FORCE" = "0" ]; then
  warn "/etc/dmrbot/dmrbot.env 已存在，保留原文件（--force 覆盖）"
else
  python3 - "$ROOT" <<'PY'
import os, re, sys
root = sys.argv[1]
src = open(os.path.join(root, "config/dmrbot.env.example"), encoding="utf-8").read()
sub = {
    "CHANGE_ME_VPS_IP": os.environ["VPS_PUBLIC_IP"],
    "CHANGE_ME_CALLSIGN": os.environ["CALLSIGN"],
    "CHANGE_ME_HOTSPOT_ID": os.environ["HOTSPOT_DMR_ID"],
    "CHANGE_ME_BOT_ID": os.environ["BOT_DMR_ID"],
    "CHANGE_ME_STRONG": os.environ["HBLINK_PASSPHRASE"],
}
# provider 凭据（有就填，没有保持 CHANGE_ME，稍后在 Web 里补）
for k in ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL", "LLM_REASONING_EFFORT",
          "ALIYUN_ACCESS_KEY_ID", "ALIYUN_ACCESS_KEY_SECRET", "ALIYUN_NLS_APPKEY",
          "FISH_API_KEY", "FISH_REFERENCE_ID", "FISH_MODEL"):
    v = os.environ.get(k)
    if v:
        src = re.sub(r"(?m)^%s=.*$" % re.escape(k), "%s=%s" % (k, v), src)
for a, b in sub.items():
    src = src.replace(a, b)
src = src.replace("^PRIVATE_TG=.*$", "PRIVATE_TG=%s" % os.environ["PRIVATE_TG"])
src = re.sub(r"(?m)^PRIVATE_TG=.*$", "PRIVATE_TG=%s" % os.environ["PRIVATE_TG"], src)
src = re.sub(r"(?m)^HBLINK_PORT=.*$", "HBLINK_PORT=%s" % os.environ["HBLINK_PORT"], src)
open("/etc/dmrbot/dmrbot.env", "w", encoding="utf-8").write(src)
PY
fi
install -o dmrbot -g dmrbot -m 600 "$ROOT/config/system_prompt.txt" /etc/dmrbot/system_prompt.txt

python3 - "$ROOT" <<'PY'
import os, sys
root = sys.argv[1]
tpl = open(os.path.join(root, "config/hblink.cfg.template"), encoding="utf-8").read()
for k, v in {
    "__HOTSPOT_ID__": os.environ["HOTSPOT_DMR_ID"],
    "__BOT_ID__": os.environ["BOT_DMR_ID"],
    "__TG__": os.environ["PRIVATE_TG"],
    "__PORT__": os.environ["HBLINK_PORT"],
    "__PASSPHRASE__": os.environ["HBLINK_PASSPHRASE"],
}.items():
    tpl = tpl.replace(k, v)
open("/etc/hblink3/hblink.cfg", "w", encoding="utf-8").write(tpl)
PY
chown dmrbot:dmrbot /etc/hblink3/hblink.cfg /etc/dmrbot/dmrbot.env
chmod 600 /etc/hblink3/hblink.cfg /etc/dmrbot/dmrbot.env

# ---------------------------------------------------------------- 4. 编译
if [ "$BUILD" = "1" ]; then
  step "编译 HBlink3"
  if [ ! -d /opt/hblink3/.git ]; then
    rm -rf /opt/hblink3/* 2>/dev/null || true
    sudo -u dmrbot git clone -q https://github.com/n0mjs710/hblink3 /opt/hblink3
  fi
  sudo -u dmrbot python3 -m venv /opt/hblink3/venv
  sudo -u dmrbot /opt/hblink3/venv/bin/pip install -q --upgrade pip
  sudo -u dmrbot /opt/hblink3/venv/bin/pip install -q -r /opt/hblink3/requirements.txt

  step "编译 md380-emu（源码）"
  bash "$ROOT/scripts/build-md380-emu.sh" /opt/md380-emu

  step "编译 DMRBot（含补丁）"
  bash "$ROOT/scripts/build-dmrbot.sh" /opt/dmrbot
else
  step "跳过编译（--no-build）"
fi

# ---------------------------------------------------------------- 5. Python 依赖
step "安装 Python 依赖"
sudo -u dmrbot python3 -m venv /opt/dmrbot/venv
sudo -u dmrbot /opt/dmrbot/venv/bin/pip install -q --upgrade pip
sudo -u dmrbot /opt/dmrbot/venv/bin/pip install -q requests

install -o dmrbot -g dmrbot -m 755 "$ROOT/opt/dmrbot.py" /opt/dmrbot/dmrbot.py
install -o dmrbot -g dmrbot -m 755 "$ROOT/opt/profile_extract.py" /opt/dmrbot/profile_extract.py
install -o dmrbot -g dmrbot -m 750 "$ROOT/opt/run-dmrbot.sh" /opt/dmrbot/run-dmrbot.sh
install -d -o dmrbot -g dmrbot /opt/dmrbot/test
install -o dmrbot -g dmrbot -m 755 "$ROOT/test/dmr_loopback.py" /opt/dmrbot/test/dmr_loopback.py

# 提示音（阻塞式生成，失败则退回 600Hz）
if [ -f /etc/dmrbot/dmrbot.env ] && [ ! -s /opt/dmrbot/unavailable.wav ]; then
  ffmpeg -y -loglevel error -f lavfi -i "sine=frequency=600:duration=1" \
    -ar 8000 -ac 1 -sample_fmt s16 -c:a pcm_s16le /opt/dmrbot/unavailable.wav || true
  chown dmrbot:dmrbot /opt/dmrbot/unavailable.wav || true
fi

# ---------------------------------------------------------------- 6. systemd
step "安装 systemd 单元"
sed "s#^ExecStart=.*#ExecStart=${MD380_PREFIX}/opt/md380-emu/md380-emu -s 2470#" \
  "$ROOT/systemd/md380-emu.service" > /etc/systemd/system/md380-emu.service
install -m 644 "$ROOT/systemd/hblink3.service" /etc/systemd/system/hblink3.service
install -m 644 "$ROOT/systemd/dmrbot.service" /etc/systemd/system/dmrbot.service
install -m 644 "$ROOT/systemd/dmrweb.service" /etc/systemd/system/dmrweb.service
install -m 440 "$ROOT/systemd/dmrweb.sudoers" /etc/sudoers.d/dmrweb
visudo -c >/dev/null

# ---------------------------------------------------------------- 7. Web
step "部署 Web 管理端"
rm -rf /opt/dmrweb/templates /opt/dmrweb/static
cp -a "$ROOT/opt/web/." /opt/dmrweb/
chown -R dmrbot:dmrbot /opt/dmrweb
[ -x /opt/dmrweb/venv/bin/python ] || python3 -m venv /opt/dmrweb/venv
/opt/dmrweb/venv/bin/pip install -q --upgrade pip
/opt/dmrweb/venv/bin/pip install -q flask
chown -R dmrbot:dmrbot /opt/dmrweb/venv

printf 'DMRWEB_PASSWORD=%s\n' "$WEB_PASSWORD" > /etc/dmrweb/web.env
chown dmrbot:dmrbot /etc/dmrweb/web.env
chmod 600 /etc/dmrweb/web.env
if [ ! -s /etc/dmrweb/auth.json ] || [ "$FORCE" = "1" ]; then
  sudo -u dmrbot DMRWEB_NEW_PASSWORD="$WEB_PASSWORD" \
    /opt/dmrweb/venv/bin/python /opt/dmrweb/app.py --set-password >/dev/null
fi

# VPS -> 热点 的 SSH key
if [ ! -f /var/lib/dmrweb/ssh/id_ed25519 ]; then
  ssh-keygen -t ed25519 -N "" -f /var/lib/dmrweb/ssh/id_ed25519 -q
fi
chown -R dmrbot:dmrbot /var/lib/dmrweb/ssh
chmod 700 /var/lib/dmrweb/ssh
chmod 600 /var/lib/dmrweb/ssh/id_ed25519

# ---------------------------------------------------------------- 8. 防火墙/日志
step "配置防火墙与日志"
ufw default deny incoming >/dev/null
ufw default allow outgoing >/dev/null
ufw allow 22/tcp >/dev/null
ufw allow "${HBLINK_PORT}/udp" >/dev/null
ufw allow from 100.64.0.0/10 to any port "$WEB_PORT" proto tcp >/dev/null
ufw --force enable >/dev/null
mkdir -p /etc/systemd/journald.conf.d
printf "[Journal]\nMaxRetentionSec=7day\nSystemMaxUse=500M\n" \
  > /etc/systemd/journald.conf.d/99-retention.conf
systemctl restart systemd-journald
systemctl enable --now fail2ban >/dev/null 2>&1 || true

# ---------------------------------------------------------------- 9. 启动
step "启动服务"
systemctl daemon-reload
systemctl enable --now hblink3 md380-emu dmrbot dmrweb
sleep 4
systemctl is-active hblink3 md380-emu dmrbot dmrweb || true
ss -lunp | grep -E "54000|2470" || warn "端口未监听，查看 journalctl"

# ---------------------------------------------------------------- 10. 汇总
cat <<EOF

${c_ok}安装完成${c_off}

  Web 管理端 : http://${VPS_PUBLIC_IP}:${WEB_PORT}   （仅 Tailscale 网段可达）
  管理员密码 : ${WEB_PASSWORD}

  HBlink      : ${VPS_PUBLIC_IP}:${HBLINK_PORT}/udp
  HBlink 密码 : ${HBLINK_PASSPHRASE}
  机器人 ID   : ${BOT_DMR_ID}
  私有 TG     : ${PRIVATE_TG}

  热点接入：在 WPSD 新建 Custom DMR Network 指向 ${VPS_PUBLIC_IP}:${HBLINK_PORT}
           密码用上面的 HBlink 密码，Id 填 ${HOTSPOT_DMR_ID}
  热点管理：把本机公钥加到热点后，在 Web「热点」页填地址即可
    sudo cat /var/lib/dmrweb/ssh/id_ed25519.pub

  提醒：API Key 若仍是 CHANGE_ME，请在 Web「Provider」页补齐。
        配置文件：/etc/dmrbot/dmrbot.env（600）
EOF

if grep -q "CHANGE_ME" /etc/dmrbot/dmrbot.env; then
  warn "dmrbot.env 里还有未填的 CHANGE_ME，语音链路会失败"
fi
