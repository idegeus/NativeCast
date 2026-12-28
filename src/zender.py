#!/usr/bin/env python3
"""Test 3: stuurt een gemaakte H.264-testvideo naar een Chromecast. ONDERBREEKT de tv.

    python3 src/zender.py 192.168.1.50 [seconden]

Cast Streaming: elk frame wordt versleuteld, in RTP-pakketten verstuurd en bewaard tot de
tv het heeft. De tv meldt via RTCP wat ontbreekt; die pakketten gaan opnieuw. De aanpak
volgt MirrorBridge (MIT), zie vendor/mirrorbridge. Er gaat geen schermbeeld naar de tv.
"""
import os
import random
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
from collections import OrderedDict

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "vendor", "mirrorbridge"))
import rtp  # noqa: E402
import test2 as cast  # noqa: E402
from mp4 import split_nals  # noqa: E402

FPS, KBPS = 30, 6000
DELAY_MS = int(os.environ.get("BUFFER_MS", 800))  # 400 gaf gestotter op 2,4 GHz-wifi (tot 730 ms achterstand)
NS = 10 ** 9
NTP_EPOCH = 2208988800
NUDGE_NS = 150_000_000    # zo lang niets nieuws verstuurd terwijl er nog iets niet bevestigd is: de tv aansporen
RESEND_GAP_NS = 20_000_000
MAX_IN_FLIGHT = 100       # onder 128: frame-nummers zijn op de lijn maar 8 bits
BURST = 20                # pakketten achter elkaar, daarna even wachten (spaart de wifi)


