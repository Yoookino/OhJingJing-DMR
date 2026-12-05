#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
/opt/dmrbot/dmrbot.py

DMRBot helper: rx.wav -> 阿里云 ASR -> DeepSeek -> FishAudio TTS -> tx.wav (8k/16bit/mono)

由 DMRBot(C) 在自身工作目录内调用:
    python3 -u dmrbot.py <rx_src_id>

约定:
- 读  rx.wav (8000 Hz, 16-bit, mono PCM WAV)
- 写  tx.wav (同样格式)；失败时写 unavailable.wav 的内容
- 所有配置来自环境变量 (/etc/dmrbot/dmrbot.env)
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time

import requests

BASE = os.path.dirname(os.path.abspath(__file__))
RX = os.path.join(BASE, "rx.wav")
TX = os.path.join(BASE, "tx.wav")
FAIL = os.path.join(BASE, "unavailable.wav")
TRIM = os.path.join(BASE, "rx-trim.wav")
TTS_RAW = os.path.join(BASE, "tx_tts.audio")
TOKEN_CACHE = ("/run/dmrbot/nls_token.json"
               if os.path.isdir("/run/dmrbot")
               else os.path.join(BASE, ".nls_token.json"))

# 按 DMR 用户 ID 保存的对话记忆
CONV_DIR = os.getenv("CONV_DIR", "/var/lib/dmrbot/conv")
CONV_TTL = int(os.getenv("CONV_TTL_MINUTES", "30") or 30) * 60
CONV_MAX_TURNS = int(os.getenv("CONV_MAX_TURNS", "6") or 6)

# 按 DMR ID 的长期档案（跨天记忆）
PROFILE_DIR = os.getenv("PROFILE_DIR", "/var/lib/dmrbot/profiles")
PROFILE_MAX_FACTS = int(os.getenv("PROFILE_MAX_FACTS", "30") or 30)
PROFILE_MAX_EVENTS = int(os.getenv("PROFILE_MAX_EVENTS", "20") or 20)
PROFILE_EVENT_WINDOW = int(os.getenv("PROFILE_EVENT_WINDOW_DAYS", "14") or 14)

# 人设提示词：优先读文件（多行，便于维护）
SYSTEM_PROMPT_FILE = os.getenv("SYSTEM_PROMPT_FILE", "/etc/dmrbot/system_prompt.txt")

# 主人身份
OWNER_ID = os.getenv("OWNER_ID", "1234567").strip()
OWNER_CALLSIGN = os.getenv("OWNER_CALLSIGN", "N0CALL").strip()

# 回复形态：一句话一条，最多几条、每条多少字
MAX_REPLY_LINES = int(os.getenv("MAX_REPLY_LINES", "3") or 3)
MAX_CHARS_PER_LINE = int(os.getenv("MAX_CHARS_PER_LINE",
                                   os.getenv("MAX_REPLY_CHARS", "120")) or 120)

DEFAULT_UNAVAILABLE_REPLY = "服务暂时不可用，请稍后再试。"


def log(*parts):
    print("[dmrbot.py]", *parts, flush=True)


def env(key, default=None):
    v = os.getenv(key, default)
    if v is None or v == "":
        raise RuntimeError("missing env: %s" % key)
    return v


def env_int(key, default):
    try:
        return int(os.getenv(key, str(default)))
    except ValueError:
        return default


# ---------------------------------------------------------------- audio utils

def wav_ok(path):
    return os.path.exists(path) and os.path.getsize(path) > 44


def ffmpeg(args, check=False):
    cmd = ["ffmpeg", "-y", "-loglevel", "error"] + args
    return subprocess.run(cmd, check=check,
                          stdout=subprocess.DEVNULL,
                          stderr=subprocess.PIPE)


