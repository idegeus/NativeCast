"""Minimale MP4-schrijver voor H.264 en AAC-ELD (alleen standaardbibliotheek)."""
import struct


def split_nals(data):
    """Splits Annex B (00 00 01 / 00 00 00 01) in losse NAL-units."""
    out, i = [], data.find(b"\0\0\1")
    while i >= 0:
        start = i + 3
        i = data.find(b"\0\0\1", start)
        nal = data[start:] if i < 0 else data[start:i]
        nal = nal.rstrip(b"\0")
        if nal:
            out.append(nal)
    return out


class _Bits:
    def __init__(self, nal):
        raw = nal[1:].replace(b"\0\0\3", b"\0\0")
        self.v, self.n, self.p = int.from_bytes(raw, "big"), len(raw) * 8, 0

    def u(self, k):
        self.p += k
        return (self.v >> (self.n - self.p)) & ((1 << k) - 1)

    def ue(self):
        z = 0
        while not self.u(1):
            z += 1
            if z > 32:
                raise ValueError("ongeldige SPS")
        return (1 << z) - 1 + (self.u(z) if z else 0)

    def se(self):
        k = self.ue()
        return (k + 1) // 2 if k & 1 else -(k // 2)


def sps_info(sps):
    """Geeft (breedte, hoogte, profiel, level) uit een SPS."""
    b = _Bits(sps)
    profile, _, level = b.u(8), b.u(8), b.u(8)
    b.ue()
    chroma = 1
    if profile in (100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134):
        chroma = b.ue()
        if chroma == 3:
            b.u(1)
        b.ue(); b.ue(); b.u(1)
        if b.u(1):
            for i in range(8 if chroma != 3 else 12):
                if b.u(1):
                    last = nxt = 8
                    for _ in range(16 if i < 6 else 64):
                        if nxt:
                            nxt = (last + b.se()) % 256
                        last = nxt or last
    b.ue()
    poc = b.ue()
    if poc == 0:
        b.ue()
    elif poc == 1:
        b.u(1); b.se(); b.se()
        for _ in range(b.ue()):
            b.se()
    b.ue(); b.u(1)
    w = (b.ue() + 1) * 16
    h = (b.ue() + 1) * 16
    frame_only = b.u(1)
    h *= 2 - frame_only
    if not frame_only:
        b.u(1)
    b.u(1)
    if b.u(1):
        l, r, t, d = b.ue(), b.ue(), b.ue(), b.ue()
        cx = 1 if chroma in (0, 3) else 2
        cy = (2 if chroma == 1 else 1) * (2 - frame_only)
        w -= (l + r) * cx
        h -= (t + d) * cy
    return w, h, profile, level


def _box(kind, *parts):
    body = b"".join(parts)
    return struct.pack(">I4s", len(body) + 8, kind) + body


def _full(kind, flags, *parts):
    return _box(kind, struct.pack(">I", flags), *parts)


class _Track:
    def __init__(self, scale):
        self.scale, self.sizes, self.times, self.offsets, self.keys = scale, [], [], [], []

    def add(self, t, size, offset, key=False):
        if self.times and t <= self.times[-1]:
            t = self.times[-1] + 1
        self.times.append(t)
        self.sizes.append(size)
        self.offsets.append(offset)
        if key:
            self.keys.append(len(self.sizes))


