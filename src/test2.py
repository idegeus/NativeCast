#!/usr/bin/env python3
"""Test 2: accepteert de Chromecast een H.264-schermstream? (alleen standaardbibliotheek)

Stuurt een OFFER en leest het ANSWER. Er wordt nog GEEN beeld gestuurd.
"""
import json
import os
import random
import secrets
import socket
import ssl
import struct
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NS = "urn:x-cast:com.google.cast."
CONN, BEAT, RECV, RTC = NS + "tp.connection", NS + "tp.heartbeat", NS + "receiver", NS + "webrtc"
MIRROR_APP = "0F5096E8"
AUDIO_APP = "85CDB22F"  # dezelfde app voor speakers
APPS = {MIRROR_APP: "spiegelen (beeld+geluid)", "85CDB22F": "spiegelen (alleen geluid)",
        "674A0243": "Android-schermspiegelen", "CC1AD845": "standaard mediaspeler"}
FULL_CONNECT = {"type": "CONNECT", "origin": {}, "userAgent": "CastMenutest", "connType": 0,
                "senderInfo": {"sdkType": 2, "version": "15.605.1.3", "browserVersion": "120.0.0.0",
                               "platform": 4, "systemVersion": "14", "connectionType": 1}}


# --- mDNS ---------------------------------------------------------------
def _name(data, pos):
    labels, end, hops = [], None, 0
    while True:
        n = data[pos]
        if n & 0xC0 == 0xC0:
            end = end or pos + 2
            pos = ((n & 0x3F) << 8) | data[pos + 1]
            hops += 1
            if hops > 20:
                raise ValueError("mDNS-lus")
        elif n == 0:
            return ".".join(labels), end or pos + 1
        else:
            labels.append(data[pos + 1:pos + 1 + n].decode("utf-8", "replace"))
            pos += 1 + n


def parse_mdns(data, sender):
    """Geeft per Chromecast in een antwoord: naam, model, host, poort, id en of hij beeld en geluid heeft."""
    qd, an, ns_, ar = struct.unpack(">4H", data[4:12])
    pos = 12
    for _ in range(qd):
        _, pos = _name(data, pos)
        pos += 4
    srv, txt, addr = {}, {}, {}
    for _ in range(an + ns_ + ar):
        name, pos = _name(data, pos)
        kind, _, _, size = struct.unpack(">HHIH", data[pos:pos + 10])
        pos += 10
        rd = data[pos:pos + size]
        if kind == 33:
            srv[name] = (struct.unpack(">H", rd[4:6])[0], _name(data, pos + 6)[0])
        elif kind == 16:
            items, i = {}, 0
            while i < len(rd):
                part = rd[i + 1:i + 1 + rd[i]].decode("utf-8", "replace")
                key, _, value = part.partition("=")
                items[key] = value
                i += 1 + rd[i]
            txt[name] = items
        elif kind == 1:
            addr[name] = socket.inet_ntoa(rd)
        pos += size
    found = []
    for name, (port, host) in srv.items():
        if "_googlecast._tcp" in name:
            t = txt.get(name, {})
            ca = t.get("ca", "")
            found.append({"naam": t.get("fn") or name.split(".")[0], "model": t.get("md", "?"),
                          "host": addr.get(host, sender), "poort": port, "id": t.get("id", ""),
                          "beeld": ca.isdigit() and bool(int(ca) & 1), "geluid": ca.isdigit() and bool(int(ca) & 4)})
    return found


def find(seconds=4):
    q = struct.pack(">6H", 0, 0, 1, 0, 0, 0)
    q += b"".join(bytes([len(p)]) + p for p in (b"_googlecast", b"_tcp", b"local")) + b"\0"
    q += struct.pack(">HH", 12, 0x8001)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 4)
    s.settimeout(0.3)
    found, end, nxt = {}, time.time() + seconds, 0
    while time.time() < end:
        if time.time() >= nxt:
            s.sendto(q, ("224.0.0.251", 5353))
            nxt = time.time() + 1
        try:
            data, src = s.recvfrom(9000)
            for d in parse_mdns(data, src[0]):
                found[(d["host"], d["poort"])] = d
        except socket.timeout:
            pass
        except (ValueError, IndexError, struct.error):
            pass
    s.close()
    return sorted(found.values(), key=lambda d: (d["naam"], d["host"]))