class Stream:
    """Een stroom (beeld of geluid). Frames blijven bewaard tot de tv ze heeft."""

    def __init__(self, link, ssrc, receiver_ssrc, payload_type, rate, key, iv_mask, burst=BURST):
        self.link, self.ssrc, self.receiver_ssrc, self.rate, self.burst = link, ssrc, receiver_ssrc, rate, burst
        self.cipher = rtp.FrameCipher(key, iv_mask)
        self.pack = rtp.Packetizer(ssrc, payload_type)
        self.t0 = link.t0
        self.lock = threading.Lock()
        self.frames = OrderedDict()  # nummer -> (pakketten, tijd, {pakket: laatst opnieuw})
        self.next_id, self.acked = 0, -1
        self.skipping = False
        self.n = dict.fromkeys(("frames", "keyframes", "bytes", "opnieuw", "pli", "feedback",
                                "gedecodeerd", "getoond", "te_laat", "overgeslagen", "aangespoord"), 0)
        self.last_out = self.last_nudge = 0
        self.want_key = False  # de tv (of een achterstand) heeft een keyframe nodig
        self.last_feedback = time.monotonic()
        self.tv_delay = 0      # targetDelay volgens de tv
        self.slowest = 0       # traagste bevestiging sinds de laatste meting, ms
        self.kinds = {}        # soorten RTCP die de tv stuurt
        link.streams.append(self)

    def rtp_time(self, ns):
        return (ns - self.t0) * self.rate // NS

    def in_flight(self):
        return self.next_id - 1 - self.acked

    def send(self, data, key, taken_ns, rtp_time=None):
        """Verstuurt een frame. Loopt de tv te ver achter, dan pas weer vanaf een keyframe."""
        with self.lock:
            if self.in_flight() >= MAX_IN_FLIGHT and not self.skipping:
                self.skipping = self.want_key = True
            if self.skipping and not (key and self.in_flight() < 120):
                self.n["overgeslagen"] += 1
                return
            self.skipping = False
            fid = self.next_id
            packets = self.pack.packets(fid, self.rtp_time(taken_ns) if rtp_time is None else rtp_time,
                                        self.cipher.apply(fid, data), key)
            self.frames[fid] = (packets, taken_ns, {})
            self.next_id += 1
            while self.frames:
                first = next(iter(self.frames))
                if first > self.acked:  # nooit eerder weggooien: zonder dit frame komt de tv niet verder
                    break
                del self.frames[first]
            self.n["frames"] += 1
            self.n["keyframes"] += key
            self.n["bytes"] += len(data)
            if key:
                self.want_key = False
        for i, packet in enumerate(packets):
            if i and i % self.burst == 0:
                time.sleep(0.001)
            self.link.out(packet)
        self.last_out = time.monotonic_ns()

    def nudge(self, now):
        """Ging het laatste pakket voor een stilte verloren, dan weet de tv niet dat hij iets mist.
        Het slotpakket nog eens sturen laat hem de rest opvragen (zoals Openscreen doet)."""
        with self.lock:
            if self.in_flight() <= 0 or now - max(self.last_out, self.last_nudge) < NUDGE_NS:
                return
            self.last_nudge = now
            again = [self.frames[f][0][-1] for f in sorted({self.acked + 1, self.next_id - 1}) if f in self.frames]
            self.n["aangespoord"] += 1
        for packet in again:
            self.link.out(packet)

    def report(self, now, ntp):
        self.link.out(rtp.sender_report(self.ssrc, ntp, self.rtp_time(now),
                                        self.pack.packets_sent, self.pack.octets_sent))

    def on_rtcp(self, r):
        again = []
        with self.lock:
            if r.pli:
                self.n["pli"] += 1
                self.want_key = True
            self.n["gedecodeerd"] += r.decoded
            self.n["getoond"] += len(r.played)
            self.n["te_laat"] += sum(ms < 0 for ms in r.played)
            for k in r.kinds:
                self.kinds[k] = self.kinds.get(k, 0) + 1
            fb = r.feedback
            if fb:
                self.n["feedback"] += 1
                self.last_feedback = time.monotonic()
                latest = self.next_id - 1
                ack = rtp.expand(fb.ack, latest)
                if ack > latest:
                    ack -= 256
                now = time.monotonic_ns()
                if ack > self.acked:
                    oldest = self.frames.get(self.acked + 1)
                    if oldest:
                        self.slowest = max(self.slowest, (now - oldest[1]) // 1_000_000)
                    self.acked = ack
                self.tv_delay = fb.target_delay_ms
                later = {rtp.expand(f, ack) for f in fb.received_later}
                for short, pid in fb.losses:
                    fid = rtp.expand(short, ack)
                    if fid not in self.frames or fid in later:
                        continue
                    packets, _, sent = self.frames[fid]
                    if pid == rtp.ALL_PACKETS:
                        wanted = range(len(packets))
                    elif pid == rtp.LAST_PACKET:
                        wanted = [len(packets) - 1]
                    else:
                        wanted = [pid] if pid < len(packets) else []
                    for i in wanted:
                        if now - sent.get(i, 0) >= RESEND_GAP_NS:
                            sent[i] = now
                            again.append(packets[i])
                self.n["opnieuw"] += len(again)
        for packet in again:
            self.link.out(packet)


class Link:
    """De ene UDP-verbinding met de tv: alle stromen eruit, RTCP terug naar de juiste stroom."""

    def __init__(self, host, port):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1 << 20)
        self.sock.connect((host, port))
        self.sock.settimeout(0.1)
        self.t0, self.wall0 = time.monotonic_ns(), time.time_ns()  # gedeelde klok: beeld en geluid gelijk
        self.streams = []
        self.error = None
        self.running = True
        self.report_every = rtp.RTCP_SECONDS  # tijdmelding (RTCP SR), waar de tv zijn klok op zet
        self.reports = 0
        self.thread = threading.Thread(target=self._loop, daemon=True)

    def out(self, packet):
        try:
            self.sock.send(packet)
        except OSError as e:  # volle buffer of tv even weg; de tv vraagt het pakket opnieuw
            self.error = e

    def _loop(self):
        nxt = 0
        while self.running:
            if time.monotonic() >= nxt:
                now = time.monotonic_ns()
                sec, rest = divmod(self.wall0 + now - self.t0, NS)
                ntp = ((sec + NTP_EPOCH) & 0xFFFFFFFF) << 32 | (rest << 32) // NS
                for s in self.streams:
                    s.report(now, ntp)
                self.reports += 1
                nxt = time.monotonic() + self.report_every
            for s in self.streams:
                s.nudge(time.monotonic_ns())
            try:
                data = self.sock.recv(4096)
            except socket.timeout:
                continue
            except OSError as e:
                self.error = e
                time.sleep(0.05)
                continue
            if rtp.is_rtcp(data):
                r = rtp.parse_rtcp(data)
                for s in self.streams:
                    if len(self.streams) == 1 or (r.media_ssrc == s.ssrc if r.media_ssrc is not None
                                                  else r.ssrc == s.receiver_ssrc):
                        s.on_rtcp(r)
                        break

    def close(self):
        self.running = False
        if self.thread.is_alive():
            self.thread.join(1)
        self.sock.close()


