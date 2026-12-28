#!/usr/bin/env python3
"""Test 1: verschijnt de ontvanger in Schermsynchronisatie en komen beeld en geluid binnen?"""
import os
import re
import statistics
import signal
import struct
import subprocess
import sys
import threading

from mp4 import Mp4Writer, split_nals, sps_info

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NAME = os.environ.get("TEST_NAAM", "Cast-test")
OUT = os.path.join(HERE, "resultaat")
PROFILES = {66: "Baseline", 77: "Main", 100: "High"}


def read_exact(f, n):
    data = b""
    while len(data) < n:
        part = f.read(n - len(data))
        if not part:
            return None
        data += part
    return data


def main():
    os.makedirs(OUT, exist_ok=True)
    video_path = os.path.join(OUT, "opname.mp4")
    if os.path.exists(video_path):
        os.remove(video_path)
    log = open(os.path.join(OUT, "test1.log"), "w")
    env = dict(os.environ, MIRROR_HOST_LABEL="cast-test-ontvanger")
    # Eigen sessie, zodat Ctrl+C alleen dit script raakt en de opname netjes sluit.
    child = subprocess.Popen([os.environ.get("ONTVANGER", os.path.join(HERE, "build", "ontvanger")), NAME],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, start_new_session=True)

    def watch():
        for raw in child.stderr:
            line = raw.decode("utf-8", "replace").rstrip()
            # Sleutels en sessiegegevens niet in het log bewaren.
            log.write(re.sub(r"[0-9a-fA-F]{32,}", "<verborgen>", line) + "\n")
            log.flush()
            if line.startswith("AIRPLAY-READY"):
                print("\n  De ontvanger draait.\n"
                      "  1. Open het Bedieningspaneel > Schermsynchronisatie\n"
                      '  2. Kies "%s"\n'
                      "  3. Kies synchroniseren (dupliceren), niet uitbreiden\n"
                      '  4. Kies "%s" ook bij Geluid in het Bedieningspaneel\n'
                      "  5. Speel zo'n 20 seconden een video af\n"
                      "  6. Kom terug naar dit venster en druk Ctrl+C\n" % (NAME, NAME), flush=True)
            elif line.startswith("AIRPLAY-SIZE"):
                print("  Beeldformaat gemeld door macOS: " + line.split()[1], flush=True)

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()

    def stop(*_):
        if child.poll() is None:
            child.terminate()
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)

    writer, sps, pps = None, None, None
    t0 = last_print = None
    frames = keys = total = longest = sounds = 0
    offsets = {"A": [], "V": []}
    prev = None
    while True:
        head = read_exact(child.stdout, 21)
        if head is None:
            break
        kind_, size, ns, media = struct.unpack(">cIQQ", head)
        body = read_exact(child.stdout, size)
        if body is None:
            break
        now = ns / 1e9
        if kind_ == b"A":
            sounds += 1
            if sounds == 1:
                print("  Er komt geluid binnen!", flush=True)
            if media:
                offsets["A"].append(ns - media)
            if writer:
                writer.add_audio(body, ns - base)
            continue
        if media:
            offsets["V"].append(ns - media)
        video, key = [], False
        for nal in split_nals(body):
            kind = nal[0] & 31
            if kind == 7:
                if sps is not None and nal != sps:
                    print("  Let op: macOS veranderde het beeldformaat; start de test zo nodig opnieuw.")
                    stop()
                    break
                sps = nal
            elif kind == 8:
                pps = nal
            elif kind in (1, 5, 6):
                video.append(nal)
                key = key or kind == 5
        if not video or not sps or not pps or (writer is None and not key):
            continue
        if writer is None:
            writer = Mp4Writer(video_path)
            t0 = last_print = now
            base = ns
            print("  Er komt beeld binnen!", flush=True)
        writer.sps, writer.pps = sps, pps
        writer.add(video, ns - base, key)
        frames += 1
        keys += key
        total += size
        if prev is not None:
            longest = max(longest, now - prev)
        prev = now
        if now - last_print >= 2:
            print("  %d frames, %.1f fps gemiddeld" % (frames, frames / (now - t0)), flush=True)
            last_print = now
    child.wait()
    watcher.join(2)
    log.close()

    lines = ["TEST 1 - Schermsynchronisatie"]
    if writer:
        writer.close()
        w, h, profile, level = sps_info(sps)
        secs = max(prev - t0, 0.001)
        lines += ["Beeld ontvangen: JA",
                  "Formaat: %dx%d, H.264 %s level %.1f (avc1.%s)" % (
                      w, h, PROFILES.get(profile, str(profile)), level / 10, sps[1:4].hex()),
                  "Frames: %d in %.1f s (%.1f fps)" % (frames, secs, frames / secs),
                  "Keyframes: %d" % keys,
                  "Bitrate: %.1f Mbit/s" % (total * 8 / secs / 1e6),
                  "Geluid ontvangen: %s" % ("JA, %d pakketten (%.1f s)" % (sounds, sounds * 480 / 44100) if sounds else "NEE"),
                  "Langste pauze tussen frames: %.0f ms" % (longest * 1000),
                  "Opname: resultaat/opname.mp4"]
        if offsets["A"] and offsets["V"]:
            # Beide tijden komen van dezelfde Mac-klok; dit verschil is later nodig om synchroon te casten.
            diff = (statistics.median(offsets["A"]) - statistics.median(offsets["V"])) / 1e6
            lines.insert(-1, "Verschil geluid/beeld: %.0f ms" % diff)
    else:
        lines += ["Beeld ontvangen: NEE",
                  "Stond \"%s\" wel in de lijst? Vermeld dat bij het delen." % NAME,
                  "Exitcode ontvanger: %s" % child.returncode]
    with open(os.path.join(OUT, "test1.txt"), "w") as f:
        f.write("\n".join(lines) + "\n")
    print("\n" + "\n".join("  " + x for x in lines) + "\n")
    return 0 if writer else 1


if __name__ == "__main__":
    sys.exit(main())
