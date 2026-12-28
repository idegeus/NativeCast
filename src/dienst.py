#!/usr/bin/env python3
"""Keeps a separate display or sound output ready in macOS for every Chromecast. Part of the app.

Keeps looking for Chromecasts, speakers and groups and runs a separate live.py for each. The TV only starts
once someone picks it in the menu. Talks to the app in JSON lines:

    stdout  {"tvs": [{"id", "naam", "model", "speaker", "aan", "staat", "uitleg"}]}  on every change
            (naam = name, aan = enabled, staat = state, uitleg = explanation)
            staat: uit (off), start, klaar (ready), verbinden (connecting), speelt (mirroring), geluid (sound only)
    stdin   {"uit": [id, ...]}  devices that should not be in the menu; nothing starts before this arrives
            {"stop": id}        stop casting
            {"zoek": true}      search now
When stdin closes, everything stops cleanly.
"""
import fcntl
import hashlib
import json
import os
import signal
import subprocess
import sys
import threading
import time

import test2

SRC = os.path.dirname(os.path.abspath(__file__))
LOGS = os.environ.get("CAST_LOGS", os.path.expanduser("~/Library/Logs/NativeCast"))
SEARCH = 20       # seconds between searches
GONE = 300        # not seen for this long: remove from the menu (replies sometimes get lost on Wi-Fi)
LOG_MAX = 2_000_000
BUSY = ("verbinden", "speelt", "geluid")