def trim_silence(src, dst):
    """去掉首尾静音，降低 ASR 时长与误识别。失败时返回原文件。"""
    af = ("silenceremove=start_periods=1:start_duration=0.05:start_silence=0.10"
          ":start_threshold=-40dB,areverse,"
          "silenceremove=start_periods=1:start_duration=0.05:start_silence=0.10"
          ":start_threshold=-40dB,areverse")
    r = ffmpeg(["-i", src, "-af", af, "-ar", "8000", "-ac", "1",
                "-sample_fmt", "s16", "-c:a", "pcm_s16le", dst])
    if r.returncode != 0 or not wav_ok(dst):
        return src
    return dst


def wav_duration(path):
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", path],
        capture_output=True, text=True)
    try:
        return float(r.stdout.strip())
    except (ValueError, TypeError):
        return 0.0


def to_dmr_wav(src, dst, max_seconds=60):
    """任意音频 -> 8000 Hz / 16-bit / mono PCM WAV，并限制时长。"""
    args = ["-i", src]
    max_s = max(1, int(max_seconds))
    mode = os.getenv("TTS_NORMALIZE", "volume").lower()
    if mode == "loudnorm":
        args += ["-af", "loudnorm=I=-20:TP=-3:LRA=11,aresample=8000"]
    elif mode == "none":
        args += ["-af", "aresample=8000"]
    else:
        args += ["-af", "volume=%sdB,aresample=8000"
                 % os.getenv("TTS_GAIN_DB", "-6")]
    args += ["-t", str(max_s), "-ar", "8000", "-ac", "1",
             "-sample_fmt", "s16", "-c:a", "pcm_s16le", dst]
    r = ffmpeg(args)
    if r.returncode != 0 or not wav_ok(dst):
        # 退一步：不做响度归一化再试一次
        r = ffmpeg(["-i", src, "-t", str(max_s), "-ar", "8000", "-ac", "1",
                    "-sample_fmt", "s16", "-c:a", "pcm_s16le", dst], check=False)
    if r.returncode != 0 or not wav_ok(dst):
        raise RuntimeError("ffmpeg convert failed: %s"
                           % (r.stderr or b"").decode("utf-8", "ignore")[:300])
    return dst


# ---------------------------------------------------------------- 阿里云 NLS

def _create_nls_token():
    """阿里云 RPC (CreateToken) 手工签名。

    不用 aliyun-python-sdk-core：它的 vendored requests 在 Python 3.12 上会漏掉
    Timestamp 导致 400 MissingTimestamp，手工签名只需标准库。
    """
    import base64
    import hashlib
    import hmac
    import uuid
    from datetime import datetime, timezone
    from urllib.parse import quote

    region = os.getenv("ALIYUN_NLS_REGION", "cn-shanghai")
    params = {
        "AccessKeyId": env("ALIYUN_ACCESS_KEY_ID"),
        "Action": "CreateToken",
        "Format": "JSON",
        "RegionId": region,
        "SignatureMethod": "HMAC-SHA1",
        "SignatureNonce": str(uuid.uuid4()),
        "SignatureVersion": "1.0",
        "Timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "Version": "2019-02-28",
    }

    def pe(s):
        return quote(str(s), safe="~")

    canon = "&".join("%s=%s" % (pe(k), pe(params[k])) for k in sorted(params))
    sts = "GET&%s&%s" % (pe("/"), pe(canon))
    secret = env("ALIYUN_ACCESS_KEY_SECRET") + "&"
    sig = base64.b64encode(
        hmac.new(secret.encode(), sts.encode(), hashlib.sha1).digest()).decode()
    url = "https://nls-meta.%s.aliyuncs.com/?%s&Signature=%s" % (region, canon, pe(sig))

    r = requests.get(url, timeout=20)
    j = r.json()
    if "Token" not in j:
        raise RuntimeError("CreateToken failed: HTTP %s %s"
                           % (r.status_code, r.text[:300]))
    return j["Token"]["Id"], int(j["Token"]["ExpireTime"])


