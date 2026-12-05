# DMR × LLM 语音网关 — 设计文档

| 项目 | 内容 |
|---|---|
| 文档版本 | 1.0 |
| 对应代码 | `dmr-ai-gateway`（commit `e235e45` 及之后） |
| 读者 | 维护者、二次开发者、需要评估方案的人 |
| 关联文档 | `docs/TECHNICAL.md`（部署运维） |

---

## 1. 背景与目标

### 1.1 要解决的问题

业余 DMR 对讲机的语音是 2.4 kbps 的 AMBE+2 编码，无法直接送进语音识别和大模型。
本项目把「电台 → 热点 → 公网 → 大模型 → 回传电台」整条链路在一个 VPS 上自建完成，
不依赖 BrandMeister 等公共网络，并提供一个可远程运维的 Web 管理端。

### 1.2 目标

| 编号 | 目标 | 验收口径 |
|---|---|---|
| G1 | 电台按下 PTT 后能听到 AI 的语音回复 | 射频闭环，可懂 |
| G2 | 端到端时延可控 | 松 PTT 到开始发射 P95 < 5 s（实测 3–4.6 s） |
| G3 | 私呼/组呼都能工作 | 私呼回呼叫方 ID，组呼回 TG114514 |
| G4 | 按用户隔离记忆 | 短期上下文 + 长期档案，互不串台 |
| G5 | 可远程运维 | Web 端完成参数/提示词/Provider/备份/日志/热点操作 |
| G6 | 可复现部署 | 一个新 VPS 执行 `install.sh` 即可 |

### 1.3 非目标

- 不接入 BrandMeister / DMR+ / TGIF / FreeDMR 等公网 DMR 网络。
- 不做多人会议、跨模式转码（D-Star/YSF/P25/NXDN）。
- 不做公网开放的 AI 对讲服务；只服务授权用户与私有 TG。
- 不在热点（Pi Zero 2W）上跑推理或声码器。
- 不承诺商业 SLA。

### 1.4 约束

- 热点固件与板型可能不一致（实测 `MMDVM_HS_Dual_Hat-v1.5.2` 跑在单工板上）。
- 本套 WPSD 的 DMRGateway **TS1 网络→射频不转发**，因此数据面默认使用 TS2。
- 热点是无 RTC 的树莓派，日志日期可能错位（详见技术文档排障章）。
- 语音要经过阿里云 / DeepSeek / FishAudio，敏感内容需自行评估。

---

## 2. 需求

### 2.1 功能需求

| 编号 | 需求 | 实现位置 |
|---|---|---|
| FR-1 | 接收 DMR 语音并解为 8 kHz PCM | DMRBot + md380-emu |
| FR-2 | 语音转文字 | `dmrbot.py` → 阿里云 NLS |
| FR-3 | 生成简短口语化回复 | `dmrbot.py` → OpenAI 兼容 LLM |
| FR-4 | 回复合成语音并转 8 kHz | FishAudio → ffmpeg |
| FR-5 | 按呼叫类型回复（私呼/组呼） | DMRBot 补丁 |
| FR-6 | 按 DMR ID 保存上下文与长期档案 | `dmrbot.py` + `profile_extract.py` |
| FR-7 | 可切换/新增 LLM、TTS provider | env + Web Provider 页 |
| FR-8 | 在线改提示词、参数 | Web |
| FR-9 | 备份与回滚 | Web + `make_backup/restore` |
| FR-10 | 远程管理热点配置 | Web → SSH → 热点 |
| FR-11 | 一键部署 | `install.sh` |
| FR-12 | 无射频条件下的链路测试 | `test/dmr_loopback.py` |

### 2.2 非功能需求

| 类别 | 要求 | 设计手段 |
|---|---|---|
| 时延 | P95 < 5 s | 去固定等待、低延迟模型、轻量转码（见 §8） |
| 可用性 | 单组件崩溃可自愈 | systemd `Restart=always`；DMRBot 60 s 重连 |
| 隔离 | 用户记忆互不可见 | 按 DMR ID 分文件，目录 700 / 文件 600 |
| 安全 | 管理端不暴露公网 | UFW 只放行 100.64.0.0/10 → 8080；Azure NSG 不开 8080 |
| 最小权限 | 服务不以 root 运行 | `dmrbot` 用户 + 受限 sudoers |
| 可维护 | 改人设不改代码 | 提示词独立文件 |
| 可复现 | 新机器可重建 | 脚本化编译与打补丁 |

