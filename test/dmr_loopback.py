#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
/opt/dmrbot/test/dmr_loopback.py  —— 无射频条件���的 DMR 链路回环测试

扮演热点 (1234567) 登录 VPS 上的 HBlink3：
  1. RPTL / RPTK / RPTC 登录
  2. 用 md380-emu (AMBEServer) 把 8k PCM 编成 AMBE，装进 DMRD 帧发出去
     —— 相当于电台 PTT
  3. 收 DMRBot(7654321) 回传的 DMRD，解码成 wav 存盘
     —— 相当于电台听到回复

用法:
  sudo -u dmrbot /opt/dmrbot/venv/bin/python /opt/dmrbot/test/dmr_loopback.py \
      --wav /opt/dmrbot/test/rx-question.wav [--wait 45]
"""
import argparse
import hashlib
import os
import random
import shlex
import socket
import struct
import sys
import time

BASE = "/opt/dmrbot"
ENV_FILE = "/etc/dmrbot/dmrbot.env"

MASTER = ("127.0.0.1", 54000)
AMBE = ("127.0.0.1", 2470)

OUR_ID = 1234567          # 扮演热点
BOT_ID = 7654321
TGID = 114514
TS_BIT = 0x00             # 0x00=TS1, 0x80=TS2
CALL_PRIVATE = False      # True = 私呼
DST_ID = 0                # 私呼目的 ID
SRC_ID = 0                # 帧里的源 ID

SLOTTYPE_HEADER = 1
SLOTTYPE_TERM = 2
FRAMETYPE_VOICE = 0
FRAMETYPE_VOICESYNC = 1
FRAMETYPE_DATASYNC = 2


def load_env(path=ENV_FILE):
    env = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            v = v.strip()
            if v[:1] in ("'", '"'):
                v = " ".join(shlex.split(v))
            env[k.strip()] = v
    return env


def wav_to_pcm(path):
    """读 8k/16bit/mono PCM 数据（跳过 44 字节头，够用）。"""
    with open(path, "rb") as f:
        data = f.read()
    return data[44:]


class Ambe:
    def __init__(self, addr=AMBE):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.settimeout(3)
        self.addr = addr
        # 与 DMRBot 启动时一致：增益与 ratep 参数
        self.sock.sendto(bytes([0x61, 0x00, 0x03, 0x00, 0x4B, 0xF4, 0]),
                         self.addr)  # 模拟电台正常语音电平 (-12 dB 编码增益)
        self.sock.sendto(bytes([0x61, 0x00, 0x0D, 0x00, 0x0A, 0x04, 0x31, 0x07,
                                0x54, 0x24, 0x00, 0x00, 0x00, 0x00, 0x00, 0x6F, 0x48]),
                         self.addr)

    def encode(self, pcm320):
        assert len(pcm320) == 320
        self.sock.sendto(bytes([0x61, 0x01, 0x42, 0x02, 0x00, 160]) + pcm320, self.addr)
        while True:
            data, _ = self.sock.recvfrom(1024)
            if len(data) == 15 and data[0] == 0x61 and data[3] == 0x01:
                return data[6:15]

    def decode(self, ambe9):
        assert len(ambe9) == 9
        self.sock.sendto(bytes([0x61, 0x00, 0x0B, 0x01, 0x01, 72]) + ambe9, self.addr)
        while True:
            data, _ = self.sock.recvfrom(2048)
            if len(data) == 4 + 2 + 320 and data[0] == 0x61 and data[3] == 0x02:
                return data[6:326]


def build_dmrd(seq, src, dst, rptr, flags, stream_id, f0, f1, f2):
    """55 字节 DMRD —— 与 DMRBot 的解析布局一致。"""
    b = bytearray(55)
    b[0:4] = b"DMRD"
    b[4] = seq & 0xFF
    b[5:8] = src.to_bytes(3, "big")
    b[8:11] = dst.to_bytes(3, "big")
    b[11:15] = rptr.to_bytes(4, "big")
    b[15] = flags
    b[16:20] = struct.pack("<I", stream_id & 0xFFFFFFFF)
    b[20:29] = f0
    b[29:33] = f1[0:4]
    b[33] = f1[4] & 0xF0          # 高半字节
    b[39] = f1[4] & 0x0F          # 低半字节放在 39
    b[40:44] = f1[5:9]
    b[44:53] = f2
    return bytes(b)


def login(sock, pw, callsign="N0CALL"):
    myid = OUR_ID.to_bytes(4, "big")
    sock.sendto(b"RPTL" + myid, MASTER)

    def expect(tag):
        deadline = time.time() + 10
        while time.time() < deadline:
            sock.settimeout(deadline - time.time())
            data, _ = sock.recvfrom(1024)
            if data[:6] == b"RPTACK":
                print("  <<< RPTACK", flush=True)
                return data
            print("  <<< (ignored) %r" % data[:12], flush=True)
        raise TimeoutError("no RPTACK for %s" % tag)

    ack = expect("RPTL")
    # HBlink3 的挑战: RPTACK(6) + SALT(4)；哈希 = sha256(SALT + PASSPHRASE)
    salt = ack[6:10]
    digest = hashlib.sha256(salt + pw.encode()).digest()
    sock.sendto(b"RPTK" + myid + digest, MASTER)
    expect("RPTK")

    conf = "%-8.8s%09u%09u%02u%02u%8.8s%9.9s%03d%-20.20s%-19.19s%c%-124.124s%-40.40s%-40.40s" % (
        callsign[:8], 438800000, 438800000, 1, 1,
        "0.0", "0.0", 0, "AnyTone", "AT-D878UV", "4",
        "http://127.0.0.1", "20260101", "MMDVM")
    sock.sendto(b"RPTC" + myid + conf.encode(), MASTER)
    expect("RPTC")
    print("  logged in as %d" % OUR_ID, flush=True)


def main():
    global OUR_ID, TS_BIT
    ap = argparse.ArgumentParser()
    ap.add_argument("--wav", default=os.path.join(BASE, "test", "rx-question.wav"))
    ap.add_argument("--wait", type=float, default=60.0,
                    help="发完后等待机器人回复的秒数")
    ap.add_argument("--out", default=os.path.join(BASE, "test", "tx-from-bot.wav"))
    ap.add_argument("--id", type=int, default=OUR_ID, help="登录 HBlink 的虚拟热点 ID")
    ap.add_argument("--ts", type=int, default=1, choices=(1, 2), help="发送时隙")
    ap.add_argument("--call", choices=("group", "private"), default="group",
                    help="group=发到 TG；private=私呼 --dst 指定的 ID")
    ap.add_argument("--dst", type=int, default=0, help="目的 ID（私呼时用）")
    ap.add_argument("--src", type=int, default=0, help="帧里的源 ID（默认用登录 ID）")
    ap.add_argument("--ambe-port", type=int, default=2470,
                    help="本地 AMBEServer 端口（测试时可指向独立实例，避免与 DMRBot 抢状态）")
    args = ap.parse_args()

    global TS_BIT, TGID, CALL_PRIVATE, DST_ID, SRC_ID
    OUR_ID = args.id
    CALL_PRIVATE = (args.call == "private")
    SRC_ID = args.src or OUR_ID
    if CALL_PRIVATE and args.dst:
        DST_ID = args.dst
    elif CALL_PRIVATE:
        DST_ID = BOT_ID
    TS_BIT = 0x00 if args.ts == 1 else 0x80
    env = load_env()
    pw = env["HBLINK_PASSPHRASE"]

    pcm = wav_to_pcm(args.wav)
    # 每 320 字节 = 20ms；每 3 帧（960 字节）打成 1 个 DMRD
    n = len(pcm) // 960 * 3
    print("input: %s  pcm=%d bytes  ambe_frames=%d" % (args.wav, len(pcm), n), flush=True)

    ambe = Ambe(("127.0.0.1", args.ambe_port))
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("0.0.0.0", 0))
    login(sock, pw)

    stream_id = random.getrandbits(32)
    seq = 0

    # ---- 语音头
    hdr_flags = TS_BIT | (0x40 if CALL_PRIVATE else 0) | (FRAMETYPE_DATASYNC << 4) | SLOTTYPE_HEADER
    sock.sendto(build_dmrd(seq, SRC_ID, (DST_ID if CALL_PRIVATE else TGID), OUR_ID, hdr_flags, stream_id,
                           b"\x00" * 9, b"\x00" * 9, b"\x00" * 9), MASTER)
    time.sleep(0.05)

    # ---- 语音帧
    t0 = time.time()
    frames = []
    burst = 0
    for i in range(n):
        chunk = pcm[i * 320:(i + 1) * 320]
        if len(chunk) < 320:
            break
        fr_ambe = ambe.encode(chunk)
        with open("/tmp/sent.ambe", "ab") as df:
            df.write(fr_ambe)
        frames.append(fr_ambe)
        if len(frames) == 3:
            seq = (seq + 1) & 0xFF
            counter = burst % 6
            ftype = FRAMETYPE_VOICESYNC if counter == 0 else FRAMETYPE_VOICE
            flags = TS_BIT | (0x40 if CALL_PRIVATE else 0) | (ftype << 4) | counter
            sock.sendto(build_dmrd(seq, SRC_ID, (DST_ID if CALL_PRIVATE else TGID), OUR_ID, flags, stream_id,
                                   frames[0], frames[1], frames[2]), MASTER)
            frames = []
            burst += 1
            # 3 帧 = 60ms，按实时节奏发送
            target = t0 + ((i + 1) / 50.0)
            dt = target - time.time()
            if dt > 0:
                time.sleep(dt)
    print("sent %d frames (%.1fs audio)" % (n, n * 0.02), flush=True)

    # ---- 结束帧
    time.sleep(0.06)
    seq = (seq + 1) & 0xFF
    term_flags = TS_BIT | (0x40 if CALL_PRIVATE else 0) | (FRAMETYPE_DATASYNC << 4) | SLOTTYPE_TERM
    sock.sendto(build_dmrd(seq, SRC_ID, (DST_ID if CALL_PRIVATE else TGID), OUR_ID, term_flags, stream_id,
                           b"\x00" * 9, b"\x00" * 9, b"\x00" * 9), MASTER)
    print("terminator sent; waiting up to %.0fs for bot reply..." % args.wait, flush=True)

    # ---- 等机器人回传
    out = bytearray()
    rx_frames = 0
    deadline = time.time() + args.wait
    while time.time() < deadline:
        sock.settimeout(max(0.2, deadline - time.time()))
        try:
            data, _ = sock.recvfrom(2048)
        except socket.timeout:
            break
        if data[:7] == b"MSTPING":
            sock.sendto(b"MSTPONG" + OUR_ID.to_bytes(4, "big"), MASTER)
            continue
        if len(data) != 55 or data[:4] != b"DMRD":
            continue
        src = int.from_bytes(data[5:8], "big")
        if src != BOT_ID:
            continue
        ftype = (data[15] & 0x30) >> 4
        slot = (data[15] & 0x80) >> 7
        if ftype == FRAMETYPE_DATASYNC:
            dst = int.from_bytes(data[8:11], "big")
            print("  <<< bot stream %s (slot%d src=%d dst=%d %s)"
                  % ("header" if (data[15] & 0x0F) == 1 else "term", slot + 1, src, dst,
                     "private" if (data[15] & 0x40) else "group"), flush=True)
            continue
        fr = [data[20:29],
              data[29:33] + bytes([((data[33] & 0xF0) | (data[39] & 0x0F))]) + data[40:44],
              data[44:53]]
        for a in fr:
            try:
                out += ambe.decode(a)
                rx_frames += 1
            except socket.timeout:
                print("  !! ambe decode timeout", flush=True)
    print("decoded %d ambe frames = %.2fs" % (rx_frames, rx_frames * 0.02), flush=True)

    if out:
        header = bytearray(44)
        header[0:4] = b"RIFF"
        header[4:8] = struct.pack("<I", 36 + len(out))
        header[8:12] = b"WAVEfmt "
        header[12:16] = struct.pack("<I", 16)
        header[16:18] = struct.pack("<H", 1)
        header[18:20] = struct.pack("<H", 1)
        header[20:24] = struct.pack("<I", 8000)
        header[24:28] = struct.pack("<I", 16000)
        header[28:30] = struct.pack("<H", 2)
        header[30:32] = struct.pack("<H", 16)
        header[32:36] = b"data"
        header[36:40] = struct.pack("<I", len(out))
        with open(args.out, "wb") as f:
            f.write(bytes(header) + bytes(out))
        print("wrote %s (%d bytes)" % (args.out, 44 + len(out)), flush=True)
        return 0
    print("no audio received from bot", flush=True)
    return 2


if __name__ == "__main__":
    sys.exit(main())
