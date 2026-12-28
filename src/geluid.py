"""AAC-ELD of ALAC (44,1 kHz, stereo) van de Mac omzetten naar Opus (48 kHz, 10 ms).

AAC-ELD (480 samples) hoort bij beeld, ALAC (352 samples) komt als er alleen geluid is.

Decoderen en omrekenen doet AudioToolbox van macOS, coderen doet libopus. Beide via ctypes,
per pakket, zodat de tijd van elk pakket bekend blijft.
"""
import ctypes as C
import ctypes.util
import os
import struct
from array import array

RATE, CHANNELS, FRAME = 48000, 2, 480   # uitvoer: 10 ms per Opus-frame, zoals Chrome
IN_RATE, IN_FRAME = 44100, 480
BITRATE = 128000
NS = 10 ** 9
JUMP_NS = 40_000_000                    # grotere sprong in de tijd: opnieuw ijken

at = C.CDLL("/System/Library/Frameworks/AudioToolbox.framework/AudioToolbox")
U32, P = C.c_uint32, C.POINTER


def four(s):
    return int.from_bytes(s.encode(), "big")


class ASBD(C.Structure):
    _fields_ = [("rate", C.c_double)] + [(n, U32) for n in (
        "format", "flags", "bytes_packet", "frames_packet", "bytes_frame", "channels", "bits", "reserved")]


class Buffer(C.Structure):
    _fields_ = [("channels", U32), ("size", U32), ("data", C.c_void_p)]


class BufferList(C.Structure):
    _fields_ = [("count", U32), ("buffer", Buffer)]


class PacketDesc(C.Structure):
    _fields_ = [("start", C.c_int64), ("variable_frames", U32), ("size", U32)]


InputProc = C.CFUNCTYPE(C.c_int32, C.c_void_p, P(U32), P(BufferList), P(P(PacketDesc)), C.c_void_p)
at.AudioConverterNew.argtypes = [P(ASBD), P(ASBD), P(C.c_void_p)]
at.AudioConverterFillComplexBuffer.argtypes = [C.c_void_p, InputProc, C.c_void_p, P(U32), P(BufferList), P(PacketDesc)]
at.AudioConverterSetProperty.argtypes = [C.c_void_p, U32, U32, C.c_char_p]
at.AudioConverterDispose.argtypes = [C.c_void_p]
at.AudioConverterReset.argtypes = [C.c_void_p]
NO_MORE = 0x6e6f6e65  # eigen code: dit pakket is op, ga niet verder


def pcm(rate):
    return ASBD(rate, four("lpcm"), 1 | 8, 4 * CHANNELS, 1, 4 * CHANNELS, CHANNELS, 32, 0)  # float, stereo


class Decoder:
    """Een pakket erin, 48 kHz float eruit."""
    name, format, flags, frame, cookie = "AAC-ELD", "aace", 0, IN_FRAME, None

    def __init__(self):
        src = ASBD(IN_RATE, four(self.format), self.flags, 0, self.frame, 0, CHANNELS, 0, 0)
        self.ref = C.c_void_p()
        err = at.AudioConverterNew(C.byref(src), C.byref(pcm(RATE)), C.byref(self.ref))
        if err:
            raise RuntimeError("%s-decoder start niet: %d" % (self.name, err))
        if self.cookie:
            err = at.AudioConverterSetProperty(self.ref, four("dmgc"), len(self.cookie), self.cookie)
            if err:
                raise RuntimeError("%s-instellingen geweigerd: %d" % (self.name, err))
        self.packet = None
        self.proc = InputProc(self._feed)
        self.out = (C.c_float * (4096 * CHANNELS))()

    def _feed(self, _conv, count, buffers, desc, _user):
        if self.packet is None:
            count[0] = 0
            return NO_MORE
        self.keep = C.create_string_buffer(self.packet, len(self.packet))  # moet blijven bestaan na de aanroep
        self.desc = PacketDesc(0, 0, len(self.packet))
        buffers[0].buffer.data = C.cast(self.keep, C.c_void_p)
        buffers[0].buffer.size = len(self.packet)
        buffers[0].buffer.channels = CHANNELS
        if desc:
            desc[0] = C.pointer(self.desc)
        count[0] = 1
        self.packet = None
        return 0

    def decode(self, packet):
        """Geeft 48 kHz float-samples (stereo, om en om)."""
        self.packet = packet
        n = U32(4096)
        bufs = BufferList(1, Buffer(CHANNELS, C.sizeof(self.out), C.cast(self.out, C.c_void_p)))
        err = at.AudioConverterFillComplexBuffer(self.ref, self.proc, None, C.byref(n), C.byref(bufs), None)
        if err not in (0, NO_MORE):
            at.AudioConverterReset(self.ref)
            raise ValueError("%s-fout %d" % (self.name, err))
        return array("f", C.string_at(self.out, n.value * 4 * CHANNELS))


