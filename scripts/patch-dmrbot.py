#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
给 narspt/DMRBot 打补丁（幂等）：
  1. 回复跟随接收时隙（原版固定 TS2）
  2. 去掉 rx/tx 的字节序交换（配合本项目的 md380-emu）
  3. AMBE 增益改 -6/-6（原版 -15/+10 会把上行推到 0dBFS 削波）
用法: patch-dmrbot.py /path/to/dmrbot.c
"""
import sys

MARK = "/* DMR-AI-GATEWAY PATCH */"


def patch(path):
    s = open(path, encoding="utf-8", errors="surrogateescape").read()
    changed = False

    if "rx_slot" not in s:
        old = "\tint64_t rx_streamid = -1;"
        new = (old + "\n\tuint8_t rx_slot = 0x00;   %s 0x00=TS1, 0x80=TS2" % MARK)
        if old not in s:
            raise SystemExit("找不到 rx_streamid 声明")
        s = s.replace(old, new, 1)
        changed = True

    old = "        uint8_t Slot = (buf[15] & 0x80) >> 7; //0: slot1, 1: slot2"
    if old in s and "rx_slot = buf[15] & 0x80;" not in s:
        s = s.replace(old, old + "\n        rx_slot = buf[15] & 0x80;", 1)
        changed = True

    for old, new in [
        ("buf[15] = 0x80 | (((tx_ambefcnt / 3) % 6) & 0x0F);",
         "buf[15] = rx_slot | (((tx_ambefcnt / 3) % 6) & 0x0F);"),
        ("buf[15] = 0x80 | (DMRMMDVM_FRAMETYPE_DATASYNC << 4) | MMDVM_SLOTTYPE_HEADER;",
         "buf[15] = rx_slot | (DMRMMDVM_FRAMETYPE_DATASYNC << 4) | MMDVM_SLOTTYPE_HEADER;"),
        ("buf[15] = 0x80 | (DMRMMDVM_FRAMETYPE_DATASYNC << 4) | MMDVM_SLOTTYPE_TERMINATOR;",
         "buf[15] = rx_slot | (DMRMMDVM_FRAMETYPE_DATASYNC << 4) | MMDVM_SLOTTYPE_TERMINATOR;"),
    ]:
        if old in s:
            s = s.replace(old, new)
            changed = True

    for var in ("buf", "ambebuf"):
        old = ("            for (int i=0; i < 160; i++) //swap byte order for all samples, "
               "AMBE3000 uses MSB first\n"
               "              ((unsigned short *)(&%s[6]))[i] = (((unsigned short *)(&%s[6]))[i] >> 8) "
               "| (((unsigned short *)(&%s[6]))[i] << 8);\n" % (var, var, var))
        if old in s:
            s = s.replace(old, "            // %s 不交换字节序（本项目 md380-emu 用小端）\n" % MARK)
            changed = True

    old = ("        for (int i=0; i < 160; i++) //swap byte order for all samples, "
           "AMBE3000 uses MSB first\n"
           "          ((unsigned short *)(&buf[6]))[i] = (((unsigned short *)(&buf[6]))[i] >> 8) "
           "| (((unsigned short *)(&buf[6]))[i] << 8);\n")
    if old in s:
        s = s.replace(old, "        // %s 不交换字节序（本项目 md380-emu 用小端）\n" % MARK)
        changed = True



    # ---- 私呼支持：收到私呼就私呼回给呼叫方，组呼仍回 TG ----
    if "rx_call_type" not in s:
        for line in s.splitlines():
            if "rx_slot = 0x00;" in line:
                s = s.replace(line, line + "\n\tuint8_t rx_call_type = 0; /* 0=group 1=private */", 1)
                break
        changed = True

    # 收：不再丢弃私呼
    if "(FrameType == DMRMMDVM_FRAMETYPE_DATASYNC) && (CallType == 0)" in s:
        s = s.replace("(FrameType == DMRMMDVM_FRAMETYPE_DATASYNC) && (CallType == 0)",
                      "(FrameType == DMRMMDVM_FRAMETYPE_DATASYNC)")
        changed = True
    if "((FrameType == DMRMMDVM_FRAMETYPE_VOICE) || (FrameType == DMRMMDVM_FRAMETYPE_VOICESYNC)) && (CallType == 0)" in s:
        s = s.replace("((FrameType == DMRMMDVM_FRAMETYPE_VOICE) || (FrameType == DMRMMDVM_FRAMETYPE_VOICESYNC)) && (CallType == 0)",
                      "((FrameType == DMRMMDVM_FRAMETYPE_VOICE) || (FrameType == DMRMMDVM_FRAMETYPE_VOICESYNC))")
        changed = True

    # 记录本次呼叫类型（两处 CallType 定义之后）
    if "rx_call_type = CallType;" not in s:
        s = s.replace("        uint8_t CallType = (buf[15] & 0x40) >> 6; //0: group call, 1: private call",
                      "        uint8_t CallType = (buf[15] & 0x40) >> 6; //0: group call, 1: private call\n"
                      "        rx_call_type = CallType; /* DMR-AI-GATEWAY PATCH */", 1)
        changed = True

    # 发：目标地址跟随收到的呼叫（私呼回呼叫方，组呼回 TG）
    if "tx_dst_id" not in s:
        s = s.replace("""          buf[8] = (host1_tg >> 16) & 0xff;
          buf[9] = (host1_tg >> 8) & 0xff;
          buf[10] = (host1_tg >> 0) & 0xff;""",
"""          { uint32_t tx_dst_id = rx_call_type ? (uint32_t)rx_srcid : (uint32_t)host1_tg; /* DMR-AI-GATEWAY PATCH */
            buf[8] = (tx_dst_id >> 16) & 0xff;
            buf[9] = (tx_dst_id >> 8) & 0xff;
            buf[10] = (tx_dst_id >> 0) & 0xff; }""")
        changed = True

    if "buf[15] = rx_slot | (DMRMMDVM_FRAMETYPE_DATASYNC << 4) | MMDVM_SLOTTYPE_HEADER;" in s:
        s = s.replace("buf[15] = rx_slot | (DMRMMDVM_FRAMETYPE_DATASYNC << 4) | MMDVM_SLOTTYPE_HEADER;",
                      "buf[15] = rx_slot | (rx_call_type ? 0x40 : 0x00) | (DMRMMDVM_FRAMETYPE_DATASYNC << 4) | MMDVM_SLOTTYPE_HEADER;")
        changed = True
    if "buf[15] = rx_slot | (DMRMMDVM_FRAMETYPE_DATASYNC << 4) | MMDVM_SLOTTYPE_TERMINATOR;" in s:
        s = s.replace("buf[15] = rx_slot | (DMRMMDVM_FRAMETYPE_DATASYNC << 4) | MMDVM_SLOTTYPE_TERMINATOR;",
                      "buf[15] = rx_slot | (rx_call_type ? 0x40 : 0x00) | (DMRMMDVM_FRAMETYPE_DATASYNC << 4) | MMDVM_SLOTTYPE_TERMINATOR;")
        changed = True
    if "buf[15] = rx_slot | (((tx_ambefcnt / 3) % 6) & 0x0F);" in s:
        s = s.replace("buf[15] = rx_slot | (((tx_ambefcnt / 3) % 6) & 0x0F);",
                      "buf[15] = rx_slot | (rx_call_type ? 0x40 : 0x00) | (((tx_ambefcnt / 3) % 6) & 0x0F);")
        changed = True

    # 结束帧的目标地址也要跟随（12 空格缩进的那一处）
    if "/* term */" not in s:
        old_term = """            buf[8] = (host1_tg >> 16) & 0xff;
            buf[9] = (host1_tg >> 8) & 0xff;
            buf[10] = (host1_tg >> 0) & 0xff;"""
        if old_term in s:
            s = s.replace(old_term, """            { uint32_t tx_dst_id = rx_call_type ? (uint32_t)rx_srcid : (uint32_t)host1_tg; /* term */
              buf[8] = (tx_dst_id >> 16) & 0xff;
              buf[9] = (tx_dst_id >> 8) & 0xff;
              buf[10] = (tx_dst_id >> 0) & 0xff; }""")
            changed = True

    # LC 里写呼叫类型（私呼需要 FLCO=3，否则电台按组呼处理）
    if "uint8_t call_type" not in s:
        s = s.replace("void generate_header()", "void generate_header(uint8_t call_type)", 1)
        s = s.replace("\t\tmemset(lc, 0, sizeof(lc));",
                      "\t\tmemset(lc, 0, sizeof(lc));\n\t\tlc[0] = call_type ? 0x03 : 0x00; /* 0=组呼 3=私呼 */", 1)
        s = s.replace("\t\tgenerate_header();", "\t\tgenerate_header(0);", 1)
        s = s.replace("          generate_header();", "          generate_header(rx_call_type);", 1)
        s = s.replace("            generate_header();", "            generate_header(rx_call_type);", 1)
        changed = True

    # 去掉固定的 1s+1s 等待：收尾/起发都立即进行
    for old, new in [
        ("            rx_endt = time(NULL)+1;\n",
         "            rx_endt = time(NULL); /* 立即处理 */\n"),
        ("            rx_endt = time(NULL)+1; //wait a bit more before starting the pending tx",
         "            rx_endt = time(NULL); // %s 不再等待" % MARK),
        ("          rx_endt = time(NULL)+1; //wait a bit more before starting tx, allow rx to check if someone else tx",
         "          rx_endt = time(NULL); // %s 不再等待" % MARK),
        ("    if (rx_endt && (time(NULL) > rx_endt)) { //rx end",
         "    if (rx_endt && (time(NULL) >= rx_endt)) { //rx end %s" % MARK),
    ]:
        if old in s:
            s = s.replace(old, new)
            changed = True

    s = s.replace("#define AMBE_ENCODE_GAIN -15", "#define AMBE_ENCODE_GAIN -6")
    s = s.replace("#define AMBE_DECODE_GAIN 10", "#define AMBE_DECODE_GAIN -6")

    if changed:
        open(path, "w", encoding="utf-8", errors="surrogateescape").write(s)
    print("patched" if changed else "already patched")


if __name__ == "__main__":
    patch(sys.argv[1] if len(sys.argv) > 1 else "dmrbot.c")
