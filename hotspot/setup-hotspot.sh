#!/usr/bin/env bash
# 在树莓派热点上执行：把 DMRGateway 指向 VPS，并准备 Web 远程管理
#
#   sudo ./setup-hotspot.sh --vps-ip 203.0.113.10 --port 54000 \
#        --pass 'xxxx' --hotspot-id 1234567 --tg 114514 --bot-id 7654321 \
#        [--pubkey /path/to/vps_id_ed25519.pub]
#
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
VPS_IP=""; PORT=54000; PASS=""; HOTSPOT_ID=""; TG=114514; BOT_ID="7654321"; PUBKEY=""

while [ $# -gt 0 ]; do
  case "$1" in
    --vps-ip) VPS_IP=$2; shift 2 ;;
    --port) PORT=$2; shift 2 ;;
    --pass) PASS=$2; shift 2 ;;
    --hotspot-id) HOTSPOT_ID=$2; shift 2 ;;
    --tg) TG=$2; shift 2 ;;
    --bot-id) BOT_ID=$2; shift 2 ;;
    --pubkey) PUBKEY=$2; shift 2 ;;
    -h|--help) sed -n '2,8p' "$0"; exit 0 ;;
    *) echo "未知参数 $1"; exit 1 ;;
  esac
done

[ "$(id -u)" = "0" ] || { echo "需要 root"; exit 1; }
[ -n "$VPS_IP" ] && [ -n "$PASS" ] && [ -n "$HOTSPOT_ID" ] || {
  echo "--vps-ip / --pass / --hotspot-id 必填"; exit 1; }

TS=$(date +%Y%m%d-%H%M%S)
BK=/home/pi-star/backup-$TS
mkdir -p "$BK"
cp -a /etc/dmrgateway /etc/mmdvmhost "$BK"/ 2>/dev/null || true
echo "已备份到 $BK"

python3 - "$HERE" "$VPS_IP" "$PORT" "$PASS" "$HOTSPOT_ID" "$TG" <<'PY'
import sys
here, ip, port, pw, hid, tg = sys.argv[1:7]
tpl = open(here + "/dmrgateway.template", encoding="utf-8").read()
for k, v in {"__VPS_IP__": ip, "__PORT__": port, "__PASSPHRASE__": pw,
             "__HOTSPOT_ID__": hid, "__TG__": tg}.items():
    tpl = tpl.replace(k, v)
open("/etc/dmrgateway", "w", encoding="utf-8").write(tpl)
PY

# 机器人 ID 加进 MMDVMHost 白名单
if grep -q "^WhiteList=" /etc/mmdvmhost; then
  if ! grep -q "^WhiteList=.*$BOT_ID" /etc/mmdvmhost; then
    sed -i "s/^WhiteList=\(.*\)$/WhiteList=\1,$BOT_ID/" /etc/mmdvmhost
  fi
else
  sed -i "/^\[DMR\]/a WhiteList=$HOTSPOT_ID,$BOT_ID" /etc/mmdvmhost
fi

# VPS 的公钥 → 允许免密 SSH（供 Web 管理端）
if [ -n "$PUBKEY" ] && [ -r "$PUBKEY" ]; then
  install -d -m 700 -o pi-star -g pi-star /home/pi-star/.ssh
  touch /home/pi-star/.ssh/authorized_keys
  grep -qF "$(cat "$PUBKEY")" /home/pi-star/.ssh/authorized_keys || \
    cat "$PUBKEY" >> /home/pi-star/.ssh/authorized_keys
  chown pi-star:pi-star /home/pi-star/.ssh/authorized_keys
  chmod 600 /home/pi-star/.ssh/authorized_keys
  echo "已添加 VPS 公钥"
fi

# 受限 sudo（Web 端只能重启这两个服务、读写这两个文件）
cat > /etc/sudoers.d/dmrweb <<'EOF'
pi-star ALL=(root) NOPASSWD: /usr/bin/systemctl restart dmrgateway, /usr/bin/systemctl restart mmdvmhost, /usr/bin/systemctl start dmrgateway, /usr/bin/systemctl start mmdvmhost, /usr/bin/cat /etc/dmrgateway, /usr/bin/cat /etc/mmdvmhost, /usr/bin/tee /etc/dmrgateway
EOF
chmod 440 /etc/sudoers.d/dmrweb
visudo -c >/dev/null

systemctl restart dmrgateway mmdvmhost
sleep 3
systemctl is-active dmrgateway mmdvmhost
echo "完成。回滚：cp $BK/dmrgateway /etc/dmrgateway && cp $BK/mmdvmhost /etc/mmdvmhost && systemctl restart dmrgateway mmdvmhost"
