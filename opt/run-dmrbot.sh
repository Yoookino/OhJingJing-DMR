#!/usr/bin/env bash
# /opt/dmrbot/run-dmrbot.sh
# 从 /etc/dmrbot/dmrbot.env 读取参数，避免密码出现在 systemd unit 里。
set -euo pipefail

ENV_FILE="${DMRBOT_ENV:-/etc/dmrbot/dmrbot.env}"
if [ -r "$ENV_FILE" ]; then
    set -a
    # shellcheck disable=SC1090
    . "$ENV_FILE"
    set +a
fi

: "${CALLSIGN:?CALLSIGN missing}"
: "${BOT_DMR_ID:?BOT_DMR_ID missing}"
: "${VPS_PUBLIC_IP:?VPS_PUBLIC_IP missing}"
: "${HBLINK_PORT:?HBLINK_PORT missing}"
: "${PRIVATE_TG:?PRIVATE_TG missing}"
: "${HBLINK_PASSPHRASE:?HBLINK_PASSPHRASE missing}"

# DMRBot 与 HBlink 同机，走回环避免云厂商公共 IP 不回环的问题
MASTER_HOST="${DMRBOT_MASTER_HOST:-127.0.0.1}"

cd /opt/dmrbot

# DMRBot 会把命令行参数暴露在 ps 里；VPS 仅允许 dmrbot/azureuser 登录。
exec /opt/dmrbot/dmrbot \
    "${CALLSIGN}" "${BOT_DMR_ID}" \
    "${MASTER_HOST}:${HBLINK_PORT}:${PRIVATE_TG}:${HBLINK_PASSPHRASE}" \
    "127.0.0.1:2470"
