#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
DMR AI Gateway 管理端（Flask）

功能：状态总览 / 参数编辑 / 提示词 / Provider 测试 / 对话与档案 / 备份回滚 / 日志 / 热点
仅监听内网；生产环境建议只允许 Tailscale 网段访问（见 install.sh 的 ufw 规则）。
"""
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import tarfile
import tempfile
import time
from datetime import datetime

from flask import (Flask, abort, flash, redirect, render_template, request,
                   send_file, session, url_for)

BASE = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = "/etc/dmrbot/dmrbot.env"
PROMPT_FILE = "/etc/dmrbot/system_prompt.txt"
HBLINK_CFG = "/etc/hblink3/hblink.cfg"
CONV_DIR = "/var/lib/dmrbot/conv"
PROFILE_DIR = "/var/lib/dmrbot/profiles"
BACKUP_DIR = "/var/lib/dmrweb/backups"
WEB_ETC = "/etc/dmrweb"
AUTH_FILE = os.path.join(WEB_ETC, "auth.json")
SECRET_FILE = os.path.join(WEB_ETC, "secret")
HOTSPOT_FILE = os.path.join(WEB_ETC, "hotspot.json")

UNITS = ["hblink3", "md380-emu", "dmrbot"]

SECRET_HINTS = ("KEY", "SECRET", "PASSWORD", "PASSPHRASE", "TOKEN")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 4 * 1024 * 1024


# ------------------------------------------------------------------ 基础

def _read(path, default=""):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return default


def _write(path, text, mode=0o600):
    d = os.path.dirname(path)
    if d and not os.path.isdir(d):
        os.makedirs(d, mode=0o700, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _secret_key():
    s = _read(SECRET_FILE).strip()
    if not s:
        s = secrets.token_hex(32)
        _write(SECRET_FILE, s)
    return s


app.secret_key = _secret_key()


def is_secret(key):
    k = key.upper()
    return any(h in k for h in SECRET_HINTS)


def load_auth():
    try:
        return json.loads(_read(AUTH_FILE))
    except ValueError:
        return {}


def save_auth(d):
    _write(AUTH_FILE, json.dumps(d, ensure_ascii=False))


def hash_pw(pw, salt=None):
    salt = salt or secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), 120000)
    return salt, h.hex()


def check_pw(pw):
    a = load_auth()
    if not a.get("salt"):
        return False
    _, h = hash_pw(pw, a["salt"])
    return secrets.compare_digest(h, a.get("hash", ""))


def init_auth():
    """首次启动时用 DMRWEB_PASSWORD 初始化，否则生成随机密码并打印到日志。"""
    if load_auth().get("hash"):
        return
    os.makedirs(WEB_ETC, mode=0o700, exist_ok=True)
    pw = os.environ.get("DMRWEB_PASSWORD", "").strip()
    generated = False
    if not pw:
        pw = secrets.token_urlsafe(12)
        generated = True
    salt, h = hash_pw(pw)
    save_auth({"salt": salt, "hash": h, "user": "admin"})
    if generated:
        print("=" * 60, flush=True)
        print("DMRWEB 初始密码: %s" % pw, flush=True)
        print("=" * 60, flush=True)


# ------------------------------------------------------------------ 登录

FAILS = {}
CSRF_KEY = "_csrf"


def login_required(fn):
    from functools import wraps

    @wraps(fn)
    def inner(*a, **kw):
        if not session.get("auth"):
            return redirect(url_for("login", next=request.path))
        return fn(*a, **kw)
    return inner


def csrf_token():
    t = session.get(CSRF_KEY)
    if not t:
        t = secrets.token_hex(16)
        session[CSRF_KEY] = t
    return t


app.jinja_env.globals["csrf_token"] = csrf_token
app.jinja_env.globals["now"] = lambda: datetime.now().strftime("%Y-%m-%d %H:%M")


@app.before_request
def _csrf_guard():
    if request.method == "POST" and request.endpoint != "login":
        tok = request.form.get("_csrf") or request.headers.get("X-CSRF")
        if not tok or tok != session.get(CSRF_KEY):
            abort(400, "CSRF token invalid")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        ip = request.remote_addr or "?"
        now = time.time()
        FAILS[ip] = [t for t in FAILS.get(ip, []) if now - t < 300]
        if len(FAILS[ip]) >= 5:
            flash("尝试次数过多，请 5 分钟后再试", "err")
            return render_template("login.html"), 429
        if check_pw(request.form.get("password", "")):
            session.clear()
            session["auth"] = True
            session[CSRF_KEY] = secrets.token_hex(16)
            FAILS.pop(ip, None)
            nxt = request.args.get("next") or url_for("dashboard")
            if not nxt.startswith("/"):
                nxt = url_for("dashboard")
            return redirect(nxt)
        FAILS[ip].append(now)
        flash("密码不对", "err")
    return render_template("login.html")


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))


# ------------------------------------------------------------------ env 文件

SECTION_RE = re.compile(r"^#\s*={3,}\s*(.*?)\s*={3,}\s*$")


def parse_env(text):
    """保留顺序与注释，返回条目列表。"""
    entries = []
    for line in text.splitlines():
        m = SECTION_RE.match(line)
        if m:
            entries.append({"type": "section", "text": m.group(1)})
            continue
        if not line.strip():
            entries.append({"type": "blank"})
            continue
        if line.lstrip().startswith("#"):
            entries.append({"type": "comment", "text": line})
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            entries.append({"type": "kv", "key": k.strip(), "value": v.strip()})
        else:
            entries.append({"type": "comment", "text": line})
    return entries


def render_env(entries):
    out = []
    for e in entries:
        if e["type"] == "section":
            out.append("# ========== %s ==========" % e["text"])
        elif e["type"] == "blank":
            out.append("")
        elif e["type"] == "comment":
            out.append(e["text"])
        else:
            out.append("%s=%s" % (e["key"], e["value"]))
    return "\n".join(out) + "\n"


def env_value(key, default=""):
    for e in parse_env(_read(ENV_FILE)):
        if e["type"] == "kv" and e["key"] == key:
            return e["value"].strip('"').strip("'")
    return default


def env_groups():
    groups, cur = [], {"name": "基础", "items": []}
    for e in parse_env(_read(ENV_FILE)):
        if e["type"] == "section":
            if cur["items"]:
                groups.append(cur)
            cur = {"name": e["text"], "items": []}
        elif e["type"] == "kv":
            cur["items"].append(e)
    if cur["items"]:
        groups.append(cur)
    return groups


def validate_value(v):
    if "\n" in v or "\r" in v:
        raise ValueError("值里不能有换行")
    if len(v) > 4000:
        raise ValueError("值太长")


def write_env_updates(form, add_key=None, add_val=None):
    entries = parse_env(_read(ENV_FILE))
    for e in entries:
        if e["type"] != "kv":
            continue
        k = e["key"]
        if "k_" + k not in form:
            continue
        raw = form.get("v_" + k, "")
        if is_secret(k) and raw == "":
            continue                      # 留空 = 不改
        validate_value(raw)
        if is_secret(k):
            e["value"] = '"%s"' % raw.replace('"', "")
        else:
            e["value"] = raw
    if add_key:
        add_key = add_key.strip().upper()
        if not re.match(r"^[A-Z0-9_]+$", add_key):
            raise ValueError("参数名只能是 A-Z0-9_")
        validate_value(add_val)
        exists = any(e["type"] == "kv" and e["key"] == add_key for e in entries)
        if exists:
            for e in entries:
                if e["type"] == "kv" and e["key"] == add_key:
                    e["value"] = add_val
        else:
            entries.append({"type": "blank"})
            entries.append({"type": "kv", "key": add_key, "value": add_val})
    _write(ENV_FILE, render_env(entries), 0o600)


# ------------------------------------------------------------------ 服务

def svc_state(unit):
    try:
        r = subprocess.run(["systemctl", "show", unit, "-p",
                            "ActiveState,SubState,MainPID,ActiveEnterTimestamp"],
                           capture_output=True, text=True, timeout=5)
        d = dict(l.split("=", 1) for l in r.stdout.strip().splitlines() if "=" in l)
        return {"unit": unit, "active": d.get("ActiveState", "?"),
                "sub": d.get("SubState", ""), "pid": d.get("MainPID", "")}
    except Exception:                              # noqa: BLE001
        return {"unit": unit, "active": "unknown", "sub": "", "pid": ""}


def svc_action(unit, action):
    if unit not in UNITS or action not in ("restart", "start", "stop"):
        abort(400)
    r = subprocess.run(["sudo", "-n", "systemctl", action, unit],
                       capture_output=True, text=True, timeout=30)
    return r.returncode == 0, (r.stderr or r.stdout).strip()


def journal(unit, lines=120):
    if unit not in UNITS:
        abort(400)
    r = subprocess.run(["journalctl", "-u", unit, "-n", str(lines),
                        "--no-pager", "-o", "short-iso"],
                       capture_output=True, text=True, timeout=10)
    if r.returncode != 0:
        r = subprocess.run(["sudo", "-n", "journalctl", "-u", unit,
                            "-n", str(lines), "--no-pager"],
                           capture_output=True, text=True, timeout=10)
    return r.stdout or r.stderr


# ------------------------------------------------------------------ 备份

def _backup_paths():
    return [
        ("/etc/dmrbot", "etc/dmrbot"),
        ("/etc/hblink3", "etc/hblink3"),
        ("/opt/dmrbot/dmrbot.py", "opt/dmrbot.py"),
        ("/opt/dmrbot/profile_extract.py", "opt/profile_extract.py"),
        ("/opt/dmrbot/run-dmrbot.sh", "opt/run-dmrbot.sh"),
        ("/var/lib/dmrbot/profiles", "var/profiles"),
        ("/etc/systemd/system/hblink3.service", "systemd/hblink3.service"),
        ("/etc/systemd/system/md380-emu.service", "systemd/md380-emu.service"),
        ("/etc/systemd/system/dmrbot.service", "systemd/dmrbot.service"),
        ("/etc/systemd/system/dmrweb.service", "systemd/dmrweb.service"),
    ]


def make_backup(note=""):
    os.makedirs(BACKUP_DIR, mode=0o700, exist_ok=True)
    name = "backup-%s.tar.gz" % datetime.now().strftime("%Y%m%d-%H%M%S")
    path = os.path.join(BACKUP_DIR, name)
    with tarfile.open(path, "w:gz") as tar:
        for src, arc in _backup_paths():
            if os.path.exists(src):
                tar.add(src, arcname=arc)
        info = json.dumps({"note": note, "created": datetime.now().isoformat()},
                          ensure_ascii=False).encode()
        ti = tarfile.TarInfo("MANIFEST.json")
        ti.size = len(info)
        tar.addfile(ti, io.BytesIO(info))
    os.chmod(path, 0o600)
    return name


def list_backups():
    out = []
    if not os.path.isdir(BACKUP_DIR):
        return out
    for n in sorted(os.listdir(BACKUP_DIR), reverse=True):
        if not n.endswith(".tar.gz"):
            continue
        p = os.path.join(BACKUP_DIR, n)
        st = os.stat(p)
        out.append({"name": n, "size": st.st_size,
                    "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S")})
    return out


def restore_backup(name):
    if not re.match(r"^backup-\d{8}-\d{6}\.tar\.gz$", name):
        raise ValueError("非法文件名")
    path = os.path.join(BACKUP_DIR, name)
    if not os.path.exists(path):
        raise ValueError("备份不存在")
    with tempfile.TemporaryDirectory() as td:
        with tarfile.open(path) as tar:
            for m in tar.getmembers():
                if m.name.startswith("/") or ".." in m.name.split("/"):
                    raise ValueError("备份内容异常")
            tar.extractall(td)
        mapping = [
            ("etc/dmrbot", "/etc/dmrbot"),
            ("etc/hblink3", "/etc/hblink3"),
            ("opt/dmrbot.py", "/opt/dmrbot/dmrbot.py"),
            ("opt/profile_extract.py", "/opt/dmrbot/profile_extract.py"),
            ("opt/run-dmrbot.sh", "/opt/dmrbot/run-dmrbot.sh"),
            ("var/profiles", "/var/lib/dmrbot/profiles"),
        ]
        for arc, dst in mapping:
            src = os.path.join(td, arc)
            if not os.path.exists(src):
                continue
            if os.path.isdir(src):
                if os.path.isdir(dst):
                    shutil.rmtree(dst, ignore_errors=True)
                shutil.copytree(src, dst)
            else:
                shutil.copy2(src, dst)
    for u in UNITS:
        svc_action(u, "restart")
    # 系统级 unit 需要 root，跳过并提示
    return "已恢复配置并重启服务（systemd unit 未覆盖，如需更新请重新运行 install.sh）"


# ------------------------------------------------------------------ provider 测试

def test_deepseek():
    import urllib.request
    key = env_value("LLM_API_KEY") or env_value("DEEPSEEK_API_KEY")
    base = (env_value("LLM_BASE_URL") or env_value("DEEPSEEK_BASE_URL",
                                                   "https://api.deepseek.com")).rstrip("/")
    model = env_value("LLM_MODEL") or env_value("DEEPSEEK_MODEL", "deepseek-chat")
    if not key:
        return False, "缺少 API Key"
    req = urllib.request.Request(
        base + "/chat/completions",
        data=json.dumps({"model": model,
                         "messages": [{"role": "user", "content": "ping"}],
                         "max_tokens": 8}).encode(),
        headers={"Authorization": "Bearer %s" % key,
                 "Content-Type": "application/json"})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            j = json.loads(r.read())
        dt = (time.time() - t0) * 1000
        return True, "HTTP %s，模型 %s，%d ms" % (r.status, j.get("model", model), dt)
    except Exception as e:                          # noqa: BLE001
        return False, repr(e)[:300]


def test_aliyun():
    key_id = env_value("ALIYUN_ACCESS_KEY_ID")
    key_secret = env_value("ALIYUN_ACCESS_KEY_SECRET")
    region = env_value("ALIYUN_NLS_REGION", "cn-shanghai")
    if not key_id or not key_secret:
        return False, "缺少 AccessKey"
    import base64
    import hashlib
    import hmac
    import uuid
    from urllib.parse import quote
    import urllib.request

    params = {
        "AccessKeyId": key_id, "Action": "CreateToken", "Format": "JSON",
        "RegionId": region, "SignatureMethod": "HMAC-SHA1",
        "SignatureNonce": str(uuid.uuid4()), "SignatureVersion": "1.0",
        "Timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "Version": "2019-02-28"}
    pe = lambda s: quote(str(s), safe="~")        # noqa: E731
    canon = "&".join("%s=%s" % (pe(k), pe(params[k])) for k in sorted(params))
    sts = "GET&%s&%s" % (pe("/"), pe(canon))
    sig = base64.b64encode(hmac.new((key_secret + "&").encode(), sts.encode(),
                                    hashlib.sha1).digest()).decode()
    url = "https://nls-meta.%s.aliyuncs.com/?%s&Signature=%s" % (region, canon, pe(sig))
    try:
        with urllib.request.urlopen(url, timeout=20) as r:
            j = json.loads(r.read())
        if "Token" in j:
            return True, "Token 可用，过期时间 %s" % time.strftime(
                "%Y-%m-%d %H:%M", time.localtime(j["Token"]["ExpireTime"]))
        return False, str(j)[:200]
    except Exception as e:                          # noqa: BLE001
        return False, repr(e)[:300]


def test_fish():
    import urllib.request
    key = env_value("FISH_API_KEY")
    ref = env_value("FISH_REFERENCE_ID")
    if not key or not ref:
        return False, "缺少 FishAudio Key 或音色 ID"
    body = {"text": "测试", "reference_id": ref, "format": "mp3", "latency": "normal"}
    req = urllib.request.Request(
        env_value("FISH_TTS_URL", "https://api.fish.audio/v1/tts"),
        data=json.dumps(body).encode(),
        headers={"Authorization": "Bearer %s" % key,
                 "Content-Type": "application/json",
                 "model": env_value("FISH_MODEL", "s3-pro-free")})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            data = r.read()
        return True, "HTTP %s，返回 %d 字节，%d ms" % (r.status, len(data),
                                                    (time.time() - t0) * 1000)
    except Exception as e:                          # noqa: BLE001
        return False, repr(e)[:300]


PROVIDER_TESTS = {
    "deepseek": test_deepseek,
    "aliyun": test_aliyun,
    "fish": test_fish,
}


# ------------------------------------------------------------------ 热点（SSH）

def hotspot_conf():
    try:
        return json.loads(_read(HOTSPOT_FILE) or "{}")
    except ValueError:
        return {}


def ssh_run(cmd, timeout=25, stdin=None):
    c = hotspot_conf()
    host, user, key = c.get("host"), c.get("user", "pi-star"), c.get("key")
    if not host:
        return 1, "", "未配置热点"
    args = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
            "-o", "ConnectTimeout=8", "-i", key, "%s@%s" % (user, host), cmd]
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                           input=stdin)
        return r.returncode, r.stdout, r.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "连接超时"


# ------------------------------------------------------------------ 路由

@app.route("/")
@login_required
def dashboard():
    states = [svc_state(u) for u in UNITS]
    info = {
        "hostname": os.uname().nodename,
        "uptime": _read("/proc/uptime").split()[0] if os.path.exists("/proc/uptime") else "?",
        "tailscale": tailscale_status(),
        "profiles": len([f for f in os.listdir(PROFILE_DIR) if f.endswith(".json")])
        if os.path.isdir(PROFILE_DIR) else 0,
        "backups": len(list_backups()),
    }
    return render_template("dashboard.html", states=states, info=info)


def tailscale_status():
    try:
        r = subprocess.run(["tailscale", "status", "--json"], capture_output=True,
                           text=True, timeout=5)
        if r.returncode != 0:
            return {"ok": False, "msg": "未安装或未登录"}
        j = json.loads(r.stdout)
        self_ = j.get("Self", {})
        peers = [p.get("HostName") for p in (j.get("Peer") or {}).values()
                 if (p.get("Online") or False)]
        return {"ok": True, "ip": (self_.get("TailscaleIPs") or [""])[0],
                "peers": peers[:20]}
    except Exception:                               # noqa: BLE001
        return {"ok": False, "msg": "未安装或未登录"}


@app.route("/config", methods=["GET", "POST"])
@login_required
def config():
    if request.method == "POST":
        try:
            add_key = request.form.get("add_key") or None
            add_val = request.form.get("add_val", "")
            write_env_updates(request.form, add_key, add_val)
            flash("已保存。需要重启服务生效。", "ok")
        except ValueError as e:
            flash("保存失败：%s" % e, "err")
        return redirect(url_for("config"))
    return render_template("config.html", groups=env_groups(), is_secret=is_secret)


@app.route("/prompt", methods=["GET", "POST"])
@login_required
def prompt():
    if request.method == "POST":
        text = request.form.get("prompt", "")
        if not text.strip():
            flash("提示词不能为空", "err")
        else:
            _write(PROMPT_FILE, text, 0o600)
            flash("提示词已保存", "ok")
        return redirect(url_for("prompt"))
    return render_template("prompt.html", prompt=_read(PROMPT_FILE))


@app.route("/providers")
@login_required
def providers():
    items = [
        {"id": "deepseek", "name": "LLM（OpenAI 兼容）",
         "fields": [("LLM_BASE_URL", "Base URL", "https://api.deepseek.com"),
                    ("LLM_API_KEY", "API Key", ""),
                    ("LLM_MODEL", "模型", "deepseek-chat")],
         "fallback": "也兼容 DEEPSEEK_* 旧键"},
        {"id": "aliyun", "name": "ASR（阿里云 NLS）",
         "fields": [("ALIYUN_ACCESS_KEY_ID", "AccessKey ID", ""),
                    ("ALIYUN_ACCESS_KEY_SECRET", "AccessKey Secret", ""),
                    ("ALIYUN_NLS_APPKEY", "AppKey", ""),
                    ("ALIYUN_NLS_REGION", "地域", "cn-shanghai")],
         "fallback": ""},
        {"id": "fish", "name": "TTS（FishAudio）",
         "fields": [("FISH_API_KEY", "API Key", ""),
                    ("FISH_REFERENCE_ID", "音色 ID", ""),
                    ("FISH_MODEL", "模型头", "s3-pro-free")],
         "fallback": ""},
    ]
    return render_template("providers.html", items=items,
                           values={k: env_value(k) for i in items for k, _, _ in i["fields"]})


@app.route("/providers/test/<name>", methods=["POST"])
@login_required
def provider_test(name):
    fn = PROVIDER_TESTS.get(name)
    if not fn:
        abort(404)
    ok, msg = fn()
    return {"ok": ok, "msg": msg}


@app.route("/memory")
@login_required
def memory():
    rows = []
    for kind, d in (("profile", PROFILE_DIR), ("conv", CONV_DIR)):
        if not os.path.isdir(d):
            continue
        for n in sorted(os.listdir(d)):
            if not n.endswith(".json"):
                continue
            p = os.path.join(d, n)
            st = os.stat(p)
            rows.append({"kind": kind, "name": n, "path": p,
                         "size": st.st_size,
                         "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%m-%d %H:%M")})
    return render_template("memory.html", rows=rows)


@app.route("/memory/<kind>/<name>")
@login_required
def memory_view(kind, name):
    d = PROFILE_DIR if kind == "profile" else CONV_DIR
    if not re.match(r"^[0-9A-Za-z_.-]+\.json$", name):
        abort(400)
    p = os.path.join(d, name)
    return render_template("memory_view.html", name=name, kind=kind,
                           body=_read(p))


@app.route("/memory/<kind>/<name>/delete", methods=["POST"])
@login_required
def memory_delete(kind, name):
    d = PROFILE_DIR if kind == "profile" else CONV_DIR
    if not re.match(r"^[0-9A-Za-z_.-]+\.json$", name):
        abort(400)
    try:
        os.remove(os.path.join(d, name))
        flash("已删除 %s" % name, "ok")
    except OSError as e:
        flash("删除失败：%s" % e, "err")
    return redirect(url_for("memory"))


@app.route("/backups")
@login_required
def backups():
    return render_template("backups.html", rows=list_backups())


@app.route("/backups/create", methods=["POST"])
@login_required
def backup_create():
    try:
        name = make_backup(request.form.get("note", ""))
        flash("已创建 %s" % name, "ok")
    except Exception as e:                          # noqa: BLE001
        flash("备份失败：%r" % e, "err")
    return redirect(url_for("backups"))


@app.route("/backups/download/<name>")
@login_required
def backup_download(name):
    if not re.match(r"^backup-\d{8}-\d{6}\.tar\.gz$", name):
        abort(400)
    return send_file(os.path.join(BACKUP_DIR, name), as_attachment=True)


@app.route("/backups/restore/<name>", methods=["POST"])
@login_required
def backup_restore(name):
    try:
        msg = restore_backup(name)
        flash(msg, "ok")
    except Exception as e:                          # noqa: BLE001
        flash("恢复失败：%r" % e, "err")
    return redirect(url_for("backups"))


@app.route("/backups/delete/<name>", methods=["POST"])
@login_required
def backup_delete(name):
    if not re.match(r"^backup-\d{8}-\d{6}\.tar\.gz$", name):
        abort(400)
    try:
        os.remove(os.path.join(BACKUP_DIR, name))
        flash("已删除", "ok")
    except OSError as e:
        flash("删除失败：%s" % e, "err")
    return redirect(url_for("backups"))


@app.route("/logs")
@login_required
def logs():
    unit = request.args.get("unit", "dmrbot")
    if unit not in UNITS:
        unit = "dmrbot"
    return render_template("logs.html", unit=unit, units=UNITS,
                           content=journal(unit, 200))


@app.route("/service/<unit>/<action>", methods=["POST"])
@login_required
def service_action(unit, action):
    ok, msg = svc_action(unit, action)
    flash(("%s %s" % (unit, action)) + (" 成功" if ok else " 失败：%s" % msg),
          "ok" if ok else "err")
    return redirect(request.referrer or url_for("dashboard"))


@app.route("/hotspot", methods=["GET", "POST"])
@login_required
def hotspot():
    conf = hotspot_conf()
    if request.method == "POST":
        act = request.form.get("act")
        if act == "save_conf":
            conf = {"host": request.form.get("host", "").strip(),
                    "user": request.form.get("user", "pi-star").strip(),
                    "key": request.form.get("key", "/var/lib/dmrweb/ssh/id_ed25519").strip()}
            _write(HOTSPOT_FILE, json.dumps(conf, ensure_ascii=False), 0o600)
            flash("热点连接信息已保存", "ok")
            return redirect(url_for("hotspot"))
        if act == "save_config":
            content = request.form.get("content", "")
            if "/etc/dmrgateway" not in content and "DMR Network" not in content:
                flash("内容不像 DMRGateway 配置，已拒绝", "err")
            else:
                rc, out, err = ssh_run(
                    "sudo tee /etc/dmrgateway >/dev/null && sudo systemctl restart dmrgateway",
                    stdin=content)
                flash("已写入并重启 DMRGateway" if rc == 0 else "失败：%s" % err, "ok" if rc == 0 else "err")
            return redirect(url_for("hotspot"))
        if act == "restart":
            unit = request.form.get("unit", "dmrgateway")
            if unit not in ("dmrgateway", "mmdvmhost"):
                abort(400)
            rc, out, err = ssh_run("sudo systemctl restart %s" % unit)
            flash("已重启 %s" % unit if rc == 0 else "失败：%s" % err, "ok" if rc == 0 else "err")
            return redirect(url_for("hotspot"))

    status = {"ok": False, "msg": "未配置热点"}
    gw_cfg, mmm_cfg = "", ""
    if conf.get("host"):
        rc, out, err = ssh_run("systemctl is-active dmrgateway; systemctl is-active mmdvmhost")
        status = {"ok": rc == 0, "raw": out.strip(),
                  "msg": "" if rc == 0 else err.strip()[:200]}
        if rc == 0:
            _, gw_cfg, _ = ssh_run("sudo cat /etc/dmrgateway")
            _, mmm_cfg, _ = ssh_run("sudo cat /etc/mmdvmhost")
    return render_template("hotspot.html", conf=conf, status=status,
                           gw_cfg=gw_cfg, mmm_cfg=mmm_cfg)


@app.errorhandler(400)
def bad_request(e):
    return render_template("error.html", code=400, msg=str(e)), 400


@app.errorhandler(404)
def not_found(e):
    return render_template("error.html", code=404, msg="页面不存在"), 404


init_auth()

if __name__ == "__main__":
    import sys
    if "--set-password" in sys.argv:
        pw = os.environ.get("DMRWEB_NEW_PASSWORD", "").strip()
        if not pw:
            pw = secrets.token_urlsafe(12)
        salt, h = hash_pw(pw)
        save_auth({"salt": salt, "hash": h, "user": "admin"})
        print("new password: %s" % pw)
        sys.exit(0)
    app.run(host="0.0.0.0", port=8080, debug=False)
