# DMR × LLM 语音网关 — 技术文档

| 项目 | 内容 |
|---|---|
| 文档版本 | 1.0 |
| 适用代码 | `dmr-ai-gateway` |
| 读者 | 部署者、运维者 |
| 关联文档 | `docs/DESIGN.md`（设计） |

---

## 1. 概述

### 1.1 系统做什么

把 DMR 对讲机的语音接到大模型：语音 → 文字 → 回复 → 语音 → 回传电台，
并提供 Web 管理端做参数、提示词、Provider、备份、日志与热点的统一管理。

### 1.2 术语

| 术语 | 含义 |
|---|---|
| MMDVM | 数字语音调制解调器，热点板固件/协议 |
| DMRD | MMDVM 协议里的 DMR 数据帧（55 字节） |
| HBP | HomeBrew Protocol：RPTL/RPTK/RPTC/DMRD |
| AMBE+2 | DMR 使用的 2.4 kbps 声码器 |
| AMBEServer | 声码器服务接口，本项目由 md380-emu 提供 |
| TG | Talkgroup，组呼号码 |
| TS | Timeslot，DMR 时隙 |
| CC | Color Code，色码 |
| 私呼 | 点对点呼叫，目的地址是对方 DMR ID |

### 1.3 端口

| 端口 | 协议 | 位置 | 用途 | 暴露 |
|---|---|---|---|---|
| 54000 | UDP | VPS | HBlink3 master | 公网（仅 ACL 内 ID） |
| 2470 | UDP | VPS | AMBEServer | 仅本机 |
| 8080 | TCP | VPS | Web 管理端 | 仅 Tailscale 网段 |
| 22 | TCP | VPS/Pi | SSH | VPS 公网 / Pi 局域网 |
| 62031/62032 | UDP | 热点 | MMDVMHost ↔ DMRGateway | 本机 |

---

## 2. 环境要求

| 项 | 要求 |
|---|---|
| VPS | Ubuntu 22.04/24.04 或 Debian 12+；1 vCPU / 1 GB 起；公网 IPv4 |
| 架构 | arm64（推荐，声码器原生跑）或 x86_64（自动用 qemu） |
| 热点 | 树莓派 + MMDVM 板，WPSD/Pi-Star，可 SSH |
| 电台 | 可编程 DMR 机型（本项目实测 AnyTone AT-D878UV） |
| 账号 | 阿里云智能语音、LLM（默认 DeepSeek）、FishAudio |
| 组网 | Tailscale（管理端/热点远程管理） |

---

## 3. 部署

### 3.1 一键安装（VPS）

```bash
git clone <repo> dmr-ai-gateway && cd dmr-ai-gateway
cp install.env.example install.env   # 填 CALLSIGN / 两个 DMR ID / API Key
sudo ./install.sh
```

常用参数：

| 参数 | 作用 |
|---|---|
| `--no-build` | 跳过 HBlink/DMRBot/md380-emu 编译（已有二进制时） |
| `--force` | 覆盖已存在的 `dmrbot.env` 与 Web 密码 |
| `INSTALL_ENV=path` | 指定参数文件 |

安装完成后会打印：Web 地址、管理员密码、HBlink 密码、机器人 ID、TG。

`install.sh` 的 10 个步骤：

1. `apt` 安装 git/build-essential/python3-venv/ffmpeg/ufw/fail2ban/交叉编译器等
2. 建 `dmrbot` 用户与目录（`/opt/hblink3 /opt/dmrbot /opt/md380-emu /opt/dmrweb`…）
3. 渲染 `/etc/dmrbot/dmrbot.env`、`/etc/hblink3/hblink.cfg`、提示词
4. 编译 HBlink3、md380-emu（含 Python3 适配）、DMRBot（含补丁）
5. 建 Python venv 并装依赖（requests / flask）
6. 安装 systemd 单元与受限 sudoers
7. 部署 Web 管理端并初始化密码
8. UFW（22、54000/udp、8080@tailnet）与 journald 7 天
9. 启动四个服务并检查端口
10. 打印凭据与后续步骤

### 3.2 手动安装（分步）

