#!/usr/bin/env python3
"""Casts the Mac live to a Chromecast. Video is passed on unchanged, sound becomes Opus.

If the TV is only chosen as a sound output, only sound is sent (play_sound).

    python3 src/live.py 192.168.1.50

Puts "Cast-test" in Screen Mirroring. The TV only starts once it is chosen in that menu.
To stop: disconnect in the menu, or send this program TERM/Ctrl+C.
"""
import ctypes
import os
import re
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from collections import deque

from geluid import Transcoder
from mp4 import split_nals
from test1 import read_exact
from zender import DELAY_MS, HERE, Session

NAME = os.environ.get("TEST_NAAM", "Cast-test")
RESULTS = os.environ.get("RESULTAAT_MAP", os.path.join(HERE, "resultaat"))
MANAGED = "CAST_BEHEERD" in os.environ  # started by dienst.py: reports its state and stops when stdin closes
START = b"\0\0\0\1"
KEY_WAIT = 2.5        # how long to wait for a requested keyframe before catching up on the backlog
KEY_GAP = 1.0         # at most one request per second
FPS = int(os.environ.get("BEELDEN", 30))  # 60 works too; 30 looked calmer on a real TV
FROZEN = 10           # emergency stop: no picture for this long and the Mac's window system does not answer either (the Mac once froze this way)
MAX_LATE_NS = 150_000_000
KEY_EVERY = float(os.environ.get("KEYFRAME_ELKE", 5))  # fixed rhythm, so the TV always gets a fresh starting point soon
FILL_NS = 200_000_000  # how long to wait for sound from the Mac before sending silence
SILENT_TV = 15        # seconds without any message from the TV
SPEAKER = "CAST_SPEAKER" in os.environ  # a speaker or group: no video
DELAY_NS = DELAY_MS * 1_000_000
EARLY_NS = 100_000_000  # sound only: send at most this much earlier than needed
VIDEO_WAIT = 1.0      # when sound arrives without video, wait this long in case video still follows
SOUND_IDLE = 60       # no sound from the Mac for this long: release the TV or speaker; the output stays available
SILENT_MAC = 10       # seconds without video after the Mac closed the session


def event(state, detail=""):
    if MANAGED:
        print("@%s %s" % (state, detail), flush=True)


def follow_parent():
    while os.read(0, 1024):
        pass
    os.kill(os.getpid(), signal.SIGTERM)


def key_plist():
    """Binary plist {"type": "forceKeyFrame"}; plistlib does not work in every Homebrew Python."""
    body = b"bplist00" + b"\xd1\x01\x02" + b"\x54type" + b"\x5dforceKeyFrame"
    return body + bytes([8, 11, 16]) + struct.pack(">6xBBQQQ", 1, 1, 3, 0, len(body))


class MacEvents:
    """AirPlay event channel: the Mac connects to it and we can ask for a keyframe.

    Follows src/airplay-events.js from iphone-native-mirror (GPLv3).
    """

    def __init__(self):
        self.server = socket.create_server(("::", 0), family=socket.AF_INET6, dualstack_ipv6=True)
        self.port = self.server.getsockname()[1]
        self.conn, self.seq, self.asked, self.ok, self.bad = None, 0, 0, 0, 0
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, peer = self.server.accept()
            except OSError:
                return
            if peer[0].split("%")[0] != conn.getsockname()[0].split("%")[0]:
                conn.close()  # this Mac only
                continue
            self.conn = conn
            threading.Thread(target=self._read, args=(conn,), daemon=True).start()

    def _read(self, conn):
        try:
            while True:
                data = conn.recv(4096)
                if not data:
                    break
                self.ok += data.count(b"RTSP/1.0 200")
                self.bad += len(re.findall(rb"RTSP/1\.0 [345]\d\d", data))
        except OSError:
            pass
        if self.conn is conn:
            self.conn = None

    def request_key(self):
        conn = self.conn
        if conn is None:
            return False
        self.seq += 1
        body = key_plist()
        head = ("POST /command RTSP/1.0\r\nCSeq: %d\r\nContent-Type: application/x-apple-binary-plist\r\n"
                "Content-Length: %d\r\n\r\n" % (self.seq, len(body)))
        try:
            conn.sendall(head.encode() + body)
        except OSError:
            return False
        self.asked += 1
        return True