---

## 3. 总体设计

### 3.1 拓扑

```
┌────────────┐  DMR 射频   ┌──────────────────────────────┐
│  DMR 电台  │ ──────────► │ 热点：Pi Zero 2W + MMDVM 板   │
│ 1234567    │ ◄────────── │ WPSD: MMDVMHost → DMRGateway │
└────────────┘  438.800    └──────────────┬───────────────┘
                  CC1/TS2                  │ UDP 54000（Pi 主动出站）
                                           ▼
                            ┌──────────────────────────────┐
                            │ VPS（Azure japaneast, arm64） │
                            │                              │
                            │  HBlink3 :54000/udp          │
                            │     ▲            ▲           │
                            │     │            │           │
                            │  DMRBot      dmrweb :8080    │
                            │  (7654321)   （Tailscale 内） │
                            │     │                        │
                            │  md380-emu :2470/udp         │
                            │     │                        │
                            │  dmrbot.py                   │
                            │   ├ 阿里云 ASR               │
                            │   ├ LLM（OpenAI 兼容）        │
                            │   └ FishAudio TTS            │
                            └──────────────────────────────┘
```

### 3.2 组件职责

| 组件 | 运行位置 | 职责 | 失败影响 |
|---|---|---|---|
| MMDVMHost | 热点 | 与 modem 串口通信，收发 DMR 帧 | 射频全断 |
| DMRGateway | 热点 | 把 DMR 帧路由到 VPS，改写 TG | 不连 VPS |
| HBlink3 | VPS | 私有 master，在热点与机器人之间转发 DMRD | 全链路断 |
| DMRBot | VPS | MMDVM 客户端；AMBE↔PCM；调用 helper | 无回复 |
| md380-emu | VPS | AMBEServer：AMBE+2 ↔ PCM | 无语音 |
| dmrbot.py | VPS | ASR→LLM→TTS 流水线、记忆 | 播放失败提示音 |
| dmrweb | VPS | 管理端 | 不影响语音 |
| Tailscale | VPS+Pi | 组网，供 Web 访问热点 | 管理端不可用 |

### 3.3 数据流

**上行（人说话）**

```
PTT → AMBE 72bit/20ms → 热点解调 → DMRD(55B) → DMRGateway
   → HBlink3(REPEAT) → DMRBot → 每 3×9B 打包 → md380-emu 解码
   → rx.wav(8k/16bit/mono) → dmrbot.py
```

**下行（AI 说话）**

```
LLM 文本 → FishAudio WAV → ffmpeg 转 8k → tx.wav
   → DMRBot 每 20ms 读 320B → md380-emu 编码 AMBE
   → DMRD(55B) → HBlink3 → DMRGateway → MMDVMHost → 射频
```

### 3.4 部署形态

- 单机 VPS 承载数据面与管理面；无外部数据库，状态全在文件系统。
- 热点只做射频网关，不跑任何业务逻辑。
- 管理面通过 Tailscale 组网，不占用公网端口。

---

## 4. 关键设计决策（ADR）

### ADR-1 自建 HBlink3，而不是接 BrandMeister

- **理由**：BM 不允许私接机器人，且公网 TG 有他人流量与规则限制；自建 master 可完全控制 ACL 与时隙。
- **代价**：需要自己维护 master 与安全组。
- **结论**：采用 `n0mjs710/hblink3` 的 `MODE: SERVER`，只放行热点与机器人两个 ID。

### ADR-2 声码器部署在 VPS，且从源码编译

- **理由**：热点性能不足；VPS 需要 AMBE 编解码。
- **关键发现**：DVSwitch 预编译包只支持 49-bit AMBE，不识别 DMR 的 72-bit AMBE+2，
  且在本机 arm64 上原生运行会段错误。
- **结论**：编译 `narspt/md380tools` 的 emulator（ARM32 静态），
  在本机 arm64 上**原生执行**（AArch32 兼容），必要时退回 `qemu-arm-static`。
- **代价**：构建脚本需要先做 Python3 适配（见 `scripts/patch-md380tools.py`）。

### ADR-3 字节序与增益由两端约定，不各自猜测

- **理由**：AMBEServer 与 DMRBot 各自做了 byte-swap，叠加后 rx.wav 变成噪声。
- **结论**：统一约定 AMBEServer 与 DMRBot 之间传**小端 PCM**，
  删掉两侧共 4 处 swap；增益改为 -6/-6（原 -15/+10 会把上行推到 0 dBFS 削波，ASR 全空）。