```bash
# 依赖
sudo apt update && sudo apt install -y git build-essential python3-venv python3-dev \
  ffmpeg curl jq ufw fail2ban unzip gcc-arm-linux-gnueabihf libc6-dev-armhf-cross

# 用户与目录
sudo useradd -m -s /bin/bash dmrbot
sudo mkdir -p /opt/{hblink3,dmrbot,md380-emu,dmrweb} /etc/{dmrbot,hblink3,dmrweb}
sudo chown -R dmrbot:dmrbot /opt /etc/dmrbot /etc/hblink3 /etc/dmrweb

# 配置（从仓库模板渲染）
sudo install -m 600 config/system_prompt.txt /etc/dmrbot/system_prompt.txt
# dmrbot.env / hblink.cfg 见 §4

# 编译
sudo bash scripts/build-md380-emu.sh /opt/md380-emu
sudo bash scripts/build-dmrbot.sh /opt/dmrbot

# HBlink3
sudo -u dmrbot git clone https://github.com/n0mjs710/hblink3 /opt/hblink3
sudo -u dmrbot python3 -m venv /opt/hblink3/venv
sudo -u dmrbot /opt/hblink3/venv/bin/pip install -r /opt/hblink3/requirements.txt

# 服务
sudo cp systemd/*.service /etc/systemd/system/
sudo install -m 440 systemd/dmrweb.sudoers /etc/sudoers.d/dmrweb
sudo systemctl daemon-reload && sudo systemctl enable --now hblink3 md380-emu dmrbot dmrweb
```

### 3.3 热点侧

在热点上执行（或经 Web「热点」页在线改）：

```bash
sudo ./hotspot/setup-hotspot.sh \
  --vps-ip <VPS公网IP> --port 54000 --pass '<HBlink密码>' \
  --hotspot-id 1234567 --tg 114514 --bot-id 7654321 \
  --pubkey /path/to/vps_id_ed25519.pub
```

脚本会：备份 `/etc/dmrgateway`、`/etc/mmdvmhost` → 写入指向 VPS 的 DMRGateway 配置 →
把机器人 ID 加入 MMDVMHost 白名单 → 安装 VPS 公钥 → 写入受限 sudoers → 重启服务。

手动等价操作（WPSD）：

```ini
# /etc/dmrgateway
[General]
Primary=1
[DMR Network 1]
Enabled=1
Name=VPS-AI
Address=<VPS公网IP>
Port=54000
Local=62033
Id=1234567
Password="<HBlink密码>"
WPSD_Manual=1
TGRewrite0=1,114514,1,114514,1
TGRewrite1=2,114514,2,114514,1
PassAllPC0=1
PassAllPC1=2
```

打开 BrandMeister 网络的做法相反：把 `[DMR Network 1] Enabled=0`（保留配置以便回滚）。

### 3.4 电台编程

| 项 | 值 |
|---|---|
| 频率 | 438.800 MHz |
| Color Code | 1 |
| 时隙 | **TS2**（本套 WPSD 的 TS1 网络→射频不转发） |
| 组呼 | TX Contact = TG 114514 |
| 私呼 | 联系人加 7654321，Call Type = Private |
| Admit / In Call | Always / Always |

---

## 4. 配置参考

配置文件：`/etc/dmrbot/dmrbot.env`（600，`dmrbot:dmrbot`）。Web「参数」页可在线改。

### 4.1 站点与身份

| 键 | 默认 | 说明 |
|---|---|---|
| `VPS_PUBLIC_IP` | — | 公网 IPv4；HBlink 与热点指向它 |
| `CALLSIGN` | — | 呼号 |
| `HOTSPOT_DMR_ID` | — | 热点 ID（7 位） |
| `BOT_DMR_ID` | 7654321 | 机器人 ID（7 位，不能与热点相同） |
| `PRIVATE_TG` | 114514 | 私有组呼号 |
| `TS` / `COLOR_CODE` | 1 / 1 | 电台侧参数（DMRBot 实际跟随接收时隙） |
| `HBLINK_PORT` | 54000 | HBlink 监听端口 |
| `HBLINK_PASSPHRASE` | 随机 | 热点与机器人登录口令 |

### 4.2 LLM

| 键 | 默认 | 说明 |
|---|---|---|
| `LLM_BASE_URL` | `https://api.deepseek.com` | 任意 OpenAI 兼容端点 |
| `LLM_API_KEY` | — | 密钥 |
| `LLM_MODEL` | `deepseek-chat` | 低延迟优先；带推理的模型会慢 |
| `LLM_REASONING_EFFORT` | 空 | 若模型支持，`low` 可降延迟 |
| `LLM_MAX_TOKENS` | 800 | 含推理 token，留足 |
| `LLM_TEMPERATURE` | 0.6 | |

兼容旧键：未设置 `LLM_*` 时回落到 `DEEPSEEK_*`。

### 4.3 ASR（阿里云）