class Mp4Writer:
    """Schrijft pakketten direct naar schijf en zet de index er bij close() achter."""
    MS = 1000
    ASC = bytes.fromhex("f8e85000")  # AAC-ELD, 44,1 kHz, stereo, 480 samples per pakket

    def __init__(self, path):
        self.f = open(path, "wb")
        self.f.write(_box(b"ftyp", b"isom\0\0\2\0isomavc1mp41"))
        self.mdat = self.f.tell()
        self.f.write(struct.pack(">I4sQ", 1, b"mdat", 0))
        self.video, self.audio = _Track(90000), _Track(44100)
        self.sps = self.pps = None

    def add(self, nals, ns, key):
        body = b"".join(struct.pack(">I", len(n)) + n for n in nals)
        self.video.add(ns * 90000 // 10 ** 9, len(body), self.f.tell(), key)
        self.f.write(body)

    def add_audio(self, data, ns):
        """Pakketten sluiten op elkaar aan; bij een gat van meer dan 0,2 s schuift de tijd mee."""
        t = ns * 44100 // 10 ** 9
        if self.audio.times:
            expected = self.audio.times[-1] + 480
            if t - expected < 8820:
                t = expected
        self.audio.add(t, len(data), self.f.tell())
        self.f.write(data)

    def close(self):
        end = self.f.tell()
        self.f.seek(self.mdat + 8)
        self.f.write(struct.pack(">Q", end - self.mdat))
        self.f.seek(end)
        if self.video.sizes:
            self.f.write(self._moov())
        self.f.close()

    MATRIX = struct.pack(">9i", 65536, 0, 0, 0, 65536, 0, 0, 0, 1 << 30)

    def _trak(self, number, t, entry, handler, header, w=0, h=0):
        d = [b - a for a, b in zip(t.times, t.times[1:])]
        d.append(480 if t is self.audio else (d[-1] if d else 3000))
        dur, n = sum(d), len(t.sizes)
        runs = []
        for x in d:
            if runs and runs[-1][1] == x:
                runs[-1][0] += 1
            else:
                runs.append([1, x])
        parts = [_full(b"stsd", 0, struct.pack(">I", 1), entry),
                 _full(b"stts", 0, struct.pack(">I", len(runs)), *[struct.pack(">II", *r) for r in runs])]
        if t.keys:
            parts.append(_full(b"stss", 0, struct.pack(">I", len(t.keys)), *[struct.pack(">I", k) for k in t.keys]))
        parts += [_full(b"stsc", 0, struct.pack(">IIII", 1, 1, 1, 1)),
                  _full(b"stsz", 0, struct.pack(">II", 0, n), *[struct.pack(">I", s) for s in t.sizes]),
                  _full(b"co64", 0, struct.pack(">I", n), *[struct.pack(">Q", o) for o in t.offsets])]
        minf = _box(b"minf", header, _box(b"dinf", _full(b"dref", 0, struct.pack(">I", 1), _full(b"url ", 1))),
                    _box(b"stbl", *parts))
        mdia = _box(b"mdia", _full(b"mdhd", 0, struct.pack(">IIIIHH", 0, 0, t.scale, dur, 0x55C4, 0)),
                    _full(b"hdlr", 0, b"\0" * 4, handler, b"\0" * 12, b"track\0"), minf)
        delay, length = t.times[0] * self.MS // t.scale, dur * self.MS // t.scale
        edits = ([struct.pack(">IiI", delay, -1, 65536)] if delay else []) + [struct.pack(">IiI", length, 0, 65536)]
        elst = _box(b"edts", _full(b"elst", 0, struct.pack(">I", len(edits)), *edits))
        tkhd = _full(b"tkhd", 3, struct.pack(">IIIII", 0, 0, number, 0, delay + length), b"\0" * 12,
                     struct.pack(">HH", 256 if t is self.audio else 0, 0), self.MATRIX,
                     struct.pack(">II", w << 16, h << 16))
        return delay + length, _box(b"trak", tkhd, elst, mdia)

    def _moov(self):
        w, h, _, _ = sps_info(self.sps)
        avcc = _box(b"avcC", bytes([1]), self.sps[1:4], b"\xff\xe1",
                    struct.pack(">H", len(self.sps)), self.sps, b"\1",
                    struct.pack(">H", len(self.pps)), self.pps)
        avc1 = _box(b"avc1", b"\0" * 6, struct.pack(">H", 1), b"\0" * 16,
                    struct.pack(">HHIIIH", w, h, 0x480000, 0x480000, 0, 1),
                    b"\0" * 32, struct.pack(">Hh", 24, -1), avcc)
        traks = [self._trak(1, self.video, avc1, b"vide", _full(b"vmhd", 1, b"\0" * 8), w, h)]
        if self.audio.sizes:
            def desc(tag, body):
                return bytes([tag, len(body)]) + body
            dec = desc(4, b"\x40\x15" + b"\0" * 11 + desc(5, self.ASC))
            esds = _full(b"esds", 0, desc(3, b"\0\0\0" + dec + desc(6, b"\2")))
            mp4a = _box(b"mp4a", b"\0" * 6, struct.pack(">H", 1), b"\0" * 8,
                        struct.pack(">HHII", 2, 16, 0, 44100 << 16), esds)
            traks.append(self._trak(2, self.audio, mp4a, b"soun", _full(b"smhd", 0, b"\0" * 4)))
        mvhd = _full(b"mvhd", 0, struct.pack(">IIIIIH", 0, 0, self.MS, max(t[0] for t in traks), 65536, 256),
                     b"\0" * 10, self.MATRIX, b"\0" * 24, struct.pack(">I", 3))
        return _box(b"moov", mvhd, *[t[1] for t in traks])