def nls_token():
    """优先用已有 token；否则用 AK/SK 创建并缓存（提前 5 分钟刷新）。"""
    static = os.getenv("ALIYUN_NLS_TOKEN", "").strip()
    if static:
        return static

    now = time.time()
    try:
        with open(TOKEN_CACHE) as f:
            c = json.load(f)
        if c.get("expire", 0) - 300 > now and c.get("token"):
            return c["token"]
    except (OSError, ValueError):
        pass

    token, expire = _create_nls_token()

    try:
        os.makedirs(os.path.dirname(TOKEN_CACHE), exist_ok=True)
        with open(TOKEN_CACHE, "w") as f:
            json.dump({"token": token, "expire": expire}, f)
        os.chmod(TOKEN_CACHE, 0o600)
    except OSError as e:
        log("token cache write failed:", e)
    log("NLS token refreshed, expire=%s" % time.strftime(
        "%Y-%m-%d %H:%M:%S", time.localtime(expire)))
    return token


def aliyun_asr(wav_path):
    url = env("ALIYUN_NLS_URL",
              "https://nls-gateway-cn-shanghai.aliyuncs.com/stream/v1/asr")
    params = {
        "appkey": env("ALIYUN_NLS_APPKEY"),
        "format": "wav",
        "sample_rate": os.getenv("ASR_SAMPLE_RATE", "8000"),
        "enable_punctuation_prediction": "true",
        "enable_inverse_text_normalization": "true",
    }
    with open(wav_path, "rb") as f:
        body = f.read()
    headers = {
        "X-NLS-Token": nls_token(),
        "Content-Type": "application/octet-stream",
    }
    r = requests.post(url, params=params, data=body, headers=headers,
                      timeout=float(env("ASR_TIMEOUT", "30")))
    r.raise_for_status()
    j = r.json()
    if j.get("status") != 20000000:
        raise RuntimeError("ASR failed: %s" % json.dumps(j, ensure_ascii=False)[:300])
    return (j.get("result") or "").strip()


# ---------------------------------------------------------------- DeepSeek

DEFAULT_SYSTEM_PROMPT = (
    "你是一个通过 DMR 对讲机交流的中文语音助手。"
    "回答口语化、简短，不超过 120 个汉字；不要用 Markdown、表情、链接、表格；"
    "先给结论再补一句解释；没听清就说“抱歉，我没听清，请再说一遍”；"
    "不要假装执行了没有执行的操作。")


def conv_enabled():
    return os.getenv("CONV_MEMORY", "yes").lower() in ("1", "yes", "true")


def _conv_path(uid):
    uid = re.sub(r"[^0-9A-Za-z_.-]", "", str(uid)) or "unknown"
    return os.path.join(CONV_DIR, uid + ".json")


def conv_load(uid):
    """读取该用户未过期的历史消息（不含当前这句）。"""
    if not conv_enabled():
        return []
    try:
        with open(_conv_path(uid), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    now = time.time()
    keep = [m for m in data.get("messages", [])
            if m.get("content") and (now - float(m.get("ts", 0))) <= CONV_TTL]
    keep = keep[-CONV_MAX_TURNS * 2:]
    return [{"role": m["role"], "content": m["content"]} for m in keep]


def conv_save(uid, user_text, reply):
    """把本轮问答追加到该用户的记忆里（原子写）。"""
    if not conv_enabled():
        return
    now = time.time()
    try:
        os.makedirs(CONV_DIR, mode=0o700, exist_ok=True)
        try:
            with open(_conv_path(uid), encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = {"messages": []}
        msgs = [m for m in data.get("messages", [])
                if (now - float(m.get("ts", 0))) <= CONV_TTL]
        msgs.append({"role": "user", "content": user_text, "ts": now})
        msgs.append({"role": "assistant", "content": reply, "ts": now})
        msgs = msgs[-CONV_MAX_TURNS * 2:]
        tmp = _conv_path(uid) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"messages": msgs}, f, ensure_ascii=False)
        os.replace(tmp, _conv_path(uid))
        os.chmod(_conv_path(uid), 0o600)
    except OSError as e:
        log("conv save failed:", repr(e))