| 键 | 说明 |
|---|---|
| `ALIYUN_ACCESS_KEY_ID` / `_SECRET` | 用于创建 NLS Token |
| `ALIYUN_NLS_APPKEY` | 智能语音项目 AppKey |
| `ALIYUN_NLS_REGION` | 默认 `cn-shanghai` |
| `ALIYUN_NLS_URL` | 一句话识别 endpoint，地域需与 AppKey 一致 |
| `ASR_SAMPLE_RATE` | 8000 |

Token 自动获取并缓存于 `/run/dmrbot/nls_token.json`，提前 5 分钟刷新。

### 4.4 TTS（FishAudio）

| 键 | 默认 | 说明 |
|---|---|---|
| `FISH_API_KEY` | — | |
| `FISH_REFERENCE_ID` | — | 音色 ID |
| `FISH_MODEL` | `s3-pro-free` | `s3-pro` 更快但走付费额度 |
| `FISH_MODEL_FALLBACK` | `s3-pro-free` | 主模型 4xx 时自动回退 |
| `FISH_LATENCY` | `balanced` | `normal` / `balanced` |
| `TTS_NORMALIZE` | `volume` | `volume`（快）/ `loudnorm`（慢但稳）/ `none` |
| `TTS_GAIN_DB` | -6 | 送给声码器前的增益 |

### 4.5 人设与回复形态

| 键 | 默认 | 说明 |
|---|---|---|
| `SYSTEM_PROMPT_FILE` | `/etc/dmrbot/system_prompt.txt` | 人设文件 |
| `OWNER_ID` / `OWNER_CALLSIGN` | 1234567 / N0CALL | 判断「是不是主人」 |
| `MAX_REPLY_LINES` | 3 | 一次回复最多几条 |
| `MAX_CHARS_PER_LINE` | 120 | 每条字数上限 |
| `MAX_TX_SECONDS` | 60 | 发射音频上限 |

### 4.6 记忆与档案

| 键 | 默认 | 说明 |
|---|---|---|
| `CONV_MEMORY` | yes | 短期上下文开关 |
| `CONV_DIR` | `/var/lib/dmrbot/conv` | 每用户一个文件 |
| `CONV_TTL_MINUTES` | 30 | 过期即视为新会话 |
| `CONV_MAX_TURNS` | 6 | 带多少轮进上下文 |
| `PROFILE_DIR` | `/var/lib/dmrbot/profiles` | 长期档案 |
| `PROFILE_MAX_FACTS` / `_EVENTS` | 30 / 20 | 上限 |
| `PROFILE_EVENT_WINDOW_DAYS` | 14 | 注入未来多少天内的事件 |
| `PROFILE_EXTRACT` | yes | 异步抽取开关 |

### 4.7 HBlink 配置

`/etc/hblink3/hblink.cfg`（600）：`MODE: SERVER`、`REPEAT: True`、
`REG_ACL/SUB_ACL` 限定热点与机器人、
`TGID_TS1/TS2_ACL: PERMIT:ALL`（私呼目的地址不是 TG，必须放开；源侧仍由 SUB_ACL 把关）。

---

## 5. 运维

### 5.1 服务

```bash
systemctl status hblink3 md380-emu dmrbot dmrweb
systemctl restart dmrbot          # 改完参数/提示词
journalctl -u dmrbot -f           # ASR/LLM/TIMING/TX
```

### 5.2 健康检查

```bash
ss -lunp | grep -E '54000|2470'   # 两个 UDP 端口
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8080/login   # 200
tailscale status                  # VPS 与 Pi 在线
```

### 5.3 Web 管理端

| 页面 | 用途 |
|---|---|
| 总览 | 服务状态、重启、Tailscale、备份 |
| 参数 | 编辑 env（密钥不回显，留空不改） |
| 提示词 | 在线改人设 |
| Provider | 三家连通性测试 |
| 对话与档案 | 查看/删除某 ID 的上下文与档案 |
| 备份 | 创建/下载/恢复/删除 |
| 日志 | 三服务 journal |
| 热点 | 读写 `/etc/dmrgateway`、重启网关 |

改密码：

```bash
sudo -u dmrbot /opt/dmrweb/venv/bin/python /opt/dmrweb/app.py --set-password
```

### 5.4 备份与回滚

Web「备份」创建；或手工：

```bash
sudo tar czf /root/dmrbot-$(date +%F).tgz \
  /etc/dmrbot /etc/hblink3 /var/lib/dmrbot/profiles
```

回滚后 `systemctl restart hblink3 md380-emu dmrbot`。

### 5.5 升级

```bash
cd dmr-ai-gateway && git pull
sudo ./install.sh --no-build      # 保留现有 env
sudo bash scripts/build-dmrbot.sh /opt/dmrbot && sudo systemctl restart dmrbot
```

---

## 6. 测试与验收