def discover(seconds=4):
    return [(d["naam"], d["model"], d["host"], d["poort"]) for d in find(seconds)]


# --- Cast-kanaal (TLS + protobuf CastMessage) ---------------------------
def _varint(n):
    out = b""
    while n > 127:
        out += bytes([n & 127 | 128])
        n >>= 7
    return out + bytes([n])


def encode(src, dst, ns, text):
    out = b"\x08\0"
    for tag, value in ((2, src), (3, dst), (4, ns)):
        raw = value.encode()
        out += bytes([tag << 3 | 2]) + _varint(len(raw)) + raw
    raw = text.encode()
    out += b"\x28\0\x32" + _varint(len(raw)) + raw
    return struct.pack(">I", len(out)) + out


def decode(data):
    fields, i = {}, 0

    def varint():
        nonlocal i
        n = shift = 0
        while True:
            b = data[i]
            i += 1
            n |= (b & 127) << shift
            shift += 7
            if b < 128:
                return n
    while i < len(data):
        tag = varint()
        if tag & 7 == 0:
            fields[tag >> 3] = varint()
        elif tag & 7 == 2:
            n = varint()
            fields[tag >> 3] = data[i:i + n]
            i += n
        else:
            raise ValueError("onbekend protobuf-veld")
    return {"src": fields.get(2, b"").decode(), "ns": fields.get(4, b"").decode(),
            "text": fields.get(6, b"").decode("utf-8", "replace")}


class Cast:
    def __init__(self, host, port):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE  # Cast-apparaten hebben een zelfondertekend certificaat.
        self.s = ctx.wrap_socket(socket.create_connection((host, port), 6))
        self.me = "sender-%d" % random.randrange(10 ** 6)
        self.buf, self.rid, self.log = b"", 0, []

    def send(self, dst, ns, msg):
        if ns not in (BEAT,):
            self.log.append(("->", msg.get("type")))
        self.s.sendall(encode(self.me, dst, ns, json.dumps(msg)))

    def request(self, dst, ns, msg):
        self.rid += 1
        self.send(dst, ns, dict(msg, requestId=self.rid))
        return self.rid

    def recv(self, deadline):
        while True:
            if len(self.buf) >= 4:
                n = struct.unpack(">I", self.buf[:4])[0]
                if n > 1 << 20:
                    raise ValueError("bericht te groot")
                if len(self.buf) >= 4 + n:
                    raw, self.buf = self.buf[4:4 + n], self.buf[4 + n:]
                    m = decode(raw)
                    try:
                        m["json"] = json.loads(m["text"])
                    except ValueError:
                        m["json"] = {}
                    if not isinstance(m["json"], dict):
                        m["json"] = {}
                    if m["json"].get("type") == "PING":
                        self.send(m["src"], BEAT, {"type": "PONG"})
                        continue
                    # Sommige antwoorden gebruiken "responseType" in plaats van "type".
                    m["json"].setdefault("type", m["json"].get("responseType"))
                    st = m["json"].get("status")
                    self.log.append(("<-", "%s%s" % (m["json"].get("type"), "(%s)" % st if isinstance(st, str) else "")))
                    return m["json"]
            left = deadline - time.time()
            if left <= 0:
                return None
            self.s.settimeout(left)
            try:
                part = self.s.recv(65536)
            except (socket.timeout, ssl.SSLError):
                return None
            if not part:
                raise ConnectionError("Chromecast verbrak de verbinding")
            self.buf += part

    def wait(self, test, seconds):
        end = time.time() + seconds
        while True:
            m = self.recv(end)
            if m is None or test(m):
                return m


def app_of(m):
    status = m.get("status")
    if not isinstance(status, dict):  # LAUNCH_STATUS heeft hier tekst, bv. USER_PENDING_AUTHORIZATION
        return None
    for a in status.get("applications") or []:
        if a.get("appId") in (MIRROR_APP, AUDIO_APP) and a.get("transportId"):
            return a
    return None


