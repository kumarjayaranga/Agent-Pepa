#!/usr/bin/env python3
"""Make a Windows .lnk from an existing one, replacing its text fields and icon.
Keeps the target (ID list / link info) of the template unless --target-args only changes arguments.
Usage: relink.py TEMPLATE OUT --name .. --workdir .. --args .. --icon ..
"""
import argparse, struct

p = argparse.ArgumentParser()
p.add_argument("template"); p.add_argument("out")
p.add_argument("--name"); p.add_argument("--workdir"); p.add_argument("--args"); p.add_argument("--icon")
a = p.parse_args()

b = open(a.template, "rb").read()
flags = struct.unpack_from("<I", b, 0x14)[0]
assert flags & 0x80, "template must be unicode"
pos = 0x4C
if flags & 0x01:
    pos += 2 + struct.unpack_from("<H", b, pos)[0]
if flags & 0x02:
    pos += struct.unpack_from("<I", b, pos)[0]
head = bytearray(b[:pos])

# StringData in order: name, relative path, working dir, arguments, icon location
order = [(0x04, "name"), (0x08, "relpath"), (0x10, "workdir"), (0x20, "args"), (0x40, "icon")]
strings = {}
for bit, key in order:
    if flags & bit:
        n = struct.unpack_from("<H", b, pos)[0]
        strings[key] = b[pos + 2:pos + 2 + n * 2].decode("utf-16le")
        pos += 2 + n * 2
for key in ("name", "workdir", "args", "icon"):
    v = getattr(a, key)
    if v is not None:
        strings[key] = v
new_flags = flags
for bit, key in order:
    new_flags = (new_flags | bit) if key in strings else (new_flags & ~bit)

# ExtraData blocks: drop the old icon/property-store blocks, add a fresh icon block
extra = []
while pos + 4 <= len(b):
    size = struct.unpack_from("<I", b, pos)[0]
    if size < 4:
        break
    sig = struct.unpack_from("<I", b, pos + 4)[0]
    if sig not in (0xA0000007, 0xA0000009):  # icon env, property store (has stale ids)
        extra.append(b[pos:pos + size])
    pos += size
if a.icon:
    ansi = a.icon.encode("mbcs" if False else "latin-1", "replace")[:259].ljust(260, b"\0")
    uni = a.icon.encode("utf-16le")[:518].ljust(520, b"\0")
    extra.append(struct.pack("<II", 0x314, 0xA0000007) + ansi + uni)
    new_flags |= 0x4000  # HasExpIcon
    struct.pack_into("<i", head, 0x38, 0)  # icon index 0 for a .ico file
else:
    new_flags &= ~0x4000
struct.pack_into("<I", head, 0x14, new_flags)

out = bytes(head)
for bit, key in order:
    if key in strings:
        s = strings[key]
        out += struct.pack("<H", len(s)) + s.encode("utf-16le")
out += b"".join(extra) + b"\0\0\0\0"
open(a.out, "wb").write(out)
print("wrote", a.out, len(out), "bytes;", {k: v for k, v in strings.items()})