class Session:
    """Start de spiegel-app en spreekt H.264 en/of Opus af; houdt het kanaal daarna open."""

    def __init__(self, host, port=8009, audio=False, fps=FPS, video=True, speaker=False):
        self.c = cast.Cast(host, port)
        self.app = self.link = self.stream = self.audio = self.thread = None
        self.ended = None
        self.running = True
        self.res = {"pogingen": []}
        try:
            self.c.send("receiver-0", cast.CONN, cast.FULL_CONNECT)
            self.app = cast.launch(self.c, self.res, cast.AUDIO_APP if speaker else cast.MIRROR_APP)
            if not self.app:
                raise RuntimeError("spiegel-app startte niet: " + "; ".join(self.res["pogingen"]))
            dst = self.app["transportId"]
            self.c.send(dst, cast.CONN, {"type": "CONNECT"})
            key, iv, ssrc = secrets.token_bytes(16), secrets.token_bytes(16), random.randrange(500001, 1000001)
            msg = cast.offer("h264", 1)
            msg["offer"]["receiverGetStatus"] = True
            msg["offer"]["supportedStreams"][0].update(
                ssrc=ssrc, aesKey=key.hex(), aesIvMask=iv.hex(), targetDelay=DELAY_MS,
                maxFrameRate="%d/1000" % (fps * 1000), receiverRtcpEventLog=True, renderMode="video")
            sound = 1 if video else 0  # nummer van de geluidsstroom
            if not video:
                msg["offer"]["supportedStreams"].clear()
            if audio:
                audio_ssrc = random.randrange(1, 500001)
                msg["offer"]["supportedStreams"].append({
                    "index": sound, "type": "audio_source", "codecName": "opus", "rtpProfile": "cast",
                    "rtpPayloadType": 127, "ssrc": audio_ssrc, "targetDelay": DELAY_MS, "aesKey": key.hex(),
                    "aesIvMask": iv.hex(), "timeBase": "1/48000", "receiverRtcpEventLog": True,
                    "bitRate": 128000, "sampleRate": 48000, "channels": 2})
            self.c.send(dst, cast.RTC, msg)
            m = self.c.wait(lambda m: m.get("type") == "ANSWER", 10)
            answer = (m or {}).get("answer") or {}
            if not m or m.get("result") != "ok" or 0 not in (answer.get("sendIndexes") or []):
                raise RuntimeError("aanbod (%s) niet aangenomen: %s" % ("H.264" if video else "Opus", m and (m.get("error") or m.get("result"))))
            self.answer = answer
            ssrcs = dict(zip(answer["sendIndexes"], answer.get("ssrcs") or []))
            self.link = Link(host, int(answer["udpPort"]))
            if video:
                self.stream = Stream(self.link, ssrc, ssrcs.get(0), 96, rtp.VIDEO_CLOCK, key, iv)
            if audio and sound in ssrcs:  # anders wil de tv geen geluid; dan alleen beeld
                self.audio = Stream(self.link, audio_ssrc, ssrcs[sound], 127, 48000, key, iv)
            self.link.thread.start()
            self.thread = threading.Thread(target=self._keepalive, daemon=True)
            self.thread.start()
        except BaseException:
            self.close()
            raise

    def _keepalive(self):
        nxt = 0
        try:
            while self.running:
                if time.time() >= nxt:
                    self.c.send("receiver-0", cast.BEAT, {"type": "PING"})
                    nxt = time.time() + 5
                m = self.c.recv(time.time() + 0.5)
                if m and m.get("type") == "RECEIVER_STATUS" and isinstance(m.get("status"), dict) \
                        and not cast.app_of(m):
                    self.ended = "de tv heeft de spiegel-app gesloten"
                    self.app = None
                    return
        except (OSError, ValueError) as e:
            self.ended = "verbinding verbroken: %s" % e

    def close(self):
        self.running = False
        if self.thread:
            self.thread.join(2)
        if self.link:
            self.link.close()
        try:
            if self.app:
                self.c.request("receiver-0", cast.RECV, {"type": "STOP", "sessionId": self.app["sessionId"]})
                self.c.wait(lambda m: m.get("type") == "RECEIVER_STATUS" and not cast.app_of(m), 4)
        except (OSError, ValueError):
            pass
        self.c.s.close()