- **影响**：任何一方单独升级都会破坏音频，需在文档中固化该约定。

### ADR-4 回复时隙跟随接收时隙

- **理由**：原版 DMRBot 固定 `0x80`（TS2）。电台若配 TS1 会听不到。
- **结论**：接收时记录 `rx_slot`，header/voice/terminator 全部复用；
  电台用哪个时隙，回复就走哪个时隙。
- **现状**：由于 DMRGateway 的 TS1 网络→射频缺陷，实际使用 TS2。

### ADR-5 私呼/组呼自动判别

- **理由**：用户既可能组呼 TG114514，也可能私呼机器人。
- **结论**：按 DMRD `buf[15]` bit6 判定；私呼回复目的地址 = 呼叫方 ID，组呼 = TG。
- **关键点**：只改 DMRD 不够，**LC 的 FLCO 必须写 0x03**，
  否则 MMDVMHost 报 `DMRD header doesn't match the DMR RF header` 并按组呼处理。
- **ACL 影响**：私呼目的地址不是 TG，HBlink 的 `TGID_*_ACL` 需放开目的地址，
  源侧仍由 `SUB_ACL` 把关。

### ADR-6 记忆分两层：短期上下文 + 长期档案

- **理由**：语音对话需要「接着上文」，跨天又需要「记得这个人」。
- **结论**：
  - 短期：`/var/lib/dmrbot/conv/<id>.json`，默认 30 分钟 TTL、最多 6 轮；
  - 长期：`/var/lib/dmrbot/profiles/<id>.json`，存称呼、事实、带日期的事件。
- **理由（为何不一个文件）**：短期要求小、易过期；长期要求稳定、可人工查看与删除。

### ADR-7 长期档案异步抽取

- **理由**：若在同一次调用里让模型抽取 JSON，会额外增加 1–2 s 时延，直接拖慢发射。
- **结论**：`dmrbot.py` 写完 `tx.wav` 后再 `Popen` 一个独立进程 `profile_extract.py`，
  用低温 JSON 抽取并合并；每个用户一把 `flock`。
- **代价**：抽取可能失败，属尽力而为；失败不影响本次回复。

### ADR-8 管理端只对 Tailscale 开放

- **理由**：公网暴露管理端风险高；热点与 VPS 本来就需要组网。
- **结论**：`dmrweb` 监听 0.0.0.0:8080，UFW 仅允许 `100.64.0.0/10`；
  Azure NSG 不开 8080。热点管理经 Tailscale SSH，并用受限 sudoers 收口。
- **备选**：仅监听 localhost + SSH 隧道（文档保留此方式）。

### ADR-9 备份采用「文件级白名单」而非整盘镜像

- **理由**：只需要可回滚的配置与脚本，整盘镜像体积大且含无关数据。
- **结论**：备份 `/etc/dmrbot`、`/etc/hblink3`、`/opt/dmrbot` 脚本、
  用户档案、systemd unit 副本；恢复时只覆盖白名单路径并重启服务。
- **安全**：恢复前校验成员路径（拒绝绝对路径与 `..`），文件名用正则限制。

### ADR-10 时延优化优先级

- **理由**：固定等待与不必要的重处理占比很高。
- **结论**（按收益排序）：
  1. 去掉 DMRBot 收尾/起发的固定等待（~3 s）；
  2. LLM 由「带推理的 V4」换回 `deepseek-chat`（~0.8 s）；
  3. ffmpeg 用 `volume` 替代 `loudnorm`（~0.17 s）；
  4. TTS 的 `latency=balanced`（小幅）。
- **未采用**：`s3-pro` 付费档（可再省 1–1.5 s），由使用者在配置里自行切换。

---

## 5. 详细设计

### 5.1 接收状态机（DMRBot）

```
DISCONNECTED --RPTL--> CONNECTING --RPTACK--> DMR_AUTH
  --RPTK--> DMR_CONF --RPTC--> CONNECTED_RW
       ↑                                   │
       └──── 60 s 无 MSTPONG ──────────────┘
```

收到 DMRD 后：