# ---------------------------------------------------------------- 长期档案

def _profile_path(uid):
    uid = re.sub(r"[^0-9A-Za-z_.-]", "", str(uid)) or "unknown"
    return os.path.join(PROFILE_DIR, uid + ".json")


def profile_load(uid):
    try:
        with open(_profile_path(uid), encoding="utf-8") as f:
            p = json.load(f)
        if isinstance(p, dict):
            p.setdefault("facts", [])
            p.setdefault("events", [])
            return p
    except (OSError, ValueError):
        pass
    return {"facts": [], "events": []}


def profile_save(uid, p):
    try:
        os.makedirs(PROFILE_DIR, mode=0o700, exist_ok=True)
        tmp = _profile_path(uid) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(p, f, ensure_ascii=False)
        os.replace(tmp, _profile_path(uid))
        os.chmod(_profile_path(uid), 0o600)
    except OSError as e:
        log("profile save failed:", repr(e))


def profile_merge(uid, memo):
    """把模型这轮给出的 #MEMO# 合并进长期档案。"""
    if not isinstance(memo, dict):
        return
    p = profile_load(uid)
    changed = False

    nick = str(memo.get("nickname") or "").strip()[:20]
    if nick and nick != p.get("nickname"):
        p["nickname"] = nick
        changed = True

    for fact in memo.get("facts") or []:
        fact = str(fact).strip()[:120]
        if fact and fact not in p["facts"]:
            p["facts"].append(fact)
            changed = True
    p["facts"] = p["facts"][-PROFILE_MAX_FACTS:]

    for ev in memo.get("events") or []:
        if not isinstance(ev, dict):
            continue
        date = str(ev.get("date") or "").strip()[:10]
        text = str(ev.get("text") or "").strip()[:80]
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", date) or not text:
            continue
        if not any(e.get("date") == date and e.get("text") == text
                   for e in p["events"]):
            p["events"].append({"date": date, "text": text})
            changed = True
    p["events"] = sorted(p["events"], key=lambda e: e.get("date", ""))[-PROFILE_MAX_EVENTS:]

    if changed:
        p["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
        profile_save(uid, p)
        log("profile updated:", uid, "facts=%d events=%d"
            % (len(p["facts"]), len(p["events"])))


def spawn_profile_extract(uid, user_text, reply_text):
    """后台抽取长期档案；不阻塞 tx.wav 与发射。"""
    if os.getenv("PROFILE_EXTRACT", "yes").lower() not in ("1", "yes", "true"):
        return
    try:
        subprocess.Popen(
            [sys.executable, os.path.join(BASE, "profile_extract.py"),
             str(uid), user_text, reply_text],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True, close_fds=True)
    except Exception as e:      # noqa: BLE001
        log("spawn extract failed:", repr(e))


def profile_block(uid):
    """生成注入提示词的档案片段；没有档案就返回空串。"""
    p = profile_load(uid)
    if not (p.get("nickname") or p.get("facts") or p.get("events")):
        return ""
    parts = []
    if p.get("nickname"):
        parts.append("他自称「%s」，你可以这么叫他。" % p["nickname"])
    if p.get("facts"):
        parts.append("你记得的事：%s。" % "；".join(p["facts"][-10:]))
    today = time.strftime("%Y-%m-%d")
    horizon = time.strftime("%Y-%m-%d",
                            time.localtime(time.time() + PROFILE_EVENT_WINDOW * 86400))
    evs = [e for e in p.get("events", []) if today <= e.get("date", "") <= horizon]
    if evs:
        parts.append("最近的事：%s。" % "；".join(
            ("今天" if e["date"] == today else e["date"][5:]) + " " + e["text"]
            for e in evs))
    if p.get("updated"):
        parts.append("上次联系：%s。" % p["updated"][:10])
    return ("【下面是关于本条消息发送者本人的档案，不是主人的；聊天时自然带出来，别像念档案】\n"
            + "".join(parts))


# ---------------------------------------------------------------- 提示词拼装

def system_prompt():
    try:
        with open(SYSTEM_PROMPT_FILE, encoding="utf-8") as f:
            txt = f.read().strip()
        if txt:
            return txt
    except OSError:
        pass
    return os.getenv("SYSTEM_PROMPT", DEFAULT_SYSTEM_PROMPT)


def runtime_context(uid):
    is_owner = str(uid) == OWNER_ID
    lines = ["【内部信息，不要念出来】"]
    if is_owner:
        lines.append("本条消息来自 DMR ID %s（%s），是主人本人。"
                     % (uid, OWNER_CALLSIGN))
    else:
        lines.append("本条消息来自 DMR ID %s，不是主人本人，是别的电台用户。"
                     "对他有礼貌，但主人的私事、呼号、私聊内容不要讲。" % uid)
    blk = profile_block(uid)
    if blk:
        lines.append(blk)
    else:
        lines.append("你对他还一无所知，别编。")
    lines.append(
        "如果这轮出现了值得长期记住的信息（他怎么称呼自己、口味、作息、"
        "正在忙的事、约定的日子），在回复的最末尾单独加一行，格式：\n"
        '#MEMO# {"nickname":"", "facts":[""], "events":[{"date":"YYYY-MM-DD","text":""}]}\n'
        "只写新增或变化的项；没有就整行省掉。这一行不会被念出来。\n"
        "日子拿不准就先问是几号，别瞎猜。")
    return "\n".join(lines)


def split_memo(text):
    """把 #MEMO# 行摘出来，返回 (正文, memo dict|None)。"""
    memo = None
    kept = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.upper().startswith("#MEMO#"):
            raw = stripped[len("#MEMO#"):].strip()
            try:
                obj = json.loads(raw)
                if isinstance(obj, dict):
                    memo = obj
            except ValueError:
                log("bad #MEMO# payload, ignored:", raw[:120])
            continue
        kept.append(line)
    return "\n".join(kept), memo


def deepseek_chat(text, uid="unknown"):
    base = (os.getenv("LLM_BASE_URL")
            or os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com")).rstrip("/")
    system = system_prompt() + "\n\n" + runtime_context(uid)
    history = conv_load(uid)
    if history:
        system += ("\n\n下面是你们刚才的对话，接着聊，别重复说过的话。")
    body = {
        "model": os.getenv("LLM_MODEL") or os.getenv("DEEPSEEK_MODEL", "deepseek-chat"),
        "messages": ([{"role": "system", "content": system}]
                     + history
                     + [{"role": "user", "content": text}]),
        "temperature": float(os.getenv("LLM_TEMPERATURE", "0.6")),
        "max_tokens": env_int("LLM_MAX_TOKENS", 300),
        "stream": False,
    }
    # V4 系模型默认带推理，语音链路要低延迟 → 传低推理强度
    effort = os.getenv("LLM_REASONING_EFFORT", "").strip()
    if effort:
        body["reasoning_effort"] = effort
    r = requests.post(
        base + "/chat/completions",
        headers={"Authorization": "Bearer %s"
                 % (os.getenv("LLM_API_KEY") or env("DEEPSEEK_API_KEY")),
                 "Content-Type": "application/json"},
        json=body,
        timeout=float(env("LLM_TIMEOUT", "30")),
    )
    r.raise_for_status()
    j = r.json()
    return (j["choices"][0]["message"]["content"] or "").strip()


def clean_reply(text):
    """去掉 TTS 念出来会很怪的东西。"""
    text = re.sub(r"```.*?```", "", text, flags=re.S)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)     # md 链接/图片
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"[*_#>|~]", "", text)
    text = re.sub(r"（[^）]*）|\([^)]*\)", "", text)            # 括号动作/注释
    text = re.sub(r"[\U0001F300-\U0001FAFF☀-➿]", "", text)  # emoji
    return text