def access_units(pipe):
    """Splitst H.264 Annex B van ffmpeg in frames; elk frame begint met een AUD."""
    aud, buf = b"\0\0\0\1\x09", b""
    while True:
        part = pipe.read1(1 << 18)
        buf += part
        while True:
            i = buf.find(aud, 5)
            if i < 0:
                break
            yield buf[:i]
            buf = buf[i:]
        if not part:
            if buf:
                yield buf
            return


def test_video(seconds):
    """Bewegend testbeeld met teller, zelfde soort H.264 als macOS stuurt (High, 1080p, geen B-frames)."""
    return subprocess.Popen(
        ["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=%d" % FPS,
         "-t", str(seconds), "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "veryfast", "-profile:v", "high",
         "-level", "4.2", "-bf", "0", "-refs", "1", "-g", str(FPS * 2), "-b:v", "%dk" % (KBPS * 2 // 3),
         "-maxrate", "%dk" % KBPS, "-bufsize", "%dk" % (KBPS // 2),
         "-x264-params", "aud=1:sliced-threads=0:scenecut=0:rc-lookahead=0:sync-lookahead=0", "-f", "h264", "-"],
        stdout=subprocess.PIPE)


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    host, _, port = sys.argv[1].partition(":")
    seconds = int(sys.argv[2]) if len(sys.argv) > 2 else 75
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    video = session = None
    note = "volledig verstuurd"
    longest = 0
    try:
        video = test_video(seconds)
        units = access_units(video.stdout)
        first = next(units)  # ffmpeg moet werken voordat we de tv onderbreken
        session = Session(host, int(port or 8009))
        print("  Starten: %s\n  Antwoord van de tv: %s" % (
            "; ".join(session.res["pogingen"]), {k: v for k, v in session.answer.items() if k != "ssrcs"}), flush=True)
        s, start, shown = session.stream, time.monotonic_ns(), 0
        i, unit = 0, first
        while unit is not None:
            due = start + i * NS // FPS
            wait = (due - time.monotonic_ns()) / 1e9
            if wait > 0:
                time.sleep(wait)
            if session.ended:
                note = session.ended
                break
            s.send(unit, any(n[0] & 31 == 5 for n in split_nals(unit)), due)
            longest = max(longest, s.in_flight())
            i += 1
            if i % (FPS * 5) == 0:
                print("  %3d s | niet bevestigd: %d | %s" % (
                    i // FPS, s.in_flight(), " ".join("%s=%d" % x for x in s.n.items() if x[0] != "bytes")), flush=True)
            unit = next(units, None)
        time.sleep(DELAY_MS / 1000 + 0.5)
    except KeyboardInterrupt:
        note = "gestopt"
    except (OSError, RuntimeError, ValueError, StopIteration) as e:
        note = "fout: %r" % e
    finally:
        if video:
            video.kill()
            video.wait()
        if session:
            session.close()
    lines = ["TEST 3 - testvideo naar %s" % host, "Afloop: " + note]
    if session:
        s = session.stream
        lines += ["%s: %d" % x for x in s.n.items()]
        lines += ["laatste frame bevestigd: %d van %d" % (s.acked + 1, s.next_id),
                  "meeste onbevestigde frames: %d" % longest]
        if session.link.error:
            lines.append("laatste netwerkfout: %s" % session.link.error)
        lines.append("Dit zegt niet of er beeld stond. Dat moet iemand op de tv zien.")
    os.makedirs(os.path.join(HERE, "resultaat"), exist_ok=True)
    with open(os.path.join(HERE, "resultaat", "test3.txt"), "w") as f:
        f.write("\n".join(lines) + "\n")
    print("\n" + "\n".join("  " + x for x in lines))
    return 0 if note == "volledig verstuurd" else 1


if __name__ == "__main__":
    sys.exit(main())