| 条件 | 动作 |
|---|---|
| `DATASYNC` + dtype=HEADER | 记录 stream id、src、slot、call type，打开 `rx.wav`，向 AMBEServer 发 gain/ratep |
| `VOICE` / `VOICESYNC` | 拆 3×9B → 送 AMBEServer 解码 → 追加 PCM |
| `DATASYNC` + dtype=TERMINATOR | 关闭 wav、结束流 |
| 2 s 无帧 | 超时结束流 |

流结束后：帧数 < 50（<1 s）则丢弃；否则 `system("python3 -u dmrbot.py <src>")`。

### 5.2 发送路径与帧构造

DMRD 55 字节布局（与 DMRBot 的解析一致）：

| 偏移 | 长度 | 含义 |
|---|---|---|
| 0–3 | 4 | `"DMRD"` |
| 4 | 1 | 序号 |
| 5–7 | 3 | 源 ID（机器人 7654321） |
| 8–10 | 3 | 目的 ID（TG 或呼叫方） |
| 11–14 | 4 | 中继 ID |
| 15 | 1 | bit7 时隙 / bit6 呼叫类型 / bit5-4 帧类型 / bit3-0 序号 |
| 16–19 | 4 | stream id |
| 20–52 | 33 | 3×9B AMBE（中间含嵌入信令） |
| 53–54 | 2 | 结束位 |

回复规则：

```
dst   = rx_call_type ? rx_srcid : host1_tg
bit6  = rx_call_type ? 1 : 0
LC[0] = rx_call_type ? 0x03 : 0x00     // FLCO: unit-to-unit
```

### 5.3 helper 流水线

```
rx.wav
  → trim_silence（0.06 s）       → rx-trim.wav
  → aliyun_asr（0.8–1.5 s）      → 文本（空则失败）
  → deepseek_chat（0.5–0.9 s）   → 多行回复 + 可选 #MEMO#
  → split_memo / format_lines    → 1–3 行、每行 ≤120 字、去句号
  → fish_tts（1.1–2.1 s）        → tx_tts.audio
  → to_dmr_wav（0.07 s）         → tx.wav（8k/s16/mono，≤60 s）
  → conv_save + profile_merge + spawn(profile_extract)
```

失败策略：任一阶段异常 → 复制 `unavailable.wav` 到 `tx.wav`，保证 DMRBot 不会卡住。
ASR/LLM 各重试 1 次（0.5 s 退避）。

### 5.4 提示词与运行时上下文

系统提示 = `system_prompt.txt`（人设，可在线改）+ 运行时块：

```
【内部信息，不要念出来】
本条消息来自 DMR ID <id>（是/不是主人本人）
【关于本条消息发送者本人的档案，不是主人的】
他自称「…」；你记得的事：…；最近的事：…
如果这轮出现值得长期记住的信息，末尾加一行 #MEMO# {...}
```

- 主人判定：`uid == OWNER_ID`（默认 1234567/N0CALL）。
- 档案块只注入该发送者本人的档案，明确「不是主人的」，避免模型把别人的档案当成主人的。
- `#MEMO#` 是快速路径；即使模型不输出，异步抽取仍会兜底。

### 5.5 记忆数据模型

**短期上下文** `/var/lib/dmrbot/conv/<id>.json`

```json
{"messages": [
  {"role": "user", "content": "…", "ts": 1796419244.7},
  {"role": "assistant", "content": "…", "ts": 1796419244.7}
]}
```

- 读取时过滤 `now - ts > CONV_TTL_MINUTES`，截断到最近 `CONV_MAX_TURNS*2` 条。
- 写入用 tmp + `os.replace` 原子替换，权限 600。

**长期档案** `/var/lib/dmrbot/profiles/<id>.json`

```json
{
  "nickname": "小金",
  "facts": ["特别爱吃辣", "经常晚上两点才睡"],
  "events": [{"date": "2026-12-10", "text": "下午有面试"}],
  "updated": "2026-12-05 15:36:49"
}
```

- `facts` 去重、上限 `PROFILE_MAX_FACTS`；`events` 按日期排序、上限 `PROFILE_MAX_EVENTS`。
- 注入时只取未来 `PROFILE_EVENT_WINDOW_DAYS` 天内的事件。
- 日期必须是 `YYYY-MM-DD`，否则丢弃该事件（人设要求拿不准先问）。

### 5.6 档案抽取

```
dmrbot.py（写完 tx.wav）
  └─ Popen(profile_extract.py uid user_text reply)   # 独立会话，不阻塞退出
        ├ flock(/var/lib/dmrbot/.profile-<uid>.lock)
        ├ LLM: temperature=0, response_format=json_object
        ├ 校验：nickname ≤20 字；facts ≤120 字；date 正则
        └ profile_merge → 原子写
```