def offer(codec, seq):
    stream = {
        "index": 0, "type": "video_source", "codecName": codec, "rtpProfile": "cast",
        "rtpPayloadType": 96, "ssrc": random.randrange(1, 2 ** 31), "targetDelay": 400,
        "aesKey": secrets.token_hex(16), "aesIvMask": secrets.token_hex(16), "timeBase": "1/90000",
        "maxFrameRate": "30000/1000", "maxBitRate": 8000000, "errorRecoveryMode": "castv2",
        "receiverRtcpEventLog": False, "resolutions": [{"width": 1920, "height": 1080}],
    }
    if codec == "h264":
        stream.update(codecParameter="avc1.64002A", profile="high", level="4.2")
    return {"type": "OFFER", "seqNum": seq, "offer": {"castMode": "mirroring", "supportedStreams": [stream]}}


def scan(device):
    """Vraagt zonder iets te starten welke apps het apparaat kent."""
    host, port = device[2], device[3]
    out = {"apps": None, "firmware": "?", "nu": "?", "fout": None}
    try:
        # Alleen het lokale apparaat zelf, dus zonder systeemproxy.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        info = json.loads(opener.open("http://%s:8008/setup/eureka_info" % host, timeout=3).read(65536))
        out["firmware"] = str(info.get("cast_build_revision") or info.get("build_version") or "?")
    except Exception:  # deze info is alleen extra; elk probleem hier mag de test niet stoppen
        pass
    c = None
    try:
        c = Cast(host, port)
        c.send("receiver-0", CONN, FULL_CONNECT)
        c.request("receiver-0", RECV, {"type": "GET_STATUS"})
        m = c.wait(lambda m: m["type"] == "RECEIVER_STATUS", 5)
        if m:
            apps = (m.get("status") or {}).get("applications") or []
            out["nu"] = ", ".join(str(a.get("displayName") or a.get("appId")) for a in apps) or "niets"
        c.request("receiver-0", RECV, {"type": "GET_APP_AVAILABILITY", "appId": list(APPS)})
        m = c.wait(lambda m: isinstance(m.get("availability"), dict), 8)
        if m:
            out["apps"] = {k: v == "APP_AVAILABLE" for k, v in m["availability"].items()}
    except (OSError, ValueError, KeyError) as e:
        out["fout"] = str(e)
    finally:
        if c:
            c.s.close()
    return out


def launch(c, res, app_id=MIRROR_APP):
    """Probeert de spiegel-app op een paar manieren te starten."""
    tries = [("kort", {}), ("app-types", {"supportedAppTypes": ["WEB", "ANDROID_TV"], "language": "en-US"}), ("nogmaals", {})]
    for i, (label, extra) in enumerate(tries):
        if i:
            time.sleep(2)
        rid = c.request("receiver-0", RECV, dict({"type": "LAUNCH", "appId": app_id}, **extra))
        def done(m):
            return app_of(m) or (m.get("type") in ("LAUNCH_ERROR", "INVALID_REQUEST")
                                 and m.get("requestId") in (rid, None))

        def pending(m):
            return m.get("type") == "LAUNCH_STATUS" and "PENDING" in str(m.get("status"))
        m = c.wait(lambda m: done(m) or pending(m), 20)
        if m and pending(m):
            print("  De tv vraagt om toestemming. Kies op de tv voor toestaan (60 seconden).", flush=True)
            m = c.wait(done, 60)
        app = app_of(m or {})
        why = "gelukt" if app else (m or {}).get("reason") or "geen antwoord"
        res["pogingen"].append("%s: %s" % (label, why))
        if app:
            return app
    return None


def probe(host, port):
    """Start de spiegel-app, vraag mogelijkheden, bied H.264 aan en stop weer."""
    res = {"h264": None, "fout": None, "mediaCaps": None, "constraints": None, "pogingen": []}
    c = Cast(host, port)
    session = None
    try:
        c.send("receiver-0", CONN, FULL_CONNECT)
        app = launch(c, res)
        if not app:
            res["fout"] = "spiegel-app startte niet"
            return res
        session, dst = app["sessionId"], app["transportId"]
        c.send(dst, CONN, {"type": "CONNECT"})
        c.send(dst, RTC, {"type": "GET_CAPABILITIES", "seqNum": 1})
        m = c.wait(lambda m: m.get("type") == "CAPABILITIES_RESPONSE", 5)
        if m:
            res["mediaCaps"] = (m.get("capabilities") or {}).get("mediaCaps")
        c.send(dst, RTC, offer("h264", 2))
        m = c.wait(lambda m: m.get("type") == "ANSWER" and m.get("seqNum", 2) == 2, 10)
        if m is None:
            res["fout"] = "geen antwoord op het H.264-aanbod"
        elif m.get("result") == "ok" and 0 in ((m.get("answer") or {}).get("sendIndexes") or []):
            res["h264"] = True
            res["constraints"] = (m["answer"].get("constraints") or {}).get("video")
        else:
            res["h264"] = False
            res["fout"] = json.dumps(m.get("error") or m.get("result"))
        return res
    finally:
        res["log"] = c.log
        try:
            if session:
                c.request("receiver-0", RECV, {"type": "STOP", "sessionId": session})
                c.wait(lambda m: m.get("type") == "RECEIVER_STATUS" and not app_of(m), 4)
        except (OSError, ValueError):
            pass
        c.s.close()


