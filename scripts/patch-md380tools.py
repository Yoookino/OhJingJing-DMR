#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 narspt/md380tools 的构建脚本从 Python 2 移植到 Python 3（幂等）。"""
import re
import sys

ROOT = sys.argv[1] if len(sys.argv) > 1 else "/usr/local/src/md380tools"


def patch_fw():
    p = ROOT + "/md380_fw.py"
    s = open(p, encoding="utf-8", errors="surrogateescape").read()
    n = 0

    # key = ('00aa...').decode('hex')  ->  bytes.fromhex(...)
    if "key = ('00aa8989" in s:
        s = s.replace("key = ('00aa8989", "key = bytes.fromhex('00aa8989", 1)
        n += 1
    if "d88976e2').decode('hex')" in s:
        s = s.replace("d88976e2').decode('hex')", "d88976e2')", 1)
        n += 1

    for a, b in ((".iterkeys()", ".keys()"), (".itervalues()", ".values()"),
                 (".iteritems()", ".items()")):
        if a in s:
            s = s.replace(a, b)
            n += 1

    old_xor = """        out = b''
        l = max(len(a), len(b))
        for i in range(l):
            out += chr(ord(a[i % len(a)]) ^ ord(b[i % len(b)]))
        return out"""
    new_xor = """        if isinstance(a, str):
            a = a.encode('latin-1')
        if isinstance(b, str):
            b = b.encode('latin-1')
        la, lb = len(a), len(b)
        return bytes(a[i % la] ^ b[i % lb] for i in range(max(la, lb)))"""
    if old_xor in s:
        s = s.replace(old_xor, new_xor, 1)
        n += 1

    old_assert = """        assert header[0].startswith(self.magic)
        assert header[1].startswith(self.jst)
        assert header[3].startswith(self.foo)
        assert header[4] == self.bar"""
    new_assert = """        _b = lambda x: x if isinstance(x, (bytes, bytearray)) else x.encode('latin-1')
        assert header[0].startswith(_b(self.magic))
        assert header[1].startswith(_b(self.jst))
        assert header[3].startswith(_b(self.foo))
        assert header[4] == _b(self.bar)"""
    if old_assert in s:
        s = s.replace(old_assert, new_assert, 1)
        n += 1

    if "hl = binascii.hexlify(input[i:i + 16])" in s:
        s = s.replace("hl = binascii.hexlify(input[i:i + 16])",
                      'hl = binascii.hexlify(input[i:i + 16]).decode("ascii")', 1)
        n += 1

    if s.startswith("#!/usr/bin/env python2"):
        s = s.replace("#!/usr/bin/env python2", "#!/usr/bin/env python3", 1)
        n += 1

    if n:
        open(p, "w", encoding="utf-8", errors="surrogateescape").write(s)
    print("md380_fw.py patched (%d changes)" % n)


def patch_hexdump():
    p = ROOT + "/md380_fw.py"
    s = open(p, encoding="utf-8", errors="surrogateescape").read()
    if "binascii.hexlify(input[i:i + 16]).decode" in s:
        return
    s = re.sub(r"hl = binascii\.hexlify\(input\[i:i \+ 16\]\)",
               'hl = binascii.hexlify(input[i:i + 16]).decode("ascii")', s)
    open(p, "w", encoding="utf-8", errors="surrogateescape").write(s)


patch_fw()
patch_hexdump()
