"""A pretend XR18 with a pretend worship band, for demos and tests. No hardware needed.

Models what matters here: per-channel spectra, low cut, EQ, gate-free compression, sends, reverb
return, stereo linking, meters and the analyser. It is not an audio simulator.
"""
import math
import random
import socket
import struct
import threading
import time

from . import dsp
from .roles import ROLES
from .xair import OFF, RATIOS, SEND, FADER, decode, encode, encode_meters, scale_for

# name, role whose tone it is based on, level dBFS, tone faults {Hz: dB}, when it plays
BAND = [
    ("Pastor", "speech", -30, {100: 8, 220: 9, 500: 0, 3000: -7, 9000: -9}, "talk"),
    ("Lead Vox", "lead", -24, {150: 2, 300: 6, 900: 1, 3200: 6, 9000: -3}, "song"),
    ("BGV 1", "bgv", -19, {200: 7, 1000: 0, 4000: -5}, "song"),
    ("BGV 2", "bgv", -33, {250: 5, 2500: 6, 9000: 0}, "song"),
    ("Kick", "kick", -14, {60: 0, 350: 11, 1500: 0, 4000: -5}, "band"),
    ("Snare", "snare", -17, {200: 0, 500: 8, 5000: -5}, "band"),
    ("OH", "overhead", -26, {200: 5, 3000: 6, 9000: 0}, "band"),
    ("Bass", "bass", -12, {60: 5, 200: 7, 900: -4}, "band"),
    ("Ac Gtr", "acoustic", -22, {180: 9, 1500: 0, 6000: 4}, "band"),
    ("El Gtr", "electric", -16, {250: 5, 3000: 6}, "band"),
    ("Keys L", "keys", -20, {250: 6, 3000: -3}, "band"),
    ("Keys R", "keys", -20, {250: 6, 3000: -3}, "band"),
    ("Click", "playback", -10, {}, "band"),
    ("Video PC", "playback", -20, {}, "never"),
    ("", "speech", -100, {}, "never"),
    ("", "speech", -100, {}, "never"),
]
FLAT = [0.0] * 100
CYCLE = 100  # seconds: band 0-60 (singing 5-55), talk 60-95 (soft keys underneath)