### 6.1 无射频回环（推荐先做）

`test/dmr_loopback.py` 扮演热点登录 HBlink，编解码 AMBE，验证整条链路。

```bash
# 组呼：模拟电台在 TS2 对 TG114514 说话
sudo -u dmrbot /opt/dmrbot/venv/bin/python /opt/dmrbot/test/dmr_loopback.py \
  --id 1234568 --src 1234567 --ts 2 --call group \
  --wav /opt/dmrbot/test/q3.wav --wait 40

# 私呼：源 1234567 呼 7654321，机器人应私呼回 1234567
sudo -u dmrbot /opt/dmrbot/venv/bin/python /opt/dmrbot/test/dmr_loopback.py \
  --id 1234568 --src 1234567 --ts 2 --call private --dst 7654321 \
  --wav /opt/dmrbot/test/q3.wav --wait 40
```

期望输出：

```
<<< bot stream header (slot2 src=7654321 dst=114514 group)
<<< bot stream header (slot2 src=7654321 dst=1234567 private)
```

注意：测试用的虚拟热点 ID（如 1234568）必须加进 HBlink 的 `REG_ACL/SUB_ACL`，
否则登录或转发会被拒。`install.sh` 生成的白名单只含热点与机器人 ID。

### 6.2 射频验收

1. 电台 PTT 说一句完整的话（≥1.5 s）。
2. `journalctl -u dmrbot -f` 应出现 `ASR:`、`LLM[1..3]:`、`TX ready`、`TIMING`。
3. 电台听到回复；`MMDVM-*.log` 出现 `received network voice header from 7654321`。
4. 私呼测试：联系人拨 7654321，回复应以私呼形式到达。

### 6.3 验收指标

| 指标 | 目标 | 实测 |
|---|---|---|
| 端到端时延 | P95 < 5 s | 3.0–4.6 s |
| 连续成功率 | ≥90% | 回环多次均成功 |
| 断 API 行为 | 播放提示音 | 通过 |
| 断 HBlink | 60 s 内自愈 | 通过 |
| 私呼/组呼 | 各自正确 | 通过 |

---

## 7. 故障排查

### 7.1 常见现象

| 现象 | 可能原因 | 处理 |
|---|---|---|
| 54000 不通 | 云安全组/UFW | 两层都查；`ss -lunp` |
| 热点不登录 | 密码/ID/ACL | 对 `PASSPHRASE`、`REG_ACL`；看 HBlink 日志 |
| 有 rx.wav 无回复 | ASR/LLM/TTS 失败 | 看 helper 日志；Provider 页测连通 |
| tx.wav 有但电台无声 | 格式/时隙/ACL | `ffprobe`；确认 TS2；MMDVM 日志 |
| 只有一边有声音 | TS1 网络→射频缺陷 | 改用 TS2 |
| 私呼不通 | LC 未写 FLCO / ACL | 见 §8.3 |
| 机器人被踢 | 处理超过 ping 容忍 | 已调大 `PING_TIME×MAX_MISSED` |
| md380-emu 崩 | 非法帧 | systemd 拉起；用真实音频 |
| 音质差 | AMBE 本身/增益 | 调 `TTS_GAIN_DB`、缩短句子 |

### 7.2 本项目踩过的坑（重要）

**① DVSwitch 的 md380-emu 不能用**
它只实现 49-bit AMBE，不认 DMR 的 72-bit AMBE+2；且在本机 arm64 原生运行会段错误。
→ 用 `scripts/build-md380-emu.sh` 从 `narspt/md380tools` 编译，原生运行（必要时 qemu）。

**② 字节序双重交换**
md380-emu 与 DMRBot 各自 swap，叠加后 `rx.wav` 是噪声。
→ 两侧同时去掉 4 处 swap（补丁脚本已固化）。

**③ 增益过高导致削波**
原版 -15/+10 把上行推到 0 dBFS，ASR 全空。
→ 改 -6/-6（`AMBE_*_GAIN`）。

**④ TS1 网络→射频不转发**
DMRGateway 规则显示 matched，但 MMDVMHost 收不到；TS2 正常。
→ 数据面固定用 TS2。

**⑤ 私呼被当成组呼**
只改 DMRD bit6 不够，LC 的 FLCO 必须是 3。
→ `generate_header(call_type)` 写 `lc[0]=0x03`。

**⑥ 热点日志“不更新”**
Pi 无 RTC，时钟可能偏移，日志按本地日期滚动；
看到的可能是旧文件。
→ `ls -t /var/log/pi-star/MMDVM-*.log | head -1` 取最新。