class Tv:
    def __init__(self, info):
        self.id, self.info, self.seen = info["id"], info, time.monotonic()
        self.name = info["naam"]
        self.proc = None
        self.used = None        # (host, port, name) that live.py is running with
        self.state, self.note = "uit", ""
        self.fails, self.after, self.started = 0, 0, 0
        self.stopping = False

    def start(self, changed):
        h = hashlib.sha256(self.id.encode()).hexdigest()
        folder = os.path.join(LOGS, h[:12])
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, "verloop.log")
        if os.path.exists(path) and os.path.getsize(path) > LOG_MAX:
            os.replace(path, path + ".1")
        env = dict(os.environ, CAST_BEHEERD="1", RESULTAAT_MAP=folder, TEST_NAAM=self.name,
                   MIRROR_DEVICE_ID="02:" + ":".join(h[i:i + 2] for i in range(0, 10, 2)),
                   MIRROR_HOST_LABEL="cast-" + h[:12],
                   MIRROR_PI="-".join((h[12:20], h[20:24], "4" + h[24:27], "8" + h[27:30], h[30:42])))
        if not self.info["beeld"]:
            # Never use the MIRROR_MODEL of an AirPort Express: macOS then falls back to the old ANNOUNCE, which we do not support
            env.update(CAST_SPEAKER="1", MIRROR_AUDIO_ONLY="1")
        self.used = (self.info["host"], self.info["poort"], self.name)
        self.state, self.stopping, self.started = "start", False, time.monotonic()
        self.proc = subprocess.Popen(
            [sys.executable, "-u", os.path.join(SRC, "live.py"), "%s:%d" % self.used[:2]],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env, start_new_session=True)
        threading.Thread(target=self._read, args=(self.proc, path, changed), daemon=True).start()

    def _read(self, proc, path, changed):
        with open(path, "a") as log:
            log.write("\n=== %s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), self.name))
            for raw in proc.stdout:
                line = raw.decode("utf-8", "replace").rstrip()
                log.write(line + "\n")
                log.flush()
                if line.startswith("@") and proc is self.proc:
                    state, _, detail = line[1:].partition(" ")
                    if state == "einde":
                        normal = detail.startswith(("gestopt", "de Mac "))
                        self.note = "" if normal else detail
                    else:
                        self.state = state
                        if state in ("speelt", "geluid"):
                            self.note = ""
                    changed.set()
        changed.set()

    def stop(self):
        if self.proc and not self.stopping:
            self.stopping = True
            try:
                self.proc.terminate()
            except OSError:
                pass


class Service:
    def __init__(self):
        self.tvs = {}
        self.lock = threading.Lock()
        self.changed, self.search, self.ready = threading.Event(), threading.Event(), threading.Event()
        self.off, self.running, self.shown = set(), True, None

    def listen(self):
        for line in sys.stdin:
            try:
                m = json.loads(line)
            except ValueError:
                continue
            with self.lock:
                if isinstance(m.get("uit"), list):
                    self.off = set(m["uit"])
                    self.ready.set()
                if m.get("stop") in self.tvs:
                    self.tvs[m["stop"]].stop()
            if m.get("zoek"):
                self.search.set()
            self.changed.set()
        self.quit()

    def quit(self, *_):
        self.running = False
        self.ready.set()
        self.search.set()
        self.changed.set()

    def look(self):
        while self.running:
            self.search.clear()
            try:
                found = test2.find(3)
            except OSError:  # no network
                found = []
            with self.lock:
                for info in found:
                    if not (info["beeld"] or info["geluid"]) or not info["id"]:
                        continue
                    tv = self.tvs.get(info["id"])
                    if tv:
                        tv.info, tv.seen = info, time.monotonic()
                    else:
                        self.tvs[info["id"]] = Tv(info)
                self.names()
            self.changed.set()
            self.search.wait(SEARCH)

    def names(self):
        """Names must be unique in the menu and fit in a DNS label."""
        taken = set()
        for tv in sorted(self.tvs.values(), key=lambda t: t.id):
            base = name = tv.info["naam"].encode()[:45].decode("utf-8", "ignore")
            n = 2
            while name in taken:
                name, n = "%s (%d)" % (base, n), n + 1
            taken.add(name)
            tv.name = name

    def step(self):
        now = time.monotonic()
        for tv in list(self.tvs.values()):
            wanted = tv.id not in self.off
            gone = now - tv.seen > GONE and tv.state not in BUSY
            if tv.proc and tv.proc.poll() is not None:
                quick = not tv.stopping and now - tv.started < 10
                tv.fails = tv.fails + 1 if quick else 0
                tv.after = now + (min(60, 2 ** tv.fails) if quick else 0.5)
                if quick and not tv.note:
                    tv.note = "start niet, zie het logboek"
                tv.proc.stdin.close()
                tv.proc, tv.state = None, "start"
            if tv.proc:
                moved = tv.used != (tv.info["host"], tv.info["poort"], tv.name)
                if not wanted or gone or (moved and tv.state not in BUSY):
                    tv.stop()
            elif gone:
                del self.tvs[tv.id]
            elif not wanted:
                tv.state, tv.note = "uit", ""
            elif now >= tv.after:
                tv.start(self.changed)

    def show(self):
        tvs = [{"id": t.id, "naam": t.name, "model": t.info["model"], "speaker": not t.info["beeld"], "aan": t.id not in self.off,
                "staat": t.state, "uitleg": t.note} for t in sorted(self.tvs.values(), key=lambda t: t.name.lower())]
        if tvs != self.shown:
            self.shown = tvs
            print(json.dumps({"tvs": tvs}, ensure_ascii=False), flush=True)

    def run(self):
        threading.Thread(target=self.listen, daemon=True).start()
        self.ready.wait()
        threading.Thread(target=self.look, daemon=True).start()
        while self.running:
            self.changed.wait(1)
            self.changed.clear()
            with self.lock:
                if self.running:
                    self.step()
                    self.show()
        with self.lock:
            procs = [t.proc for t in self.tvs.values() if t.proc]
            for t in self.tvs.values():
                t.stop()
        end = time.monotonic() + 15
        for p in procs:
            try:
                p.wait(max(0.1, end - time.monotonic()))
            except subprocess.TimeoutExpired:
                p.kill()


def main():
    os.makedirs(LOGS, exist_ok=True)
    lock = open(os.path.join(LOGS, "dienst.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("dienst.py draait al", file=sys.stderr)
        return 3
    service = Service()
    signal.signal(signal.SIGTERM, service.quit)
    signal.signal(signal.SIGINT, service.quit)
    signal.signal(signal.SIGPIPE, signal.SIG_IGN)
    try:
        service.run()
    except BrokenPipeError:  # the app is gone; live.py stops by itself once our pipe closes
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