class MacVideo:
    """Reads the receiver. Until the TV has joined, keeps everything since the last keyframe."""

    def __init__(self, events):
        self.cond = threading.Condition()
        self.queue = deque()  # (data, keyframe, time)
        self.live = False     # True: stop discarding, the sender is reading along
        self.frames = self.keys = 0
        self.closed = False
        self.stopped_at = None
        self.last = time.monotonic()
        self.offset = None
        self.audio = deque(maxlen=400)  # (kind, packet, time to send); a little over 3 s
        self.sound_from = self.sound_last = None  # sound without video: start and latest packet
        self.hold = False     # the TV was taken over: only join again once the sound has stopped
        self.connections = 0
        self.audio_event = threading.Event()
        self.sounds, self.volume = 0, 0.0
        self.late = {"V": [], "A": []}  # arrival minus Mac time, in ns
        self.sound, self.size = {}, None
        self.times = []       # (Mac time, arrival, our time, bytes, keyframe) per picture; no content
        self.gap, self.sent_at = 0, None  # longest silence towards the TV, last frame
        os.makedirs(RESULTS, exist_ok=True)
        self.log = open(os.path.join(RESULTS, "live.log"), "w")
        env = dict(os.environ, MIRROR_HOST_LABEL=os.environ.get("MIRROR_HOST_LABEL", "cast-test-ontvanger"), MIRROR_EVENT_PORT=str(events.port), MIRROR_FPS=str(FPS),
                   MIRROR_LOCAL_ONLY="1")  # others on the network must not reach the TV through us
        self.child = subprocess.Popen(
            [os.environ.get("ONTVANGER", os.path.join(HERE, "build", "ontvanger")), NAME],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, start_new_session=True)
        threading.Thread(target=self._watch, daemon=True).start()
        threading.Thread(target=self._read, daemon=True).start()

    def _watch(self):
        for raw in self.child.stderr:
            line = raw.decode("utf-8", "replace").rstrip()
            self.log.write("%.3f %s\n" % (time.monotonic(), re.sub(r"[0-9a-fA-F]{32,}", "<verborgen>", line)))
            self.log.flush()
            if line.startswith("AIRPLAY-READY"):
                print('  "%s" staat klaar in Schermsynchronisatie.' % NAME, flush=True)
                event("klaar")
            elif line.startswith("AIRPLAY-SIZE"):  # repeated with every keyframe
                if line != self.size:
                    self.size = line
                    print("  Beeldformaat volgens macOS: " + line.split()[1], flush=True)
            elif line.startswith("AIRPLAY-FLUSH"):  # paused or moved to another position: drop what is queued
                self.audio.clear()
            elif line.startswith("AIRPLAY-CONN"):
                self.connections = int(line.split()[1])
            elif line.startswith("AIRPLAY-VOLUME"):
                self.volume = float(line.split()[1])
            elif line.startswith("AIRPLAY-SESSION"):
                print("  Mac-sessie: " + line.split()[1], flush=True)
                self.stopped_at = time.monotonic() if "stopped" in line else None

    def _time(self, media):
        """Time of the frame on our clock; Mac time gives a steadier rhythm than arrival time."""
        now = time.monotonic_ns()
        if not media:
            return now
        self.offset = now - media if self.offset is None else min(self.offset, now - media)
        return max(media + self.offset, now - MAX_LATE_NS)

    def _read(self):
        sps = pps = None
        while True:
            head = read_exact(self.child.stdout, 21)
            body = head and read_exact(self.child.stdout, struct.unpack(">I", head[1:5])[0])
            if not body:
                break
            media = struct.unpack(">Q", head[13:])[0]
            if head[:1] == b"L":
                now = time.monotonic()
                self.sounds += 1
                if media:
                    self.audio.append(("L", body, media - DELAY_NS))
                    self.audio_event.set()
                with self.cond:
                    if self.sound_last is None or now - self.sound_last > 3:
                        self.sound_from, self.hold = now, False
                    self.sound_last = now
                    self.cond.notify()
                continue
            if media:
                late = self.late[head[:1].decode()]
                if len(late) < 200000:
                    late.append(time.monotonic_ns() - media)
            if head[:1] == b"A":
                self.sounds += 1
                # Same conversion as the video, so both stay in sync on the TV.
                if self.live and media and self.offset is not None:
                    self.audio.append(("A", body, media + self.offset))
                    self.audio_event.set()
                continue
            when = self._time(media)
            nals = split_nals(body)
            for n in nals:
                if n[0] & 31 == 7:
                    sps = n
                elif n[0] & 31 == 8:
                    pps = n
            rest = [n for n in nals if n[0] & 31 in (1, 5, 6)]
            if not any(n[0] & 31 in (1, 5) for n in rest) or not sps or not pps:
                continue
            key = any(n[0] & 31 == 5 for n in rest)
            if key:
                rest = [sps, pps] + rest
            if len(self.times) < 100000:
                self.times.append((media, time.monotonic_ns(), when, len(body), int(key)))
            with self.cond:
                self.frames += 1
                self.keys += key
                self.last = time.monotonic()
                if not self.live:
                    if key:
                        self.queue.clear()
                    elif not self.queue:
                        continue
                self.queue.append((b"".join(START + n for n in rest), key, when))
                self.cond.notify()
        with self.cond:
            self.closed = True
            self.cond.notify()

    def sounding(self):
        """Sound without video is coming in, for long enough to know that no video will follow."""
        now = time.monotonic()
        return (self.sound_last is not None and not self.hold and now - self.sound_last < 1
                and now - self.sound_from > VIDEO_WAIT)

    def wait_first(self):
        """Waits until the Mac sends something: "beeld" (video), "geluid" (sound), or None when the receiver stops."""
        with self.cond:
            while not self.queue and not self.closed and not self.sounding():
                self.cond.wait(0.5)
            return "beeld" if self.queue else None if self.closed else "geluid"

    def get(self, timeout):
        with self.cond:
            self.cond.wait_for(lambda: self.queue or self.closed, timeout)
            return self.queue.popleft() if self.queue else None

    def gone(self):
        return self.closed or (self.stopped_at and time.monotonic() - max(self.stopped_at, self.last) > SILENT_MAC)

    def close(self):
        if self.child.poll() is None:
            self.child.terminate()
            try:
                self.child.wait(5)
            except subprocess.TimeoutExpired:
                self.child.kill()