**⑦ Pi 的 /tmp 只有 64 MB**
上传大文件会截断，导致 tar 解包失败。
→ 用 `/home/pi-star` 暂存。

**⑧ 树莓派 DNS 只返回 IPv6**
`tailscale.com` 解析出 AAAA，但无 IPv6 路由，安装脚本超时。
→ `curl -4` 强制 IPv4。

**⑨ 阿里云 SDK 在 Python 3.12 报 MissingTimestamp**
→ 改手工 RPC 签名（标准库 hmac/hashlib）。

---

## 8. 协议与格式附录

### 8.1 HBP 登录

| 步骤 | 包 | 说明 |
|---|---|---|
| 1 | `RPTL` + id(4) | 客户端请求登录 |
| 2 | `RPTACK` + salt(4) | 服务端挑战 |
| 3 | `RPTK` + id(4) + sha256(salt+pass)(32) | 应答 |
| 4 | `RPTACK` + id(4) | 认证通过 |
| 5 | `RPTC` + id + 配置串(294) | 客户端上报配置 |
| 6 | `RPTACK` + id(4) | 完成 |

### 8.2 DMRD 帧

见设计文档 §5.2。

### 8.3 私呼帧构造

```
buf[8..10] = 目的 ID（私呼=呼叫方，组呼=TG）
buf[15]    = slot(0x80) | private(0x40) | frametype<<4 | seq
LC[0]      = private ? 0x03 : 0x00
```

### 8.4 AMBEServer 包

| 方向 | 请求 | 应答 |
|---|---|---|
| 解码（AMBE→PCM） | `61 00 0B 01 01 48` + 9B | `61 01 42 02 00 A0` + 320B |
| 编码（PCM→AMBE） | `61 01 42 02 00 A0` + 320B | `61 00 0B 01 01 48` + 9B |
| 增益 | `61 00 03 00 4B <in> <out>` | 2B |
| RATEP | `61 00 0D 00 0A 04 31 07 54 24 00 00 00 00 00 6F 48` | 2B |

### 8.5 日志关键字

| 关键字 | 含义 |
|---|---|
| `*** RX START / RX END` | 一次收话开始/结束，附帧数 |
| `ASR:` / `LLM[n]:` / `TX ready:` | 流水线各阶段 |
| `TIMING trim=… asr=… llm=… tts=… ffmpeg=… total=…` | 分段耗时 |
| `profile updated` | 长期档案已更新 |
| `Repeater Logging in with Radio ID` | HBlink 客户端登录 |

---

## 9. 安全与合规

- Web 只对 Tailscale 网段开放；Azure NSG 不开放 8080。
- 所有密钥在 `dmrbot.env`（600）；Web 不回显；仓库 `.gitignore` 屏蔽。
- VPS sudo 只允许三个服务启停；热点 sudo 只允许两个服务与两个配置文件。
- 语音/文本会经过阿里云、LLM、FishAudio；敏感场景请改用本地模型。
- 业余无线电：仅在授权频段、低功率、私有 TG 内测试；自动发射前确认当地法规。

---

## 10. 附录

### 10.1 目录

```
/opt/hblink3         HBlink3 + venv
/opt/dmrbot          DMRBot、dmrbot.py、profile_extract.py、rx/tx.wav
/opt/md380-emu       md380-emu
/opt/dmrweb          Web 管理端 + venv
/etc/dmrbot          dmrbot.env、system_prompt.txt
/etc/hblink3         hblink.cfg
/etc/dmrweb          auth.json、secret、web.env、hotspot.json
/var/lib/dmrbot      conv/、profiles/
/var/lib/dmrweb      backups/、ssh/
```

### 10.2 文件接口

| 文件 | 说明 |
|---|---|
| `rx.wav` / `tx.wav` | 8 kHz / 16-bit / mono |
| `rx-trim.wav` | 去静音后的输入 |
| `tx_tts.audio` | TTS 原始输出 |
| `unavailable.wav` | 固定提示音（中文） |

### 10.3 常用命令

```bash
# 重编 DMRBot（改补丁后）
sudo -u dmrbot python3 scripts/patch-dmrbot.py /opt/dmrbot/src/dmrbot.c
sudo -u dmrbot gcc -O2 -w -o /opt/dmrbot/dmrbot /opt/dmrbot/src/dmrbot.c
sudo systemctl restart dmrbot

# 重编 md380-emu
sudo bash scripts/build-md380-emu.sh /opt/md380-emu && sudo systemctl restart md380-emu

# 查看某用户档案 / 清空上下文
sudo cat /var/lib/dmrbot/profiles/1234567.json
sudo rm -rf /var/lib/dmrbot/conv/*
```
