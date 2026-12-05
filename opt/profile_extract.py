#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
/opt/dmrbot/profile_extract.py — 异步抽取长期档案

由 dmrbot.py 在写完 tx.wav 之后以子进程启动，不阻塞语音发射：
    python3 profile_extract.py <dmr_id> <用户原话> <助手回复>

把用户陈述的稳定信息（称呼、口味、作息、长期在忙的事、带日期的大事）
抽成 JSON，合并进 /var/lib/dmrbot/profiles/<dmr_id>.json。
"""
import fcntl
import json
import os
import re
import shlex
import sys
import time

import requests

BASE = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.getenv("DMRBOT_ENV", "/etc/dmrbot/dmrbot.env")


def load_env():
    try:
        with open(ENV_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                v = v.strip()
                if v[:1] in ("'", '"'):
                    try:
                        v = " ".join(shlex.split(v))
                    except ValueError:
                        v = v.strip("'\"")
                os.environ.setdefault(k.strip(), v)
    except OSError:
        pass


EXTRACT_PROMPT = """你是信息抽取器。从对话中提取“值得长期记住”的用户信息，只输出一个 JSON 对象，不要解释。
格式：
{"nickname": "", "facts": [], "events": [{"date": "YYYY-MM-DD", "text": ""}]}
规则：
1. 只记录用户本人陈述的、稳定的信息：怎么称呼自己、口味、作息、长期在忙的事、在意的大事。
2. 不记录寒暄、情绪、临时的天气话题，不臆测。
3. events 只用于带明确日期的事（面试、考试、出行）；日期不确定就不要写这条。
4. 没有可记的就输出 {}。
今天日期：<<TODAY>>
对话：
用户：<<USER>>
助手：<<REPLY>>
"""


def ask_json(user_text, reply_text):
    base = (os.environ.get("LLM_BASE_URL")
            or os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com")).rstrip("/")
    body = {
        "model": os.environ.get("LLM_MODEL") or os.environ.get("DEEPSEEK_MODEL", "deepseek-chat"),
        "messages": [{
            "role": "user",
            "content": (EXTRACT_PROMPT
                        .replace("<<TODAY>>", time.strftime("%Y-%m-%d"))
                        .replace("<<USER>>", user_text[:500])
                        .replace("<<REPLY>>", reply_text[:300])),
        }],
        "temperature": 0.0,
        "max_tokens": 400,
        "stream": False,
        "response_format": {"type": "json_object"},
    }
    effort = os.environ.get("LLM_REASONING_EFFORT", "").strip()
    if effort:
        body["reasoning_effort"] = "low"
    r = requests.post(
        base + "/chat/completions",
        headers={"Authorization": "Bearer %s"
                 % (os.environ.get("LLM_API_KEY") or os.environ["DEEPSEEK_API_KEY"]),
                 "Content-Type": "application/json"},
        json=body, timeout=25)
    r.raise_for_status()
    txt = r.json()["choices"][0]["message"]["content"]
    txt = re.sub(r"^```(?:json)?|```$", "", txt.strip(), flags=re.M).strip()
    return json.loads(txt)


def main():
    if len(sys.argv) < 4:
        return 2
    uid, user_text, reply_text = sys.argv[1], sys.argv[2], sys.argv[3]
    load_env()

    os.makedirs("/var/lib/dmrbot/profiles", mode=0o700, exist_ok=True)
    lock_path = "/var/lib/dmrbot/.profile-%s.lock" % re.sub(r"\W", "", uid)
    with open(lock_path, "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            memo = ask_json(user_text, reply_text)
        except Exception as e:      # noqa: BLE001
            print("extract failed:", repr(e), flush=True)
            return 1
        if not memo:
            return 0
        sys.path.insert(0, BASE)
        import dmrbot
        dmrbot.profile_merge(uid, memo)
        print("extracted:", json.dumps(memo, ensure_ascii=False)[:200], flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