### 5.7 Web 管理端

- **认证**：单管理员，PBKDF2-SHA256（12 万轮）+ 随机盐；会话 cookie；
  连续 5 次失败锁定 5 分钟（按 IP）。
- **CSRF**：所有 POST 校验 `_csrf`（登录除外，登录页表单仍带 token）。
- **权限边界**：进程以 `dmrbot` 运行；sudoers 只允许三个单元的 start/stop/restart。
- **热点**：VPS 用独立 ed25519 密钥 SSH；热点侧 sudoers 只允许
  「重启 dmrgateway/mmdvmhost、cat/tee 两个配置文件」。
- **备份**：见 ADR-9；文件名 `backup-YYYYmmdd-HHMMSS.tar.gz`，下载走鉴权路由。

路由表见技术文档 §6.2。

### 5.8 部署设计

`install.sh` 幂等，分 10 步：依赖 → 用户/目录 → 配置渲染 → 编译 → Python 依赖 →
systemd/sudoers → Web → 防火墙/日志 → 启动 → 汇总。

- 架构适配：`aarch64/armv7l` 原生跑 md380-emu；其它架构装 `qemu-user-static` 并改写 `ExecStart`。
- 配置渲染用 Python 而非 sed，避免密码里的特殊字符破坏文件。
- 已存在的 `dmrbot.env` 默认不覆盖（`--force` 才覆盖）。

### 5.9 故障与降级矩阵

| 故障 | 表现 | 降级 |
|---|---|---|
| ASR 超时/空 | 无文本 | 播放 `unavailable.wav` |
| LLM 超时/空 | 无回复 | 同上 |
| TTS 主模型 4xx | 合成失败 | 退 `FISH_MODEL_FALLBACK`；再失败播放提示音 |
| ffmpeg 失败 | 无 tx.wav | 提示音 |
| md380-emu 崩 | 无 PCM | systemd 拉起（3 s） |
| HBlink 重启 | 断开 | DMRBot 60 s 内自动重连 |
| 热点掉线 | 无射频 | 热点恢复后自动重连 |
| 档案抽取失败 | 无长期记忆 | 不影响本次回复 |

---

## 6. 接口设计

### 6.1 外部协议

| 接口 | 方向 | 说明 |
|---|---|---|
| HBP（RPTL/RPTK/RPTC/DMRD） | 热点↔HBlink、DMRBot↔HBlink | 见技术文档附录 |
| AMBEServer | DMRBot→md380-emu | `0x61` 开头，控制/语音两类包 |
| 阿里云 NLS | helper→阿里云 | 手工 RPC 签名取 token + 一句话识别 |
| LLM | helper→provider | OpenAI 兼容 `/chat/completions` |
| TTS | helper→FishAudio | `/v1/tts`，返回二进制音频 |

### 6.2 Web 路由

| 方法 | 路径 | 作用 |
|---|---|---|
| GET/POST | `/login`、`/logout` | 登录/退出 |
| GET | `/` | 服务状态、Tailscale、快捷备份 |
| GET/POST | `/config` | env 结构化编辑 + 新增参数 |
| GET/POST | `/prompt` | 提示词编辑 |
| GET | `/providers` | Provider 一览 |
| POST | `/providers/test/<deepseek|aliyun|fish>` | 连通性测试（JSON） |
| GET | `/memory`、`/memory/<kind>/<name>` | 列表/查看 |
| POST | `/memory/<kind>/<name>/delete` | 删除 |
| GET/POST | `/backups`、`/backups/create` | 列表/创建 |
| GET | `/backups/download/<name>` | 下载 |
| POST | `/backups/restore/<name>`、`/backups/delete/<name>` | 恢复/删除 |
| GET | `/logs?unit=` | 日志 |
| POST | `/service/<unit>/<action>` | 启停重启 |
| GET/POST | `/hotspot` | 热点连接信息、状态、配置读写、重启 |

### 6.3 文件接口（DMRBot ↔ helper）

| 文件 | 方向 | 格式 |
|---|---|---|
| `rx.wav` | DMRBot→helper | 8000 Hz / 16-bit / mono PCM |
| `tx.wav` | helper→DMRBot | 同上，≤ `MAX_TX_SECONDS` |
| `unavailable.wav` | 固定 | 同上，失败时覆盖 tx.wav |