def clamp_chars(text, max_chars):
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars]
    for sep in ("。", "！", "？", "；", "，", ".", "!", "?", ";", ","):
        pos = cut.rfind(sep)
        if pos >= max_chars // 2:
            return cut[:pos].rstrip("，,、 ")
    return cut.rstrip("，,、 ")


def format_lines(text, max_lines=3, max_chars=120):
    """人设要求：一句话一条、一次 1-3 条、不用句号。

    返回 (lines, speech)：lines 用于日志/记忆，speech 是给 TTS 的连贯文本。
    """
    text = clean_reply(text)
    raw_lines = [ln.strip() for ln in text.splitlines()]
    out = []
    for ln in raw_lines:
        if not ln:
            continue
        ln = re.sub(r"^[-*•·]\s*", "", ln)          # 列表符号
        ln = re.sub(r"^\d+[.、)]\s*", "", ln)       # 序号
        ln = ln.strip(" \"“”'‘’ ")
        ln = re.sub(r"^#+\s*", "", ln)
        ln = ln.replace("。", "，").rstrip("，, ")
        if not ln:
            continue
        ln = clamp_chars(ln, max_chars)
        if ln:
            out.append(ln)
        if len(out) >= max_lines:
            break
    # 模型只给了一整段：按中文标点切开，尽量凑成 1-3 条短句
    if len(out) == 1 and len(out[0]) > max_chars // 2:
        parts = [p.strip() for p in re.split(r"[，,]", out[0]) if p.strip()]
        if len(parts) > 1:
            merged, cur = [], ""
            for p in parts:
                cand = (cur + "，" + p) if cur else p
                if len(cand) > max_chars // 2 and cur:
                    merged.append(cur)
                    cur = p
                else:
                    cur = cand
            if cur:
                merged.append(cur)
            out = merged[:max_lines]
    speech = "，".join(out) + "。"
    return out, speech


