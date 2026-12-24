"""X AIR OSC protocol: message codec, parameter scales, and the network client."""
import math
import re
import socket
import struct
import threading
import time

PORT = 10024
OFF = -90.0  # dB value used for a fully closed fader


# ---------------------------------------------------------------- OSC codec
def _pad(b):
    return b + b"\0" * (4 - len(b) % 4)


def encode(address, *args):
    tags, body = ",", b""
    for a in args:
        if isinstance(a, bytes):
            tags += "b"
            body += struct.pack(">i", len(a)) + a + b"\0" * (-len(a) % 4)
        elif isinstance(a, str):
            tags += "s"
            body += _pad(a.encode("utf-8"))
        elif isinstance(a, int):
            tags += "i"
            body += struct.pack(">i", a)
        else:
            tags += "f"
            body += struct.pack(">f", a)
    return _pad(address.encode()) + (_pad(tags.encode()) + body if args else b"")


def decode(data):
    def string(pos):
        end = data.index(b"\0", pos)
        return data[pos:end].decode("utf-8", "replace"), end + 4 - end % 4

    address, pos = string(0)
    if pos >= len(data):
        return address, []
    tags, pos = string(pos)
    args = []
    for t in tags[1:]:
        if t == "s":
            v, pos = string(pos)
        elif t == "b":
            n = struct.unpack_from(">i", data, pos)[0]
            v = data[pos + 4:pos + 4 + n]
            pos += 4 + n + (-n % 4)
        elif t in "if":
            v = struct.unpack_from(">" + t, data, pos)[0]
            pos += 4
        else:
            raise ValueError("unsupported OSC type " + t)
        args.append(v)
    return address, args


def decode_meters(blob):
    """int32 LE count, then int16 LE values in 1/256 dB."""
    n = struct.unpack_from("<i", blob)[0]
    return [v / 256 for v in struct.unpack_from("<%dh" % n, blob, 4)]


def encode_meters(values):
    ints = [max(-32768, min(32767, round(v * 256))) for v in values]
    return struct.pack("<i%dh" % len(ints), len(ints), *ints)


# ------------------------------------------------------------------- scales
class Scale:
    """Maps engineering units to the 0..1 floats used on the wire, on the mixer's own step grid."""

    def __init__(self, kind, lo, hi, steps):
        self.kind, self.lo, self.hi, self.steps = kind, lo, hi, steps

    def to_float(self, v):
        if self.kind == "lin":
            f = (v - self.lo) / (self.hi - self.lo)
        elif self.kind == "log":
            f = math.log(v / self.lo) / math.log(self.hi / self.lo)
        elif v >= -10:
            f = (v + 30) / 40
        elif v >= -30:
            f = (v + 50) / 80
        elif v >= -60:
            f = (v + 70) / 160
        else:
            f = (v + 90) / 480
        f = min(1.0, max(0.0, f))
        return round(f * (self.steps - 1)) / (self.steps - 1)

    def to_eng(self, f):
        f = min(1.0, max(0.0, f))
        if self.kind == "lin":
            return self.lo + f * (self.hi - self.lo)
        if self.kind == "log":
            return self.lo * (self.hi / self.lo) ** f
        if f >= 0.5:
            return 40 * f - 30
        if f >= 0.25:
            return 80 * f - 50
        if f >= 0.0625:
            return 160 * f - 70
        return 480 * f - 90