def main():
    if len(sys.argv) > 1:
        host, _, port = sys.argv[1].partition(":")
        devices = [(host, "handmatig", host, int(port or 8009))]
    else:
        print("  Chromecasts zoeken...", flush=True)
        try:
            devices = discover()
        except OSError as e:
            print("  Zoeken mislukt: %s\n  Geef Terminal toegang bij Privacy en beveiliging > Lokaal netwerk." % e)
            return 1
    if not devices:
        print("  Niets gevonden. Controleer de wifi en Privacy en beveiliging > Lokaal netwerk,\n"
              "  of geef het IP-adres zelf op:  ./test2-chromecast.command 192.168.1.50")
        return 1
    print("  %d gevonden. Ik vraag ze wat ze kunnen (er wordt niets onderbroken)...\n" % len(devices), flush=True)
    with ThreadPoolExecutor(8) as pool:
        scans = list(pool.map(scan, devices))
    report = ["TEST 2 - overzicht"]
    for i, (d, sc) in enumerate(zip(devices, scans), 1):
        ok = None if sc["apps"] is None else sc["apps"].get(MIRROR_APP, False)
        report.append("%d. %s (%s) - %s" % (i, d[0], d[1], d[2]))
        report.append("   Spiegelen: %s | firmware %s | nu actief: %s" % (
            {True: "JA", False: "NEE", None: "onbekend"}[ok], sc["firmware"], sc["nu"]))
        if sc["apps"] is not None:
            report.append("   Apps: " + ", ".join("%s %s" % (k, "ja" if sc["apps"].get(k) else "nee") for k in APPS))
        if sc["fout"]:
            report.append("   Melding: " + sc["fout"])
    print("\n".join("  " + x for x in report))
    os.makedirs(os.path.join(HERE, "resultaat"), exist_ok=True)
    with open(os.path.join(HERE, "resultaat", "test2.txt"), "w") as f:
        f.write("\n".join(report) + "\n")
    answer = input("\n  Kies een apparaat met Spiegelen: JA. Dit onderbreekt wat er nu speelt.\n  Typ het nummer (Enter = stoppen): ").strip()
    if not answer.isdigit() or not 1 <= int(answer) <= len(devices):
        print("  Gestopt, er is niets gestart. Het overzicht staat in resultaat/test2.txt")
        return 0
    name, model, host, port = devices[int(answer) - 1]
    print("  Testen, dit duurt maximaal een minuut...", flush=True)
    try:
        r = probe(host, port)
    except (OSError, ValueError) as e:
        r = {"h264": None, "fout": str(e)}
    verdict = {True: "JA", False: "NEE", None: "ONBEKEND"}[r["h264"]]
    lines = ["TEST 2 - Chromecast", "Model: %s" % model, "Accepteert H.264-aanbod: %s" % verdict,
             "Opgegeven mogelijkheden: %s" % (", ".join(map(str, r.get("mediaCaps") or [])) or "niet gemeld")]
    if r.get("constraints"):
        lines.append("Videolimieten: " + json.dumps(r["constraints"]))
    if r.get("fout"):
        lines.append("Melding: " + r["fout"])
    if r.get("pogingen"):
        lines.append("Starten: " + "; ".join(r["pogingen"]))
    if r.get("log"):
        lines.append("Berichten: " + " ".join(a + str(b) for a, b in r["log"]))
    with open(os.path.join(HERE, "resultaat", "test2.txt"), "a") as f:
        f.write("\n" + "\n".join(lines) + "\n")
    print("\n" + "\n".join("  " + x for x in lines) + "\n")
    return 0 if r["h264"] else 1


if __name__ == "__main__":
    sys.exit(main())