# ---------------------------------------------------------------- FishAudio

def fish_tts(text, out_path):
    url = env("FISH_TTS_URL", "https://api.fish.audio/v1/tts")
    headers = {
        "Authorization": "Bearer %s" % env("FISH_API_KEY"),
        "Content-Type": "application/json",
    }
    model = os.getenv("FISH_MODEL", "").strip()
    if model:
        headers["model"] = model
    fmt = os.getenv("FISH_FORMAT", "wav")
    body = {
        "text": text,
        "reference_id": env("FISH_REFERENCE_ID"),
        "format": fmt,
        "latency": os.getenv("FISH_LATENCY", "normal"),
    }
    sample_rate = env_int("FISH_SAMPLE_RATE", 0)
    if sample_rate:
        body["sample_rate"] = sample_rate
    r = requests.post(url, headers=headers, json=body,
                      timeout=float(env("TTS_TIMEOUT", "30")))

    # 主模型不可用（额度/权限）时自动退回备用模型
    fallback = os.getenv("FISH_MODEL_FALLBACK", "").strip()
    if r.status_code != 200 and fallback and fallback != model:
        log("TTS %s -> fallback %s (HTTP %s)" % (model, fallback, r.status_code))
        headers["model"] = fallback
        r = requests.post(url, headers=headers, json=body,
                          timeout=float(env("TTS_TIMEOUT", "30")))
    if r.status_code != 200:
        raise RuntimeError("TTS HTTP %s: %s"
                           % (r.status_code, r.text[:300]))
    ctype = r.headers.get("Content-Type", "")
    if "json" in ctype:
        raise RuntimeError("TTS returned JSON: %s" % r.text[:300])
    with open(out_path, "wb") as f:
        f.write(r.content)
    if os.path.getsize(out_path) < 1024:
        raise RuntimeError("TTS audio too small: %s bytes" % os.path.getsize(out_path))
    return out_path