FADER = Scale("fader", OFF, 10, 1024)
SEND = Scale("fader", OFF, 10, 161)
PAN = Scale("lin", -100, 100, 101)
_SCALES = [(re.compile(p + "$"), s) for p, s in [
    (r".*/preamp/hpf", Scale("log", 20, 400, 101)),
    (r".*/eq/\d/f", Scale("log", 20, 20000, 201)),
    (r".*/eq/\d/g", Scale("lin", -15, 15, 121)),
    (r".*/eq/\d/q", Scale("log", 10, 0.3, 72)),
    (r".*/dyn/thr", Scale("lin", -60, 0, 121)),
    (r".*/dyn/knee", Scale("lin", 0, 5, 6)),
    (r".*/dyn/mgain", Scale("lin", 0, 24, 49)),
    (r".*/dyn/mix", Scale("lin", 0, 100, 51)),
    (r".*/gate/thr", Scale("lin", -80, 0, 161)),
    (r".*/gate/range", Scale("lin", 3, 60, 58)),
    (r".*/(dyn|gate)/attack", Scale("lin", 0, 120, 121)),
    (r".*/(dyn|gate)/hold", Scale("log", 0.02, 2000, 101)),
    (r".*/(dyn|gate)/release", Scale("log", 5, 4000, 101)),
    (r".*/mix/\d\d/level", SEND),
    (r".*/mix/(\d\d/)?pan", PAN),
    (r".*/mix/fader|/dca/\d/fader", FADER),
]]
_scale_cache = {}


def scale_for(address):
    """The Scale of a float parameter, or None for ints, enums and strings."""
    if address not in _scale_cache:
        _scale_cache[address] = next((s for p, s in _SCALES if p.match(address)), None)
    return _scale_cache[address]


RATIOS = [1.1, 1.3, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0, 7.0, 10, 20, 100]
EQ_LCUT, EQ_LSHV, EQ_PEQ, EQ_VEQ, EQ_HSHV, EQ_HCUT = range(6)
TAP_PRE, TAP_POST = 3, 4
FX_HALL = 0  # the one reverb whose index is the same in every published firmware list
# HALL parameters in order: (kind, lo, hi, steps)
HALL = [Scale(*p) for p in [
    ("lin", 0, 200, 101), ("log", 0.2, 5, 51), ("lin", 2, 100, 50), ("log", 1000, 20000, 25),
    ("lin", 1, 30, 30), ("lin", -12, 12, 49), ("log", 10, 500, 51), ("log", 200, 20000, 51),
    ("log", 0.5, 2, 51), ("lin", 0, 50, 51), ("lin", 0, 250, 51), ("lin", 0, 100, 21)]]


# ------------------------------------------------------------------- client
def discover(timeout=1.5):
    """Broadcast /xinfo; returns [(ip, name, model, firmware)]."""
    found = {}
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.settimeout(0.2)
        end = time.monotonic() + timeout
        next_ping = 0
        while time.monotonic() < end:
            if time.monotonic() >= next_ping:
                next_ping = time.monotonic() + 0.5
                try:
                    s.sendto(encode("/xinfo"), ("255.255.255.255", PORT))
                except OSError:
                    pass
            try:
                data, peer = s.recvfrom(4096)
                addr, args = decode(data)
            except (OSError, ValueError, IndexError, struct.error):
                continue
            if addr == "/xinfo" and len(args) >= 4:
                found[peer[0]] = (peer[0], args[1], args[2], args[3])
    return list(found.values())