class FakeXR18:
    def __init__(self, clock=time.monotonic, seed=1):
        self.clock, self.rng = clock, random.Random(seed)
        self.v = self._factory()
        self.clients = {}           # reply function -> /xremote expiry
        self.subs = {}              # (reply function, meter) -> expiry
        self.writes = []            # every (address, value) a client changed
        self.spec, self.env, self.gr = [], [0.0] * 16, [0.0] * 16
        for name, role, level, faults, when in BAND:
            tone = ROLES[role].curve or dsp.interp({20: -6, 100: 0, 1000: -6, 10000: -18})
            bad = dsp.interp(faults) if faults else FLAT
            self.spec.append([a + b for a, b in zip(tone, bad)])
        # a ringing resonance on the lead vocal microphone
        self.spec[1] = [x + dsp.band_gain(2, 2500, 10, 8, f) for x, f in zip(self.spec[1], dsp.FREQS)]
        for s in self.spec:
            total = 10 * math.log10(sum(10 ** (x / 10) for x in s))
            s[:] = [x - total for x in s]
        self._eq_cache = {}
        self.out = {}               # latest computed levels, for tests
        self.verb = [-90.0] * 4
        self.bus_gr = 0.0
        self.t0 = clock()

    # ------------------------------------------------------------ parameters
    def _factory(self):
        v = {"/-prefs/usbifcmode": 0, "/-stat/rta/source": 32, "/-stat/rta/pos": 1, "/-prefs/rta/det": 0,
             "/-prefs/rta/decay": 0.5, "/lr/mix/fader": 0.75, "/lr/mix/on": 1}

        def f(a, x):
            v[a] = scale_for(a).to_float(x)

        def dyn(p):
            v.update({p + "on": 0, p + "mode": 0, p + "det": 0, p + "ratio": 5, p + "auto": 0, p + "keysrc": 0,
                      p + "filter/on": 0})
            for k, x in (("thr", 0), ("knee", 1), ("mgain", 0), ("attack", 10), ("hold", 10), ("release", 150),
                         ("mix", 100)):
                f(p + k, x)

        def eq(p, n):
            v[p + "on"] = 1
            for i in range(1, n + 1):
                v[p + "%d/type" % i] = 2
                f(p + "%d/f" % i, 60 * 3.5 ** (i - 1) if n == 4 else 60 * 2.5 ** (i - 1))
                f(p + "%d/g" % i, 0)
                f(p + "%d/q" % i, 2)

        def sends(p, bus_db=OFF):
            for i in range(1, 11):
                f(p + "mix/%02d/level" % i, bus_db if i <= 2 else OFF)
                v[p + "mix/%02d/tap" % i] = 2 if i < 7 else 4
                v[p + "mix/%02d/grpon" % i] = 0
                if i in (1, 3, 5):
                    f(p + "mix/%02d/pan" % i, 0)

        for n in range(1, 17):
            p = "/ch/%02d/" % n
            v.update({p + "config/name": BAND[n - 1][0], p + "config/insrc": n - 1, p + "config/rtnsrc": n - 1,
                      p + "preamp/rtnsw": 0, p + "preamp/hpon": 0, p + "mix/on": 1, p + "mix/lr": 1, p + "grp/dca": 0,
                      p + "insert/on": 0, p + "insert/sel": 0, "/headamp/%02d/gain" % n: 0.5})
            f(p + "preamp/hpf", 20)
            f(p + "mix/fader", -5)
            f(p + "mix/pan", 0)
            eq(p + "eq/", 4)
            dyn(p + "dyn/")
            v.update({p + "gate/on": 0, p + "gate/mode": 3, p + "gate/keysrc": 0, p + "gate/filter/on": 0})
            for k, x in (("thr", -80), ("range", 60), ("attack", 1), ("hold", 500), ("release", 980)):
                f(p + "gate/" + k, x)
            sends(p, -10)  # bus 1/2 are stage monitors
            if n % 2:
                v["/config/chlink/%d-%d" % (n, n + 1)] = 1 if n == 11 else 0
        for r in ("1", "2", "3", "4", "aux"):
            p = "/rtn/%s/" % r
            sends(p)
            v.update({p + "mix/lr": 1, p + "mix/on": 1})
            f(p + "mix/fader", 0)
        for n in range(1, 5):
            v.update({"/dca/%d/on" % n: 1, "/fx/%d/type" % n: 5, "/fx/%d/insert" % n: 0, "/fxsend/%d/mix/on" % n: 1})
            f("/fxsend/%d/mix/fader" % n, 0)
            v.update({"/fx/%d/par/%02d" % (n, i): 0.5 if i < 13 else float("nan") for i in range(1, 17)})
        for n in range(1, 7):
            p = "/bus/%d/" % n
            v.update({p + "config/name": "", p + "mix/on": 1, p + "mix/lr": 0, p + "eq/mode": 0, p + "insert/on": 0,
                      p + "insert/sel": 0})
            f(p + "mix/fader", 0)
            f(p + "mix/pan", 0)
            eq(p + "eq/", 6)
            dyn(p + "dyn/")
            if n % 2:
                v["/config/buslink/%d-%d" % (n, n + 1)] = 0
        for n in range(1, 19):
            v.update({"/routing/usb/%02d/src" % n: n - 1 if n < 17 else n + 19, "/routing/usb/%02d/pos" % n: 0})
        return v

    def _partners(self, a):
        """Addresses the console mirrors because of stereo links."""
        out, part = [], a.split("/")
        if part[1] == "ch" and part[3] in ("eq", "dyn", "gate", "preamp") or \
                part[1] == "ch" and part[3] == "mix" and part[-1] != "pan":
            n = int(part[2])
            odd = n - 1 + n % 2
            if self.v["/config/chlink/%d-%d" % (odd, odd + 1)] == 1:
                out.append(a.replace("/ch/%02d/" % n, "/ch/%02d/" % (odd * 2 + 1 - n)))
        if part[1] == "bus" and part[3] in ("eq", "dyn", "mix") and part[-1] != "pan":
            n = int(part[2])
            odd = n - 1 + n % 2
            if self.v["/config/buslink/%d-%d" % (odd, odd + 1)] == 1:
                out.append(a.replace("/bus/%d/" % n, "/bus/%d/" % (odd * 2 + 1 - n)))
        if part[1] in ("ch", "rtn") and part[3] == "mix" and len(part) == 6 and part[4] <= "06" and part[5] != "pan":
            n = int(part[4])
            odd = n - 1 + n % 2
            if self.v["/config/buslink/%d-%d" % (odd, odd + 1)] == 1:
                out.append(a.replace("/mix/%02d/" % n, "/mix/%02d/" % (odd * 2 + 1 - n)))
        return out

    def change(self, a, value):
        """A change as if made in X AIR Edit or by a client."""
        for x in [a] + self._partners(a):
            if x in self.v and type(self.v[x]) is type(value):
                self.v[x] = value
                self._push(encode(x, value))
        if "/buslink/" in a and value == 1:
            odd = int(a.split("/")[-1].split("-")[0])
            for x in list(self.v):
                if "/mix/%02d/" % odd in x and not x.endswith("pan"):
                    y = x.replace("/mix/%02d/" % odd, "/mix/%02d/" % (odd + 1))
                    if self.v[y] != self.v[x]:
                        self.v[y] = self.v[x]
                        self._push(encode(y, self.v[x]))
        if a.startswith("/fx/") and a.endswith("/type"):  # a new effect loads its own defaults
            for i in range(1, 13):
                x = a[:-4] + "par/%02d" % i
                self.v[x] = 0.5
                self._push(encode(x, 0.5))

    def _push(self, data):
        now = self.clock()
        for reply, until in list(self.clients.items()):
            if until > now:
                reply(data)

    def handle(self, data, reply):
        a, args = decode(data)
        now = self.clock()
        if a == "/xinfo":
            reply(encode(a, "127.0.0.1", "Demo Church", "XR18", "1.26"))
        elif a == "/xremote":
            self.clients[reply] = now + 10
        elif a == "/meters":
            self.subs[(reply, int(args[0].rsplit("/", 1)[1]))] = now + 5
        elif not args and a in self.v:
            reply(encode(a, self.v[a]))
        elif args and a in self.v:
            self.writes.append((a, args[0]))
            v = args[0]
            s = scale_for(a)
            if s:  # the console keeps values on its own step grid
                v = round(v * (s.steps - 1)) / (s.steps - 1)
                v = struct.unpack("f", struct.pack("f", v))[0]
            self.change(a, v)

    # ------------------------------------------------------------ sound
    def _shape(self, p, bands, hpf):
        """EQ + low cut of a strip as linear power factors per band (cached until a setting changes)."""
        v = self.v
        key = tuple(v[p + "eq/%d/%s" % (i, k)] for i in range(1, bands + 1) for k in ("type", "f", "g", "q"))
        key += (v[p + "eq/on"],) + ((v[p + "preamp/hpon"], v[p + "preamp/hpf"]) if hpf else ())
        old = self._eq_cache.get(p)
        if old and old[0] == key:
            return old[1]
        c = FLAT
        if v[p + "eq/on"]:
            c = dsp.curve([(v[p + "eq/%d/type" % i],) + tuple(
                scale_for(p + "eq/%d/%s" % (i, k)).to_eng(v[p + "eq/%d/%s" % (i, k)]) for k in "fgq")
                for i in range(1, bands + 1)])
        if hpf and v[p + "preamp/hpon"]:
            f0 = scale_for(p + "preamp/hpf").to_eng(v[p + "preamp/hpf"])
            c = [x + dsp.low_cut(f0, f) for x, f in zip(c, dsp.FREQS)]
        self._eq_cache[p] = (key, [10 ** (x / 10) for x in c])
        return self._eq_cache[p][1]

    def _comp(self, p, level):
        v = self.v
        if not v[p + "dyn/on"]:
            return 0.0
        thr = scale_for(p + "dyn/thr").to_eng(v[p + "dyn/thr"])
        return max(0.0, level - thr) * (1 - 1 / RATIOS[v[p + "dyn/ratio"]])

    def playing(self, n):
        t = (self.clock() - self.t0) % CYCLE
        when = BAND[n][4]
        if when == "talk":
            return 60 <= t < 95
        if when == "song":
            return 5 <= t < 55
        if when == "band":
            return t < 60 or (t < 95 and n in (10, 11))
        return False

    def frame(self):
        """Advance one 50 ms step; returns {meter id: values}."""
        v, rng = self.v, self.rng
        pre, raw = [], []
        self.power = []             # per channel: post-processing power per band, absolute
        music = any(self.playing(n) for n in range(4, 10))
        for n in range(16):
            p = "/ch/%02d/" % (n + 1)
            name, role, level, _, _ = BAND[n]
            self.env[n] = 0.8 * self.env[n] + 0.2 * rng.gauss(0, 7)
            talking = not ROLES[role].mic or math.sin(self.clock() * 2.1 + n) > -0.75  # pauses between phrases
            on = self.playing(n) and talking
            x = level + self.env[n] + (-8 if n in (10, 11) and not music else 0) if on else -75 + rng.random()
            if music and ROLES[role].mic and level > -90:
                x = 10 * math.log10(10 ** (x / 10) + 10 ** ((-50 + rng.gauss(0, 1)) / 10))  # drums in the mics
            raw.append(x)
            g = self._shape(p, 4, True)
            spec = [10 ** ((s + x) / 10) * k for s, k in zip(self.spec[n], g)]
            y = 10 * math.log10(sum(spec) + 1e-12)
            want = self._comp(p, y)
            self.gr[n] += (want - self.gr[n]) * (0.6 if want > self.gr[n] else 0.25)
            y += scale_for(p + "dyn/mgain").to_eng(v[p + "dyn/mgain"]) - self.gr[n]
            cut = 10 ** (-self.gr[n] / 10)
            self.power.append([z * cut for z in spec])
            pre.append(y if v[p + "mix/on"] else -128.0)

        buses = []
        for b in range(1, 7):
            total = 1e-12
            for n in range(16):
                p = "/ch/%02d/mix/" % (n + 1)
                lv = SEND.to_eng(v[p + "%02d/level" % b])
                if lv > OFF:
                    post = FADER.to_eng(v[p + "fader"]) if v[p + "%02d/tap" % b] == 4 else 0
                    total += 10 ** ((pre[n] + lv + post) / 10)
            for r in range(4):
                lv = SEND.to_eng(v["/rtn/%d/mix/%02d/level" % (r + 1, b)])
                if lv > OFF:
                    total += 10 ** ((self.verb[r] + lv) / 10)
            buses.append(10 * math.log10(total))
        fxin = []
        for r in range(4):
            total = 1e-12
            for n in range(16):
                p = "/ch/%02d/mix/%02d/" % (n + 1, 7 + r)
                lv = SEND.to_eng(v[p + "level"])
                if lv > OFF:
                    total += 10 ** ((pre[n] + lv) / 10)
            fxin.append(10 * math.log10(total))
            self.verb[r] = max(fxin[r] - 6, self.verb[r] - 2, -90)
        self.out = {"pre": pre, "raw": raw, "buses": buses}
        want = self._comp("/bus/5/", buses[4])
        self.bus_gr += (want - self.bus_gr) * 0.3
        makeup = scale_for("/bus/5/dyn/mgain").to_eng(v["/bus/5/dyn/mgain"])
        buses = [x + (makeup - self.bus_gr if i in (4, 5) else 0) for i, x in enumerate(buses)]
        self.out["stream"] = buses[4] + FADER.to_eng(v["/bus/5/mix/fader"])
        m1 = pre + [-128, -128] + [x for r in range(4) for x in (self.verb[r],) * 2] + buses + fxin + [-20] * 4
        m2 = raw + [-128] * 20
        m6 = [0] * 16 + [-x for x in self.gr] + [0, 0, 0, 0, -self.bus_gr, -self.bus_gr] + [0]
        return {1: m1, 2: m2, 4: self._rta(raw), 6: m6}

    def _rta(self, raw):
        src = self.v["/-stat/rta/source"]
        if src < 16:
            bins = [s + raw[src] for s in self.spec[src]]
        elif src in (25, 26):
            bins = [10 * math.log10(x + 1e-13) for x in self.bus_power(5)]
        else:
            bins = [-100.0] * 100
        return [max(-128, x + self.rng.gauss(0, 2)) for x in bins]

    def bus_power(self, bus):
        """Power per band of the dry mix on a bus."""
        total = [1e-13] * 100
        for n in range(16):
            lv = SEND.to_eng(self.v["/ch/%02d/mix/%02d/level" % (n + 1, bus)])
            if lv > OFF and self.v["/ch/%02d/mix/on" % (n + 1)]:
                k = 10 ** (lv / 10)
                total = [a + b * k for a, b in zip(total, self.power[n])]
        return total

    def stream_level(self):
        """What the stream receives right now, dB."""
        return self.out["stream"]

    def send_frame(self):
        now = self.clock()
        frame = self.frame()
        for (reply, m), until in list(self.subs.items()):
            if until > now and m in frame:
                reply(encode("/meters/%d" % m, encode_meters(frame[m])))


class FakeServer:
    """Runs a FakeXR18 on a real UDP port."""

    def __init__(self, port=0):
        self.fake = FakeXR18()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", port))
        self.sock.settimeout(0.01)
        self.port = self.sock.getsockname()[1]
        self._replies = {}
        self.running = True
        threading.Thread(target=self._loop, daemon=True).start()

    def _reply(self, peer):
        if peer not in self._replies:
            self._replies[peer] = lambda data: self.sock.sendto(data, peer)
        return self._replies[peer]

    def _loop(self):
        due = time.monotonic()
        while self.running:
            try:
                data, peer = self.sock.recvfrom(65535)
                self.fake.handle(data, self._reply(peer))
            except OSError:
                pass
            if time.monotonic() >= due:
                due = time.monotonic() + 0.05
                try:
                    self.fake.send_frame()
                except OSError:
                    pass
        self.sock.close()

    def close(self):
        self.running = False