def edge_tts(text, out_path):
    """可选备用。需要 edge-tts 已安装在 venv 中。"""
    voice = os.getenv("EDGE_TTS_VOICE", "zh-CN-XiaoxiaoNeural")
    exe = os.path.join(BASE, "venv", "bin", "edge-tts")
    if not os.path.exists(exe):
        exe = shutil.which("edge-tts") or "edge-tts"
    r = subprocess.run([exe, "--voice", voice, "--text", text,
                        "--write-media", out_path],
                       capture_output=True, text=True)
    if r.returncode != 0 or not os.path.exists(out_path):
        raise RuntimeError("edge-tts failed: %s" % (r.stderr or "")[:300])
    return out_path


# ---------------------------------------------------------------- main

def with_retry(fn, *a, **kw):
    last = None
    for attempt in range(2):
        try:
            return fn(*a, **kw)
        except Exception as e:          # noqa: BLE001
            last = e
            if attempt == 0:
                log("retry after error:", repr(e))
                time.sleep(0.5 * (attempt + 1))
    raise last


def main():
    src = sys.argv[1] if len(sys.argv) > 1 else "unknown"
    log("src=%s" % src, "start", time.strftime("%H:%M:%S"))

    if not wav_ok(RX):
        log("no rx audio, abort")
        return 1

    t_start = time.monotonic()
    try:
        wav = trim_silence(RX, TRIM)
        t_trim = time.monotonic()
        log("rx:%s dur=%.2fs" % (os.path.basename(wav), wav_duration(wav)))

        text = with_retry(aliyun_asr, wav)
        t_asr = time.monotonic()
        log("ASR:", text)
        if not text or len(text) < 1:
            raise RuntimeError("empty ASR")

        raw_reply = with_retry(deepseek_chat, text, src)
        t_llm = time.monotonic()
        body, memo = split_memo(raw_reply)
        lines, speech = format_lines(body, MAX_REPLY_LINES, MAX_CHARS_PER_LINE)
        for i, ln in enumerate(lines):
            log("LLM[%d]:" % (i + 1), ln)
        if not lines:
            raise RuntimeError("empty LLM reply")

        try:
            fish_tts(speech, TTS_RAW)
        except Exception as e:            # noqa: BLE001
            if os.getenv("EDGE_TTS_FALLBACK", "no").lower() in ("1", "yes", "true"):
                log("TTS fallback to edge:", repr(e))
                edge_tts(speech, TTS_RAW)
            else:
                raise

        t_tts = time.monotonic()
        max_tx = env_int("MAX_TX_SECONDS", 60)
        to_dmr_wav(TTS_RAW, TX, max_seconds=max_tx)
        t_conv = time.monotonic()
        log("TX ready: %s bytes, %.2fs"
            % (os.path.getsize(TX), wav_duration(TX)))
        log("TIMING trim=%.2fs asr=%.2fs llm=%.2fs tts=%.2fs ffmpeg=%.2fs total=%.2fs"
            % (t_trim - t_start, t_asr - t_trim, t_llm - t_asr,
               t_tts - t_llm, t_conv - t_tts, t_conv - t_start))
        # 只在真正能播出回复后写入记忆与档案
        conv_save(src, text, " ".join(lines))
        if memo:
            profile_merge(src, memo)
        spawn_profile_extract(src, text, " ".join(lines))
        return 0

    except Exception as e:                # noqa: BLE001
        log("ERROR:", repr(e))
        try:
            if os.path.exists(FAIL):        # 失败提示音优先
                shutil.copyfile(FAIL, TX)
            else:                           # 没有提示音就合成一句固定话术
                fallback = os.path.join(BASE, "tx_fallback.audio")
                try:
                    fish_tts(DEFAULT_UNAVAILABLE_REPLY, fallback)
                    to_dmr_wav(fallback, TX)
                except Exception:           # noqa: BLE001
                    ffmpeg(["-f", "lavfi", "-i", "sine=frequency=600:duration=1",
                            "-ar", "8000", "-ac", "1", "-sample_fmt", "s16",
                            "-c:a", "pcm_s16le", TX])
            log("wrote fallback tx.wav")
        except Exception as e2:             # noqa: BLE001
            log("fallback failed:", repr(e2))
        return 1


if __name__ == "__main__":
    sys.exit(main())