def pump_audio(mac, session, stats):
    """Own thread: AAC-ELD from the Mac to Opus on the TV."""
    tc, s = Transcoder(), session.audio
    stats["tc"] = tc
    while not mac.closed and not session.ended and session.running:
        try:
            item = mac.audio[0]
            due = item[2] - time.monotonic_ns() <= EARLY_NS
            if due:
                item = mac.audio.popleft()
        except IndexError:  # empty, or just emptied by a pause
            due = False
        if due:
            kind, packet, when = item
            late = time.monotonic_ns() - when
            if late > DELAY_NS:
                stats["old"] = stats.get("old", 0) + 1  # should have been heard already
                continue
            stats["late"] = max(stats.get("late", 0), late // 1_000_000)
            tc.set_volume(mac.volume)
            frames = tc.feed(packet, when, kind)
        else:
            frames = tc.silence(time.monotonic_ns() - FILL_NS)
        for opus, t in frames:
            if t > s.t0:
                s.send(opus, True, t)
        if not due:
            mac.audio_event.wait(0.01)
            mac.audio_event.clear()


def play_sound(mac, session):
    """Sound only. Returns (reason, try again); the receiver simply stays available afterwards."""
    s = session.audio
    if not s:
        return "het apparaat neemt geen geluid aan", False
    stats = {}
    threading.Thread(target=pump_audio, args=(mac, session, stats), daemon=True).start()
    last_print = began = time.monotonic()
    while True:
        time.sleep(0.1)
        now = time.monotonic()
        if session.ended:
            return session.ended, False
        if mac.closed:
            return "de ontvanger stopte", False
        if mac.queue:
            return "de Mac stuurt nu ook beeld", True
        quiet = now - mac.sound_last
        if quiet > SOUND_IDLE or (quiet > 3 and mac.connections <= 0):
            return "de Mac stopte met geluid", True
        if now - s.last_feedback > SILENT_TV and s.in_flight() > 0:
            return "het apparaat reageert niet meer", True
        if now - last_print >= 5:
            last_print = now
            tc = stats.get("tc")
            print("  %s alleen geluid: %d s, ontvangen=%d verstuurd=%d niet bevestigd=%d opnieuw=%d, traagste bevestiging %d ms, "
                  "uit de Mac te laat %d ms, stilte %.0f s, sprongen=%d fouten=%d, volume %.0f dB, wachtrij=%d, verlopen=%d" % (
                      time.strftime("%H:%M:%S"), now - began, mac.sounds, s.n["frames"], s.in_flight(), s.n["opnieuw"], s.slowest,
                      stats.get("late", 0), tc.filled / 48000 if tc else 0, tc.jumps if tc else 0, tc.errors if tc else 0,
                      mac.volume, len(mac.audio), stats.get("old", 0)), flush=True)
            s.slowest = stats["late"] = 0


def sound_session(mac, host, port):
    print("  Er komt geluid van de Mac, zonder beeld. Het apparaat wordt gestart...", flush=True)
    event("verbinden")
    session, retry = None, False
    try:
        session = Session(host, port, audio=True, video=False, speaker=SPEAKER)
        event("geluid")
        reason, retry = play_sound(mac, session)
    except (OSError, RuntimeError, ValueError) as e:
        reason = "fout: %s" % e
    finally:
        if session:
            session.close()
    print("  Geluid gestopt: " + reason, flush=True)
    event("einde", reason)
    if not mac.closed:
        event("klaar")
    if not retry:
        mac.hold = True  # someone else is using the TV, or it refuses: do not keep trying


class WindowServer:
    """Checks every second whether the window system still answers. No picture is normal in itself:
    macOS sends nothing while the screen is still."""

    def __init__(self):
        self.last, self.on = time.monotonic(), True
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        cg.CGWindowListCopyWindowInfo.restype = ctypes.c_void_p
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        while self.on:
            windows = cg.CGWindowListCopyWindowInfo(1, 0)  # hangs for as long as the window system is stuck
            if windows:
                cf.CFRelease(windows)
            self.last = time.monotonic()
            time.sleep(1)

    def stuck(self):
        return time.monotonic() - self.last


def forward(mac, session, events):
    """Passes frames on until either side stops. Returns the reason."""
    s = session.stream
    keys_before = mac.keys
    asked = events.request_key()
    end = time.monotonic() + KEY_WAIT
    while asked and mac.keys == keys_before and time.monotonic() < end:
        time.sleep(0.02)
    fresh = mac.keys > keys_before
    print("  Keyframe op verzoek: %s" % ("ja" if fresh else "nee, ik haal de achterstand in" if asked
                                         else "geen eventkanaal, ik haal de achterstand in"), flush=True)
    with mac.cond:
        mac.live = True
    event("speelt")
    if session.audio:
        threading.Thread(target=pump_audio, args=(mac, session, mac.sound), daemon=True).start()
    else:
        print("  De tv neemt geen geluid aan; alleen beeld.", flush=True)
    last_ask = last_print = last_sent = time.monotonic()
    screen = WindowServer()
    prev = s.t0
    worst = worst_late = sent_bytes = 0
    seen = len(mac.times)
    while True:
        now = time.monotonic()
        idle = now - last_sent
        if session.ended:
            return session.ended, worst
        if mac.gone():
            return "de Mac stopte met synchroniseren", worst
        if idle > FROZEN and screen.stuck() > FROZEN:
            return "noodrem: de Mac reageerde %d s niet" % FROZEN, worst
        if now - s.last_feedback > SILENT_TV and s.in_flight() > 0:
            return "de tv reageert niet meer", worst
        # A request briefly interrupts the macOS encoder. If no picture came since the last one (still
        # screen), another request is pointless: the next picture will be a keyframe anyway.
        if last_sent > last_ask and now - last_ask >= KEY_GAP and (
                s.want_key or (now - last_ask >= KEY_EVERY and s.in_flight() < 20)):
            last_ask = now
            events.request_key()
        if now - last_print >= 5:
            rate = (s.n["bytes"] - sent_bytes) * 8 / (now - last_print) / 1e6
            last_print, sent_bytes = now, s.n["bytes"]
            a = session.audio
            print("  %s beeld %.1f Mbit/s, traagste bevestiging %d ms, Mac-vertraging %d ms, tv-buffer %d ms%s" % (
                time.strftime("%H:%M:%S"), rate, s.slowest, worst_late, s.tv_delay,
                " | geluid: traagste %d ms, uit de Mac %d ms, tv-buffer %d ms, stilte %.0f s" % (
                    a.slowest, mac.sound.get("late", 0), a.tv_delay,
                    mac.sound["tc"].filled / 48000 if "tc" in mac.sound else 0) if a else ""), flush=True)
            gaps = sorted((b[2] - a[2]) / 1e6 for a, b in zip(mac.times[seen:], mac.times[seen + 1:]))
            if gaps:
                print("  ritme: %.1f beelden/s, tussenpoos midden %.0f ms, 95%% onder %.0f ms, langste %.0f ms" % (
                    len(gaps) * 1000 / max(sum(gaps), 1), gaps[len(gaps) // 2], gaps[len(gaps) * 95 // 100], gaps[-1]), flush=True)
            seen = max(0, len(mac.times) - 1)
            s.slowest = worst_late = mac.sound["late"] = 0
            if a:
                a.slowest = 0
            print("  ontvangen=%d (key %d) wachtrij=%d niet bevestigd=%d (max %d) | %s | keyframes gevraagd=%d ok=%d" % (
                mac.frames, mac.keys, len(mac.queue), s.in_flight(), worst,
                " ".join("%s=%d" % x for x in s.n.items() if x[1] and x[0] != "bytes"), events.asked, events.ok)
                + (" | geluid: ontvangen=%d verstuurd=%d niet bevestigd=%d opnieuw=%d volume=%.0f dB" % (
                    mac.sounds, session.audio.n["frames"], session.audio.in_flight(), session.audio.n["opnieuw"],
                    mac.volume) if session.audio else ""), flush=True)
        item = mac.get(0.25)
        if item is None:
            continue
        data, key, when = item
        # Only while catching up: do not send faster than the TV acknowledges.
        while len(mac.queue) > 15 and s.in_flight() > 30 and not session.ended \
                and time.monotonic() - s.last_feedback < 1:
            time.sleep(0.005)
        prev = max(when, time.monotonic_ns() - MAX_LATE_NS, prev + 1_000_000)
        worst_late = max(worst_late, (time.monotonic_ns() - prev) // 1_000_000)
        s.send(data, key, prev)
        mac.gap = max(mac.gap, time.monotonic() - last_sent)
        last_sent = mac.sent_at = time.monotonic()
        worst = max(worst, s.in_flight())


def main():
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    host, _, port = sys.argv[1].partition(":")

    def stop(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    if MANAGED:
        threading.Thread(target=follow_parent, daemon=True).start()
    events = MacEvents()
    mac, session, reason, worst, began = MacVideo(events), None, "gestopt", 0, None
    try:
        first = mac.wait_first()
        while first == "geluid":
            sound_session(mac, host, int(port or 8009))
            first = mac.wait_first()
        if first:
            print("  Er komt beeld van de Mac. De tv wordt gestart...", flush=True)
            event("verbinden")
            session = Session(host, int(port or 8009), audio=True, fps=FPS)
            began = time.monotonic()
            reason, worst = forward(mac, session, events)
        else:
            reason = "de ontvanger stopte (code %s)" % mac.child.wait()
    except KeyboardInterrupt:
        pass
    except (OSError, RuntimeError, ValueError) as e:
        reason = "fout: %s" % e
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        took = time.monotonic() - began if began else 0
        silent = time.monotonic() - mac.sent_at if mac.sent_at else 0
        mac.close()  # release the Mac first, then the TV
        if session:
            session.close()
    event("einde", reason)
    if MANAGED and not session:
        return 0  # nothing was played: keep the report of the previous session
    lines = ["TEST 4 - live scherm met geluid naar %s" % host, "Afloop: " + reason, "Duur: %.0f s" % took,
             "Van de Mac: %d frames, %d keyframes" % (mac.frames, mac.keys),
             "Keyframes gevraagd: %d, door macOS goedgekeurd: %d, geweigerd: %d" % (events.asked, events.ok, events.bad)]
    if session:
        lines.append("Laatste tv-berichten: " + " ".join(a + str(b) for a, b in session.c.log[-12:]))
        s = session.stream
        lines.append("Langste stilte tussen frames: %.1f s, bij het einde: %.1f s" % (mac.gap, silent))
        lines += ["%s: %d" % x for x in s.n.items()]
        lines += ["bevestigd: %d van %d" % (s.acked + 1, s.next_id), "meeste onbevestigde frames: %d" % worst]
        lines.append("RTCP van de tv (soort: aantal): beeld %s, geluid %s" % (s.kinds, session.audio and session.audio.kinds))
        lines.append("Geluid van de Mac: %d pakketten, door de tv aangenomen: %s" % (mac.sounds, "ja" if session.audio else "nee"))
        tc = mac.sound.get("tc")
        if session.audio and tc:
            a = session.audio
            lines += ["geluid %s: %d" % x for x in a.n.items() if x[0] not in ("keyframes", "pli")]
            lines.append("geluid bevestigd: %d van %d, sprongen: %d, fouten: %d" % (a.acked + 1, a.next_id, tc.jumps, tc.errors))
        v, a = (sorted(mac.late[k]) for k in "VA")
        if v and a:
            lines.append("Geluid komt %.0f ms later binnen dan beeld (mediaan); traagste 1%% geluid: %.0f ms" % (
                (a[len(a) // 2] - v[len(v) // 2]) / 1e6, (a[len(a) * 99 // 100] - v[0]) / 1e6))
    with open(os.path.join(RESULTS, "live-tijden.csv"), "w") as f:
        f.write("mac_ns,aankomst_ns,tijd_ns,bytes,keyframe\n")
        f.writelines("%d,%d,%d,%d,%d\n" % x for x in mac.times)
    with open(os.path.join(RESULTS, "live.txt"), "w") as f:
        f.write("\n".join(lines) + "\n")
    print("\n" + "\n".join("  " + x for x in lines), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