class Mixer:
    """State cache + reads/writes. `transport(bytes)` sends one packet; feed replies to `receive`."""

    def __init__(self, transport, clock=time.monotonic, sleep=time.sleep):
        self.transport, self.clock, self.sleep = transport, clock, sleep
        self.values = {}
        self.meters = {}          # id -> (time, values)
        self.rta = []             # [(time, 100 values)], drained by the engine
        self.last_seen = -1e9
        self.on_foreign_change = None
        self.mirrors = lambda address: ()   # addresses the console will change along with this one
        self._own = {}            # address -> [(time, value)] of recent writes, to recognise echoes
        self._next_renew = 0
        self.lock = threading.RLock()

    # -- traffic
    def receive(self, data):
        try:
            address, args = decode(data)
        except (ValueError, IndexError, struct.error):
            return
        now = self.clock()
        self.last_seen = now
        if address.startswith("/meters/"):
            if args and isinstance(args[0], bytes):
                try:
                    vals = decode_meters(args[0])
                except struct.error:
                    return
                with self.lock:
                    if address == "/meters/4":
                        self.rta = self.rta[-40:] + [(now, vals)]
                    else:
                        self.meters[int(address.rsplit("/", 1)[1])] = (now, vals)
            return
        if len(args) != 1:
            if address == "/xinfo":
                self.values[address] = args
            return
        with self.lock:
            old = self.values.get(address)
            self.values[address] = args[0]
            mine = any(now - t < 5 and same(v, args[0]) for t, v in self._own.get(address, ()))
        if old is not None and not mine and not same(old, args[0]) and self.on_foreign_change:
            self.on_foreign_change(address, args[0])

    def keepalive(self):
        """Subscriptions lapse after a few seconds; call this often."""
        now = self.clock()
        if now >= self._next_renew:
            self._next_renew = now + 3
            self.transport(encode("/xremote"))
            for m in (1, 2, 4, 6):
                self.transport(encode("/meters", "/meters/%d" % m))

    # -- parameters
    def raw(self, address, value):
        with self.lock:
            now = self.clock()
            for a in (address, *self.mirrors(address)):
                own = self._own.setdefault(a, [])
                own[:] = [e for e in own if now - e[0] < 5][-150:] + [(now, value)]
            self.values[address] = value
        self.transport(encode(address, value))

    def set(self, address, value):
        """Write in engineering units (dB, Hz, Q, ms); skips writes that would change nothing."""
        s = scale_for(address)
        wire = s.to_float(value) if s else value
        if not same(self.values.get(address), wire):
            self.raw(address, wire)

    def get(self, address, default=None):
        v = self.values.get(address)
        if v is None:
            return default
        s = scale_for(address)
        return s.to_eng(v) if s else v

    def fetch(self, addresses, tries=6):
        """Query many leaves; returns the ones that never answered."""
        missing = list(dict.fromkeys(addresses))
        with self.lock:
            for a in missing:
                self.values.pop(a, None)
        for _ in range(tries):
            for i, a in enumerate(missing):
                self.transport(encode(a))
                if i % 20 == 19:
                    self.sleep(0.01)
            for _ in range(15):
                missing = [a for a in missing if a not in self.values]
                if not missing:
                    return []
                self.sleep(0.02)
        return missing

    def set_verified(self, pairs, tries=4):
        """Write raw values and read them back; returns the addresses that did not stick."""
        todo = list(pairs)
        for _ in range(tries):
            for i, (a, v) in enumerate(todo):
                self.raw(a, v)
                if i % 20 == 19:
                    self.sleep(0.01)
            self.sleep(0.05)
            self.fetch([a for a, _ in todo])
            todo = [(a, v) for a, v in todo if not same(self.values.get(a), v)]
            if not todo:
                break
        return [a for a, _ in todo]


def same(a, b):
    if a is None or b is None:
        return False
    if isinstance(a, float) or isinstance(b, float):
        try:
            return abs(a - b) < 6e-4 or (a != a and b != b)  # NaN = unused FX parameter
        except TypeError:
            return False
    return a == b


class UdpLink:
    """Owns the socket. It must stay open while meters are streaming: closing it early makes the
    mixer see ICMP errors and ignore this computer for ~20 s."""

    def __init__(self, ip, port=PORT):
        self.addr = (ip, port)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.settimeout(0.3)
        self.mixer = Mixer(self._send)
        self.running = True
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _send(self, data):
        try:
            self.sock.sendto(data, self.addr)
        except OSError:
            pass  # network briefly gone; everything important is retried or re-sent

    def _loop(self):
        while self.running:
            try:
                data, peer = self.sock.recvfrom(65535)
            except OSError:
                if self.running:
                    time.sleep(0.01)
                continue
            if peer[0] == self.addr[0]:
                try:
                    self.mixer.receive(data)
                except Exception as e:  # one bad packet must never kill the link
                    print("ignored packet:", e)

    def hello(self, tries=5):
        for _ in range(tries):
            self._send(encode("/xinfo"))
            for _ in range(20):
                if "/xinfo" in self.mixer.values:
                    return self.mixer.values["/xinfo"]
                time.sleep(0.02)
        return None

    def close(self, linger=0):
        time.sleep(linger)
        self.running = False
        self.thread.join(1)
        self.sock.close()