---

## 7. 安全设计

### 7.1 威胁模型

| 威胁 | 缓解 |
|---|---|
| 公网扫描到管理端 | 8080 仅 tailnet 可达；NSG 不开放 |
| 未授权电台发话 | HBlink `SUB_ACL` 白名单 |
| 他人冒充主人 | 运行时注入真实 DMR ID；人设明确「不信自称主人」 |
| 密钥泄漏 | env 600；Web 不回显；仓库 `.gitignore` |
| 管理端提权 | 服务以 dmrbot 运行；sudoers 仅三条命令 |
| 热点被横向利用 | 热点侧 sudoers 仅两个服务 + 两个文件 |
| 恶意备份包 | 解包前校验路径，拒绝绝对路径/`..` |

### 7.2 数据与隐私

- 语音经阿里云 ASR、文本经 LLM、回复文本经 FishAudio，均出境到第三方。
- 记忆只存 VPS 本地，不上传；Web 可查看/删除。
- 日志保留 7 天（journald `MaxRetentionSec`）。

---

## 8. 性能设计

### 8.1 时延预算（实测）

| 阶段 | 典型 | 说明 |
|---|---|---|
| 流结束检测 | 0.0–0.2 s | 收到 terminator 立即处理 |
| helper 启动 | 0.17 s | Python 解释器 + import |
| ASR | 0.8–1.5 s | 网络为主 |
| LLM | 0.5–0.9 s | `deepseek-chat`，无推理 |
| TTS | 1.1–2.1 s | `s3-pro-free`，与文本长度相关 |
| ffmpeg | 0.07 s | `volume + aresample` |
| **合计** | **3.0–4.6 s** | 松 PTT → 开始发射 |

### 8.2 瓶颈与优化空间

- TTS 合成是最大项；切 `s3-pro` 可到 ~1.0 s（付费）。
- ASR 受网络影响，可换地域更近的 endpoint。
- 回复越短合成越快：`MAX_REPLY_LINES` / `MAX_CHARS_PER_LINE` 是直接的旋钮。
- 进一步的架构级优化是「边合成边发射」，需要把 DMRBot 改成流式读音频，属于 v2。

---

## 9. 可靠性与运维设计

| 项 | 设计 |
|---|---|
| 进程守护 | 四个 unit 全部 `Restart=always`，`RestartSec=3` |
| 依赖顺序 | `dmrbot` Requires `hblink3` + `md380-emu` |
| 重连 | DMRBot 60 s 无 pong 自动重登 |
| 日志 | journald，7 天 / 500 MB |
| 备份 | 文件级，Web 一键，含档案 |
| 回滚 | 恢复备份 → 自动重启三个服务 |
| 升级 | 重跑 `install.sh`（保留 env）或只替换 `dmrbot.py` |

---

## 10. 可扩展性

- **换 LLM**：任何 OpenAI 兼容端点，改 `LLM_BASE_URL/KEY/MODEL` 即可（已做别名兼容）。
- **换 TTS**：FishAudio 为主，支持主备模型回退；Edge TTS 作为可选兜底。
- **多机器人**：DMRBot 支持多个实例（不同 ID/端口），HBlink 加 ACL 即可。
- **多语言**：提示词与 ASR 语言参数化；TTS 音色在 Provider 页配置。
- **事件提醒**：档案里已有 `events`，后续可加定时任务在指定日期主动播报。

---

## 11. 风险与限制

| 风险 | 影响 | 处置 |
|---|---|---|
| WPSD TS1 网络→射频缺陷 | 只能用 TS2 | 文档固化；后续可查 DMRGateway 版本 |
| md380-emu 专利/许可 | 合规风险 | 自行评估；可用硬件声码器替代 |
| AMBE 音质有限 | 短句识别率低 | 提示用户说完整句 |
| 热点无 RTC | 日志日期错位 | 排障时按「最新文件」而非日期 |
| 第三方 API 变更 | 功能中断 | 抽象在 helper，改一处即可 |
| 单 VPS 无冗余 | 宕机即中断 | 实验/自用可接受 |

---

## 12. 演进路线

1. **v1.1** 流式 TTS + 边合成边发，目标 2.5 s。
2. **v1.2** 事件提醒（cron + 主动播报）。
3. **v1.3** 多机器人/多语言。
4. **v2** 本地化 ASR/TTS（Whisper/Piper），去掉第三方依赖。