class EldDecoder(Decoder):
    pass


class AlacDecoder(Decoder):
    name, format, flags, frame = "ALAC", "alac", 1, 352  # 1: 16 bits
    # ALACSpecificConfig; vaste waarden van AirPlay (352 16 40 10 14 2 255 0 0 44100)
    cookie = struct.pack(">IBBBBBBHIII", 352, 0, 16, 40, 10, 14, 2, 255, 0, 0, IN_RATE)


def _libopus():
    own = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib", "libopus.0.dylib")  # in de app
    for name in (own, "/opt/homebrew/lib/libopus.dylib", "/usr/local/lib/libopus.dylib", ctypes.util.find_library("opus")):
        try:
            if name:
                return C.CDLL(name)
        except OSError:
            pass
    raise RuntimeError("libopus ontbreekt (brew install opus)")


class OpusEncoder:
    def __init__(self, bitrate=BITRATE):
        self.lib = _libopus()
        self.lib.opus_encoder_create.restype = C.c_void_p
        self.lib.opus_encode_float.argtypes = [C.c_void_p, C.c_void_p, C.c_int, C.c_char_p, C.c_int32]
        err = C.c_int()
        self.enc = C.c_void_p(self.lib.opus_encoder_create(RATE, CHANNELS, 2051, C.byref(err)))  # 2051: lage vertraging
        if err.value:
            raise RuntimeError("Opus start niet: %d" % err.value)
        # Variadisch: met argtypes voor de vaste argumenten regelt ctypes de rest goed.
        ctl = self.lib.opus_encoder_ctl
        ctl.argtypes = [C.c_void_p, C.c_int]
        ctl(self.enc, 4002, C.c_int32(bitrate))
        got = C.c_int32()
        ctl(self.enc, 4003, C.byref(got))
        self.bitrate = got.value
        self.buf = C.create_string_buffer(1500)

    def encode(self, samples):
        raw = samples.tobytes()
        n = self.lib.opus_encode_float(self.enc, raw, FRAME, self.buf, 1500)
        if n < 0:
            raise ValueError("Opus-fout %d" % n)
        return self.buf.raw[:n]


class Transcoder:
    """feed() krijgt een AAC-ELD-pakket met zijn tijd en geeft [(opus, tijd)] terug.

    De uitvoer telt samples door, zodat Opus-frames exact 10 ms na elkaar komen. Gaten (niets te
    horen op de Mac, verloren pakketten) worden met stilte gevuld, zoals Chrome ook doet."""

    def __init__(self):
        self.decoders, self.enc = {}, OpusEncoder()
        self.rest = array("f")
        self.anchor, self.count = None, 0
        self.jumps = self.errors = self.filled = 0
        self.gain = 1.0

    def set_volume(self, db):
        self.gain = 0.0 if db <= -100 else min(1.0, 10 ** (db / 20))

    def feed(self, packet, when, kind="A"):
        if kind not in self.decoders:
            self.decoders[kind] = AlacDecoder() if kind == "L" else EldDecoder()
        try:
            pcm48 = self.decoders[kind].decode(packet)
        except ValueError:
            self.errors += 1
            return []
        out = []
        if self.anchor is None:
            self.anchor = when
        ahead = when - self.expected()
        if abs(ahead) > JUMP_NS:
            self.jumps += 1
            if ahead < 0:
                return []  # deze tijd is al met stilte gevuld: overslaan tot het weer klopt
            out = self.silence(when)
        if self.gain != 1.0:
            g = self.gain
            pcm48 = array("f", [x * g for x in pcm48])
        self.rest.extend(pcm48)
        return out + self._frames()

    def expected(self):
        return self.anchor + (self.count + len(self.rest) // CHANNELS) * NS // RATE

    def silence(self, until):
        """Vult de stroom met stilte tot een tijdstip, zodat de tv nooit een gat in het geluid ziet."""
        if self.anchor is None:
            self.anchor = until
        n = max(0, (until - self.expected()) * RATE // NS)
        if n > RATE:  # meer dan een seconde achter (Mac sliep?): opnieuw ijken
            self.anchor, self.count, self.rest, n = until, 0, array("f"), 0
        self.rest.extend(array("f", bytes(4 * CHANNELS * n)))
        self.filled += n
        return self._frames()

    def _frames(self):
        out, size = [], FRAME * CHANNELS
        while len(self.rest) >= size:
            out.append((self.enc.encode(self.rest[:size]), self.anchor + self.count * NS // RATE))
            self.rest = self.rest[size:]
            self.count += FRAME
        return out
