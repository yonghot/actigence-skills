import re
import struct
import sys
import zipfile
import zlib
import xml.etree.ElementTree as ET
from xml.parsers import expat

END = 0xFFFFFFFA
MAX_TEXT_BYTES = 128 << 20


def read_cfb(d):
    ss = 1 << struct.unpack_from("<H", d, 30)[0]
    mss = 1 << struct.unpack_from("<H", d, 32)[0]
    dir_start, = struct.unpack_from("<I", d, 48)
    cutoff, minifat_start, n_minifat, difat_start, n_difat = struct.unpack_from("<IIIII", d, 56)
    per = ss // 4
    total = len(d) // ss
    # every sector is read about once in a sane file; crafted loops would otherwise re-read forever
    budget = [2 * len(d) + (1 << 20)]

    def spend(n):
        budget[0] -= n
        if budget[0] < 0:
            raise ValueError("corrupt compound file (sector chains loop)")

    def sec(i):
        return d[(i + 1) * ss:(i + 2) * ss]

    difat = list(struct.unpack_from("<109I", d, 76))
    s = difat_start
    for _ in range(min(n_difat, total + 1)):
        if s >= END:
            break
        e = struct.unpack("<%dI" % per, sec(s))
        difat += e[:-1]
        s = e[-1]
    fat = []
    fat_secs = set()
    for s in difat:
        if s < END and s not in fat_secs:
            if len(fat_secs) >= 2 * (total // per) + 16:
                raise ValueError("corrupt compound file (too many FAT sectors)")
            fat_secs.add(s)
            fat += struct.unpack("<%dI" % per, sec(s))

    def chain(s, limit=None):
        out = []
        for _ in range(len(fat) + 1 if limit is None else min(limit, len(fat) + 1)):
            if s >= END:
                break
            spend(ss)
            out.append(sec(s))
            s = fat[s]
        return b"".join(out)

    dirs = chain(dir_start)
    ents = []
    for i in range(0, len(dirs), 128):
        e = dirs[i:i + 128]
        nl, = struct.unpack_from("<H", e, 64)
        if nl < 2:
            ents.append(None)
            continue
        left, right, child = struct.unpack_from("<III", e, 68)
        start, = struct.unpack_from("<I", e, 116)
        size, = struct.unpack_from("<Q", e, 120)
        if ss == 512:
            size &= 0xFFFFFFFF
        ents.append((e[:nl - 2].decode("utf-16le"), e[66], left, right, child, start, size))

    mini = chain(ents[0][5])
    minifat = []
    if n_minifat:
        mf = chain(minifat_start)
        minifat = struct.unpack("<%dI" % (len(mf) // 4), mf)

    def stream(start, size):
        if size >= cutoff:
            return chain(start, size // ss + 1)[:size]
        out = []
        s = start
        for _ in range(min(len(minifat) + 1, size // mss + 1)):
            if s >= END:
                break
            spend(mss)
            out.append(mini[s * mss:(s + 1) * mss])
            s = minifat[s]
        return b"".join(out)[:size]

    files = {}
    stack = [(ents[0][4], "")]
    seen = set()
    while stack:
        i, prefix = stack.pop()
        if i >= len(ents) or ents[i] is None or i in seen:
            continue
        seen.add(i)
        name, typ, left, right, child, start, size = ents[i]
        stack += [(left, prefix), (right, prefix)]
        if typ == 2:
            files[prefix + name] = stream(start, size)
        elif typ == 1:
            stack.append((child, prefix + name + "/"))
    return files


def para_text(t):
    s = []
    i = 0
    while i + 2 <= len(t):
        c, = struct.unpack_from("<H", t, i)
        if c >= 32:
            s.append(chr(c))
            i += 2
        elif c in (0, 10, 13) or c >= 24:
            # char controls are 1 WCHAR wide; every other control below 32 occupies 8 WCHARs
            s.append("\n" if c == 10 else "-" if c == 24 else " " if c >= 30 else "")
            i += 2
        else:
            if c == 9:
                s.append("\t")
            i += 16
    return "".join(s).encode("utf-16le", "surrogatepass").decode("utf-16le", "replace")


def _aes_tables():
    sbox = [0] * 256
    p = q = 1
    while True:
        p = (p ^ (p << 1) ^ (0x1B if p & 0x80 else 0)) & 0xFF
        q ^= (q << 1) & 0xFF
        q ^= (q << 2) & 0xFF
        q ^= (q << 4) & 0xFF
        if q & 0x80:
            q ^= 0x09
        x = q
        for r in (1, 2, 3, 4):
            x ^= ((q << r) | (q >> (8 - r))) & 0xFF
        sbox[p] = x ^ 0x63
        if p == 1:
            break
    sbox[0] = 0x63
    inv = [0] * 256
    for i, v in enumerate(sbox):
        inv[v] = i

    def mul(a, b):
        r = 0
        while b:
            if b & 1:
                r ^= a
            a = ((a << 1) ^ (0x1B if a & 0x80 else 0)) & 0xFF
            b >>= 1
        return r

    return sbox, inv, [[mul(i, k) for i in range(256)] for k in (14, 11, 13, 9)]


SBOX, INV, (M14, M11, M13, M9) = _aes_tables()
ISR = [((c - r) % 4) * 4 + r for c in range(4) for r in range(4)]


def aes128_ecb_decrypt(key, data):
    w = [list(key[i:i + 4]) for i in range(0, 16, 4)]
    rcon = 1
    for i in range(4, 44):
        t = w[i - 1]
        if i % 4 == 0:
            t = [SBOX[t[1]] ^ rcon, SBOX[t[2]], SBOX[t[3]], SBOX[t[0]]]
            rcon = ((rcon << 1) ^ (0x1B if rcon & 0x80 else 0)) & 0xFF
        w.append([a ^ b for a, b in zip(w[i - 4], t)])
    rk = [int.from_bytes(bytes(sum(w[r * 4:r * 4 + 4], [])), "big") for r in range(11)]
    out = bytearray()
    for off in range(0, len(data) - 15, 16):
        s = (int.from_bytes(data[off:off + 16], "big") ^ rk[10]).to_bytes(16, "big")
        for r in range(9, 0, -1):
            s = (int.from_bytes(bytes(INV[s[i]] for i in ISR), "big") ^ rk[r]).to_bytes(16, "big")
            o = bytearray(16)
            for c in (0, 4, 8, 12):
                a0, a1, a2, a3 = s[c], s[c + 1], s[c + 2], s[c + 3]
                o[c] = M14[a0] ^ M11[a1] ^ M13[a2] ^ M9[a3]
                o[c + 1] = M9[a0] ^ M14[a1] ^ M11[a2] ^ M13[a3]
                o[c + 2] = M13[a0] ^ M9[a1] ^ M14[a2] ^ M11[a3]
                o[c + 3] = M11[a0] ^ M13[a1] ^ M9[a2] ^ M14[a3]
            s = bytes(o)
        out += (int.from_bytes(bytes(INV[s[i]] for i in ISR), "big") ^ rk[0]).to_bytes(16, "big")
    return bytes(out)


def distdoc_decrypt(b):
    h, = struct.unpack_from("<I", b, 0)
    if h & 0x3FF != 28 or h >> 20 != 256:
        raise ValueError("distribution document without key record")
    data = bytearray(b[4:260])
    seed, = struct.unpack_from("<I", data, 0)
    state = seed
    n = 0
    key = 0
    # key record is XOR-masked with an MSVC rand() stream seeded by its first 4 bytes
    for i in range(256):
        if n == 0:
            state = (state * 214013 + 2531011) & 0xFFFFFFFF
            key = (state >> 16) & 0xFF
            state = (state * 214013 + 2531011) & 0xFFFFFFFF
            n = ((state >> 16) & 0xF) + 1
        if i >= 4:
            data[i] ^= key
        n -= 1
    off = 4 + (seed & 0xF)
    return aes128_ecb_decrypt(bytes(data[off:off + 16]), b[260:])


def records_text(b):
    out = []
    p = 0
    while p + 4 <= len(b):
        h, = struct.unpack_from("<I", b, p)
        p += 4
        size = h >> 20
        if size == 0xFFF:
            size, = struct.unpack_from("<I", b, p)
            p += 4
        if h & 0x3FF == 67:
            out.append(para_text(b[p:p + size]))
        p += size
    return out


def inflate(b, left):
    out = zlib.decompressobj(-15).decompress(b, left + 1)
    if len(out) > left:
        raise ValueError("decompressed text exceeds the %d MiB limit" % (MAX_TEXT_BYTES >> 20))
    return out


def hwp5_text(d, path):
    f = read_cfb(d)
    if "FileHeader" not in f:
        raise ValueError("not an HWP 5.x document")
    flags, = struct.unpack_from("<I", f["FileHeader"], 36)
    if flags & 2:
        raise ValueError("password-protected document")
    folder = "ViewText/Section" if flags & 4 else "BodyText/Section"
    names = sorted((k for k in f if k.startswith(folder)), key=lambda k: int(k[len(folder):]))
    if not names:
        raise ValueError("no body sections")
    out = []
    left = MAX_TEXT_BYTES
    for k in names:
        b = distdoc_decrypt(f[k]) if flags & 4 else f[k]
        if flags & 1:
            b = inflate(b, left)
        left -= len(b)
        out += records_text(b)
    return "\n".join(x.rstrip() for x in out if x.strip())


def local(e):
    return e.tag.rsplit("}", 1)[-1]


def refuse_dtd(x):
    def deny(*_):
        raise ValueError("XML with a DTD is refused")

    p = expat.ParserCreate()
    p.StartDoctypeDeclHandler = deny
    p.Parse(x, True)


def hwpx_text(path):
    z = zipfile.ZipFile(path)
    names = sorted(set(n for n in z.namelist() if re.fullmatch(r"Contents/section\d+\.xml", n)),
                   key=lambda n: int(re.findall(r"\d+", n)[0]))
    if not names:
        raise ValueError("no body sections (not an hwpx document)")
    out = []
    left = MAX_TEXT_BYTES
    too_big = "decompressed text exceeds the %d MiB limit" % (MAX_TEXT_BYTES >> 20)
    for n in names:
        if z.getinfo(n).file_size > left:
            raise ValueError(too_big)
        # the size in the zip header can lie, so the read itself is capped
        with z.open(n) as fh:
            x = fh.read(left + 1)
        if len(x) > left:
            raise ValueError(too_big)
        left -= len(x)
        # stdlib parser is used without defusedxml, so refuse any DTD (entity expansion / XXE) in any encoding
        refuse_dtd(x)
        for p in ET.fromstring(x).iter():
            if local(p) != "p":
                continue
            s = []
            for run in p:
                if local(run) != "run":
                    continue
                for t in run:
                    if local(t) != "t":
                        continue
                    s.append(t.text or "")
                    for c in t:
                        s.append({"tab": "\t", "lineBreak": "\n"}.get(local(c), ""))
                        s.append(c.tail or "")
            line = "".join(s)
            if line.strip():
                out.append(line.rstrip())
    return "\n".join(out)


def extract(path):
    with open(path, "rb") as fh:
        d = fh.read()
    if d[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        try:
            return hwp5_text(d, path)
        except (struct.error, IndexError):
            raise ValueError("corrupt or truncated hwp file")
    if d[:2] == b"PK":
        try:
            return hwpx_text(path)
        except (zipfile.BadZipFile, ET.ParseError) as e:
            raise ValueError("corrupt hwpx file: %s" % e)
    if d[:17] == b"HWP Document File":
        raise ValueError("HWP 3.x format is not supported")
    raise ValueError("not an hwp/hwpx file")


def main(argv):
    sys.stderr.reconfigure(encoding="utf-8")
    out_path = None
    paths = []
    it = iter(argv)
    for a in it:
        if a == "-o":
            out_path = next(it, None)
            if out_path is None:
                sys.stderr.write("-o needs a file name\n")
                return 2
        else:
            paths.append(a)
    if not paths:
        sys.stderr.write("usage: hwptxt.py <file.hwp|file.hwpx>... [-o out.txt]\n")
        return 2
    chunks = []
    rc = 0
    for p in paths:
        try:
            text = extract(p)
        except Exception as e:
            sys.stderr.write("%s: %s\n" % (p, e))
            rc = 1
            continue
        chunks.append(("===== %s\n" % p if len(paths) > 1 else "") + text + "\n")
    data = "\n".join(chunks).encode("utf-8")
    if out_path:
        try:
            with open(out_path, "wb") as fh:
                fh.write(data)
        except OSError as e:
            sys.stderr.write("%s: %s\n" % (out_path, e))
            return 1
    else:
        sys.stdout.buffer.write(data)
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
