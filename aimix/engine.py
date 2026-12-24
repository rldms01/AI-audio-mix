"""The auto-mixer: listens through the mixer's meters, decides, and moves settings gradually.

House safety: never touches preamp gain, channel faders, mutes, monitor sends or Main LR.
Levels, reverb and mastering live on the stream bus only. Channel low cut / EQ / compressor / gate
are shared with the room on an XR18, so those moves are small, slow, limited and reversible.
"""
import json
import math
import os
import threading
import time
from collections import deque

from . import dsp
from .roles import MIX_CURVE, ROLES, guess_role
from .xair import (EQ_LCUT, EQ_PEQ, FX_HALL, HALL, OFF, RATIOS, TAP_POST, TAP_PRE, same, scale_for)

DEFAULTS = {
    "ip": "",
    "stream_bus": 5,              # first bus of the stereo pair that feeds the livestream
    "vocal_fx": 3, "room_fx": 4,  # FX slots used for stream-only reverb
    "usb": True,                  # also send the stream mix to USB 17/18 (1/2 in 2x2 mode)
    "shape_channels": True,       # EQ/compress channels (shared with the room); False = stream bus only
    "stream_level": -18.0,        # average stream level, dBFS
    "roles": {},                  # channel number (as text) -> role, overrides the name
    "hands_off": [],              # channels the AI must not touch at all
}
BUS_NAME = "AI Stream"
STEP = 0.4      # seconds between ramp steps for tone and dynamics
FRAME = 0.05    # seconds between meter frames
HEADROOM = 8    # sends are mixed this much lower and made up on the stream bus, so quiet mics have room to come up
MAX_SEND = 10


def load_config(path):
    cfg = json.loads(json.dumps(DEFAULTS))
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            cfg.update({k: v for k, v in json.load(f).items() if k in DEFAULTS})
    if cfg["stream_bus"] not in (1, 3, 5):
        raise SystemExit("settings.json: stream_bus must be 1, 3 or 5")
    if cfg["vocal_fx"] == cfg["room_fx"] or not {cfg["vocal_fx"], cfg["room_fx"]} <= {1, 2, 3, 4}:
        raise SystemExit("settings.json: vocal_fx and room_fx must be two different slots from 1 to 4")
    if not -30 <= cfg["stream_level"] <= -12:
        raise SystemExit("settings.json: stream_level must be between -30 and -12")
    return cfg


def save_json(path, data):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    os.replace(path + ".tmp", path)


class Ramps:
    """Moves parameters towards their targets a little at a time."""

    def __init__(self, mixer):
        self.mixer, self.targets = mixer, {}

    def to(self, address, target, rate):
        """rate is units per second (octaves per second for frequencies)."""
        self.targets[address] = (target, rate)

    def busy(self, addresses):
        return any(a in self.targets for a in addresses)

    def drop(self, prefix):
        for a in [a for a in self.targets if a.startswith(prefix)]:
            del self.targets[a]

    def tick(self, dt, pos):
        """`pos` keeps the exact position, finer than the mixer's own step grid."""
        for a, (target, rate) in list(self.targets.items()):
            s = scale_for(a)
            cur = pos.get(a)
            if cur is None or abs(s.to_float(cur) - self.mixer.values.get(a, -9)) > 1.5 / (s.steps - 1):
                cur = self.mixer.get(a, target)
            if s.kind == "log":
                d = math.log2(target / cur)
                nxt = target if abs(d) <= rate * dt else cur * 2 ** math.copysign(rate * dt, d)
            else:
                d = target - cur
                nxt = target if abs(d) <= rate * dt else cur + math.copysign(rate * dt, d)
            pos[a] = nxt
            self.mixer.set(a, nxt)
            if nxt == target:
                del self.targets[a]


class Strip:
    """One input channel, or a stereo-linked pair."""

    def __init__(self, n, members):
        self.n, self.members = n, members
        self.role_key = "other"
        self.named = True
        self.floor, self.loud = -60.0, -90.0
        self.level = None               # slow average while playing (after channel processing)
        self.quick = None               # fast average, for riding
        self.heard = 0.0                # seconds of playing measured
        self.active_until = self.recent_until = -1e9
        self.active = False
        self.in_peak, self.in_loud = -90.0, -90.0
        self.spec, self.spec_w = [0.0] * 100, 0.0
        self.eq_target, self.eq_stage, self.eq_at = None, 0, -1e9
        self.comp_state, self.comp_thr, self.comp_base, self.gr, self.gr_w = 0, 0, 0, 0.0, 0.0
        self.trim_at = -1e9
        self.gate_done = False
        self.open_gain = 0.0            # auto-mixer attenuation, dB
        self.send = None
        self.short = 0.0                # dB of level missing even with the send fully up
        self.held = {}                  # group -> True once a person has moved it
        self.eq_text = []

    @property
    def role(self):
        return ROLES[self.role_key]


class Engine:
    def __init__(self, mixer, config, data_dir="aimix-data"):
        self.mixer, self.cfg, self.data_dir = mixer, config, data_dir
        self.ramps, self.pos = Ramps(mixer), {}
        self.strips = []
        self.running = False
        self.backup = None
        self.backup_file = None
        self.lock = threading.RLock()
        self.log = deque(maxlen=60)
        self.message = ""
        self._foreign, self._burst = deque(), []
        mixer.on_foreign_change = lambda a, v: self._foreign.append((a, v))
        mixer.mirrors = self._mirrors
        self.last = self._last_meter = None
        self._next_step = self._next_slow = 0
        self.rta_src, self.rta_since, self.rta_turn = None, 0, 0
        self._reset_master()

    def _reset_master(self):
        self.bus_time = 0.0
        self.bus_level, self.bus_peak, self.bus_gr = None, -90.0, 0.0
        self.bus_spec, self.bus_w, self.bus_eq_at = [0.0] * 100, 0.0, -1e9
        self.bus_thr, self.master, self.verb = 0.0, 0.0, {}
        self.bus_comp_at = -1e9
        self.duck = 0.0
        self.bus_held, self.bus_target, self.bus_text = False, [], ""
        self.speaking = self.singing = self.playing = False

    # ------------------------------------------------------------ addresses
    @property
    def buses(self):
        b = self.cfg["stream_bus"]
        return (b, b + 1)

    @property
    def link_addr(self):
        return "/config/buslink/%d-%d" % self.buses

    def _usb_pair(self):
        return (1, 2) if self.mixer.values.get("/-prefs/usbifcmode") == 1 else (17, 18)

    def _managed(self):
        """Every address this program may ever write, in the order they are restored."""
        out = [self.link_addr, "/-stat/rta/source", "/-stat/rta/pos", "/-prefs/rta/det", "/-prefs/rta/decay"]
        for ch in range(1, 17):
            p = "/ch/%02d/" % ch
            out += [p + "preamp/hpon", p + "preamp/hpf", p + "eq/on"]
            out += [p + "eq/%d/%s" % (b, k) for b in range(1, 5) for k in ("type", "f", "g", "q")]
            out += [p + "dyn/" + k for k in ("on", "mode", "det", "thr", "ratio", "knee", "mgain", "attack", "hold",
                                             "release", "mix", "auto", "keysrc", "filter/on")]
            out += [p + "gate/" + k for k in ("on", "mode", "thr", "range", "attack", "hold", "release", "keysrc",
                                              "filter/on")]
            out += self._send_addrs(p)
            out += [p + "mix/%02d/%s" % (6 + s, k) for s in self._slots() for k in ("level", "tap")]
        for r in ("1", "2", "3", "4", "aux"):
            out += self._send_addrs("/rtn/%s/" % r)
        for s in self._slots():
            out += ["/rtn/%d/mix/%s" % (s, k) for k in ("lr", "on", "fader")]
            out += ["/fxsend/%d/mix/%s" % (s, k) for k in ("on", "fader")]
            out += ["/fx/%d/insert" % s, "/fx/%d/type" % s] + ["/fx/%d/par/%02d" % (s, i) for i in range(1, 17)]
        for b in self.buses:
            p = "/bus/%d/" % b
            out += [p + "config/name", p + "eq/on", p + "eq/mode"]
            out += [p + "eq/%d/%s" % (i, k) for i in range(1, 7) for k in ("type", "f", "g", "q")]
            out += [p + "dyn/" + k for k in ("on", "mode", "det", "thr", "ratio", "knee", "mgain", "attack", "hold",
                                             "release", "mix", "auto", "keysrc", "filter/on")]
            out += [p + "mix/on", p + "mix/fader", p + "mix/lr", p + "mix/pan"]
        for u in (1, 2, 17, 18):
            out += ["/routing/usb/%02d/src" % u, "/routing/usb/%02d/pos" % u]
        return out

    def _mirrors(self, address):
        """Stereo links make the console copy a write to the other half; those echoes are ours too."""
        part = address.split("/")
        found = [part]
        if part[1] == "ch":
            s = next((s for s in self.strips if int(part[2]) in s.members), None)
            if s and len(s.members) == 2:
                found += [part[:2] + ["%02d" % (sum(s.members) - int(part[2]))] + part[3:]]
        elif part[1] == "bus" and int(part[2]) in self.buses:
            found += [part[:2] + [str(sum(self.buses) - int(part[2]))] + part[3:]]
        if part[1] in ("ch", "rtn") and len(part) == 6 and part[4].isdigit() and int(part[4]) in self.buses:
            found += [q[:4] + ["%02d" % (sum(self.buses) - int(q[4]))] + q[5:] for q in found]
        return ["/".join(q) for q in found[1:]]

    def _send_addrs(self, p):
        a, b = self.buses
        return [p + "mix/%02d/%s" % (a, k) for k in ("level", "tap", "grpon", "pan")] + \
               [p + "mix/%02d/%s" % (b, k) for k in ("level", "tap", "grpon")]

    def _slots(self):
        return (self.cfg["vocal_fx"], self.cfg["room_fx"])

    def _readonly(self):
        out = ["/-prefs/usbifcmode"] + ["/dca/%d/on" % d for d in range(1, 5)]
        out += ["/config/chlink/%d-%d" % (c, c + 1) for c in range(1, 16, 2)]
        for ch in range(1, 17):
            p = "/ch/%02d/" % ch
            out += [p + "config/name", p + "config/insrc", p + "config/rtnsrc", p + "preamp/rtnsw", p + "mix/on",
                    p + "mix/fader", p + "grp/dca", p + "insert/on", p + "insert/sel"]
        for b in self.buses:
            out += ["/bus/%d/insert/on" % b, "/bus/%d/insert/sel" % b]
        return out

    # ------------------------------------------------------------ setup
    def say(self, text):
        self.log.appendleft((time.strftime("%H:%M:%S"), text))

    def scan(self):
        """Read the console. Returns an error string, or None."""
        missing = self.mixer.fetch(self._readonly() + self._managed())
        need = [a for a in missing if not a.startswith(("/fx/", "/-prefs", "/-stat", "/routing"))]
        if need:
            return "The mixer did not answer for %d settings (first: %s). Check the network connection " \
                   "and try again." % (len(need), need[0])
        self._build_strips()
        return None

    def _build_strips(self):
        old = {s.n: s for s in self.strips}
        self.strips = []
        ch = 1
        while ch <= 16:
            pair = ch % 2 and self.mixer.values.get("/config/chlink/%d-%d" % (ch, ch + 1)) == 1
            members = [ch, ch + 1] if pair else [ch]
            s = old.get(ch)
            if s is None or s.members != members:
                s = Strip(ch, members)
            self._assign_role(s)
            self.strips.append(s)
            ch += len(members)

    def name(self, s):
        return self.mixer.values.get("/ch/%02d/config/name" % s.n) or "Ch %d" % s.n

    def _assign_role(self, s):
        guess = guess_role(self.mixer.values.get("/ch/%02d/config/name" % s.n))
        chosen = self.cfg["roles"].get(str(s.n))
        s.named = bool(chosen or guess)
        key = chosen if chosen in ROLES else guess or "other"
        if key != s.role_key:
            s.role_key = key
            s.eq_stage, s.eq_at, s.eq_target, s.eq_text = 0, -1e9, None, []
            s.comp_state, s.gate_done = 0, False

    def conflicts(self):
        """Things already in use that starting would take over."""
        v, out = self.mixer.values, []
        if v.get("/bus/%d/config/name" % self.buses[0]) != BUS_NAME:
            users = [n for n in range(1, 17) for b in self.buses if v.get("/ch/%02d/mix/%02d/level" % (n, b), 0) > 0.06]
            if users:
                out.append("Bus %d/%d already carries sound from channel(s) %s. If a speaker, monitor or in-ear "
                           "system is plugged into Aux %d or %d, it would get the stream mix instead." %
                           (*self.buses, ", ".join(map(str, sorted(set(users)))), *self.buses))
            for s in self._slots():
                used = [n for n in range(1, 17) if v.get("/ch/%02d/mix/%02d/level" % (n, 6 + s), 0) > 0.06]
                if used or v.get("/fx/%d/insert" % s) == 1:
                    out.append("Effect slot %d is already in use. The AI would replace it with a "
                               "stream-only reverb." % s)
        return out

    def _inserted(self, base):
        return self.mixer.values.get(base + "insert/on") == 1 and self.mixer.values.get(base + "insert/sel", 0) > 0

    def start(self, force=False):
        """Returns {"ok"}, {"error"} or {"confirm": [...]}."""
        with self.lock:
            if self.running:
                return {"ok": True}
            err = self.scan()
            if err:
                return {"error": err}
            clash = self.conflicts()
            if clash and not force:
                return {"confirm": clash}
            plan = self._stream_plan()
            resume = self._already_set_up(plan)
            if self.backup is None and self.mixer.values.get("/bus/%d/config/name" % self.buses[0]) == BUS_NAME:
                self._reload_backup()
            if self.backup is None:
                self.backup = {a: self.mixer.values[a] for a in self._managed() if a in self.mixer.values}
                self.backup_file = os.path.join(self.data_dir, "backup-%s.json" % time.strftime("%Y%m%d-%H%M%S"))
                save_json(self.backup_file, {"mixer": self.mixer.values.get("/xinfo"),
                                             "values": list(self.backup.items())})
            self._reset_master()
            self.ramps.targets.clear()
            self.pos.clear()
            for s in self.strips:
                p = "/ch/%02d/" % s.n
                s.send, s.held, s.open_gain = None, {}, 0.0
                if s.comp_state != 3 or self.mixer.get(p + "dyn/on") != 1 or \
                        abs(self.mixer.get(p + "dyn/thr") - s.comp_thr) > 1:
                    s.comp_state = 0
                if self.mixer.get(p + "gate/on") != 1:
                    s.gate_done = False
                s.eq_target = None
                if resume and self.mixer.get(p + "mix/%02d/level" % self.buses[0]) > -40:
                    s.send = self.mixer.get(p + "mix/%02d/level" % self.buses[0])
            if resume:  # the stream is already running through us: carry on without a gap
                failed = []
                self.master = self.mixer.get("/bus/%d/mix/fader" % self.buses[0])
                self.bus_thr = self.mixer.get("/bus/%d/dyn/thr" % self.buses[0])
                self._start_measuring()
            else:
                failed = self._setup_stream(plan)
            if failed:
                self._write_back()
                return {"error": "The mixer refused %d setup changes (first: %s), so everything was put back."
                                 % (len(failed), failed[0])}
            self._foreign.clear()
            self._burst = []
            self.settle_until = self.mixer.clock() + 3
            self.running, self.message = True, ""
            self.last = None
            self.say("Auto mix started")
            return {"ok": True}

    def _already_set_up(self, plan):
        fixed = ("/tap", "/grpon", "/lr", "/config/name", "/src", "/pos", "/insert", "/keysrc")
        return self.mixer.values.get(self.link_addr) == 1 and \
            all(self.mixer.values.get("/bus/%d/mix/on" % b) == 1 for b in self.buses) and \
            all(self.mixer.values.get("/fx/%d/type" % s) == FX_HALL for s in self._slots()) and \
            all(same(self.mixer.values.get(a), v) for a, v in plan if a.endswith(fixed))

    def _reload_backup(self):
        """After a restart of this program, Undo must still lead back to the time before the AI."""
        try:
            files = sorted(f for f in os.listdir(self.data_dir) if f.startswith("backup-"))
            with open(os.path.join(self.data_dir, files[-1]), encoding="utf-8") as f:
                values = dict(json.load(f)["values"])
        except (OSError, IndexError, ValueError, KeyError):
            return
        if self.link_addr in values and all("/rtn/%d/mix/lr" % s in values for s in self._slots()):
            self.backup = values

    def _stream_plan(self):
        """Settings for the stereo stream bus, taps, stream-only reverbs and USB routing."""
        a, b = self.buses
        sv = lambda ad, x: (ad, scale_for(ad).to_float(x))
        w = []
        for s in self.strips:
            for ch in s.members:
                p = "/ch/%02d/mix/" % ch
                w += [(p + "%02d/tap" % x, TAP_PRE) for x in (a, b)]
                w += [(p + "%02d/grpon" % x, 0) for x in (a, b)]
                w += [(p + "%02d/level" % x, 0.0) for x in (a, b)]
                pan = (-100 if ch == s.members[0] else 100) if len(s.members) == 2 else s.role.pan
                w.append(sv(p + "%02d/pan" % a, pan))
                for slot in self._slots():
                    w += [(p + "%02d/tap" % (6 + slot), TAP_PRE), (p + "%02d/level" % (6 + slot), 0.0)]
        for r in ("1", "2", "3", "4", "aux"):
            p = "/rtn/%s/mix/" % r
            ours = r in map(str, self._slots())
            w += [(p + "%02d/tap" % x, TAP_POST) for x in (a, b)] + [(p + "%02d/grpon" % x, 0) for x in (a, b)]
            w += [sv(p + "%02d/level" % x, -10 if ours else OFF) for x in (a, b)]
            w.append(sv(p + "%02d/pan" % a, 0))
        for slot in self._slots():
            w += [("/rtn/%d/mix/lr" % slot, 0), ("/rtn/%d/mix/on" % slot, 1), sv("/rtn/%d/mix/fader" % slot, 0),
                  ("/fxsend/%d/mix/on" % slot, 1), sv("/fxsend/%d/mix/fader" % slot, 0), ("/fx/%d/insert" % slot, 0)]
        for x in (a, b):
            p = "/bus/%d/" % x
            w += [(p + "config/name", BUS_NAME), (p + "mix/lr", 0), sv(p + "mix/fader", 0),
                  (p + "eq/mode", 0), (p + "eq/on", 1),
                  (p + "eq/1/type", EQ_LCUT), sv(p + "eq/1/f", 35), sv(p + "eq/1/g", 0), sv(p + "eq/1/q", 0.7)]
            for i in range(2, 7):
                w += [(p + "eq/%d/type" % i, EQ_PEQ), sv(p + "eq/%d/f" % i, 100 * 3 ** (i - 2)),
                      sv(p + "eq/%d/g" % i, 0), sv(p + "eq/%d/q" % i, 1)]
            w += [(p + "dyn/mode", 0), (p + "dyn/det", 1), (p + "dyn/keysrc", 0), (p + "dyn/filter/on", 0),
                  (p + "dyn/auto", 0), sv(p + "dyn/thr", 0), (p + "dyn/ratio", RATIOS.index(2.5)),
                  sv(p + "dyn/knee", 3), sv(p + "dyn/mgain", HEADROOM), sv(p + "dyn/attack", 20), sv(p + "dyn/hold", 10),
                  sv(p + "dyn/release", 200), sv(p + "dyn/mix", 100), (p + "dyn/on", 1)]
        if self.cfg["usb"]:
            for u, x in zip(self._usb_pair(), (a, b)):
                w += [("/routing/usb/%02d/src" % u, 25 + x), ("/routing/usb/%02d/pos" % u, 10)]
        return w

    def _setup_stream(self, plan):
        m = self.mixer
        # Silence the bus while it is rebuilt, so nothing jumps.
        bad = m.set_verified([("/bus/%d/mix/on" % x, 0) for x in self.buses] + [(self.link_addr, 1)])
        bad += m.set_verified(plan)
        # Effect type first: the mixer reloads the parameters when it changes.
        bad += m.set_verified([("/fx/%d/type" % s, FX_HALL) for s in self._slots()])
        m.sleep(0.3)
        # pre-delay, decay, size, damping, diffusion, level, low cut, high cut, bass, spread, shape, mod
        looks = ((35, 1.5, 45, 6500, 25, 0, 220, 7500, 0.8, 25, 50, 30), (22, 2.0, 60, 5500, 25, 0, 200, 6500, 0.9, 30, 50, 30))
        fx = [("/fx/%d/par/%02d" % (slot, i + 1), HALL[i].to_float(x))
              for slot, look in zip(self._slots(), looks) for i, x in enumerate(look)]
        bad += m.set_verified(fx)
        self._start_measuring()
        bad += m.set_verified([("/bus/%d/mix/on" % x, 1) for x in self.buses])
        return bad

    def _start_measuring(self):
        """Clean spectrum readings: signal before EQ, average detector, fast decay. Not critical."""
        for ad, x in (("/-stat/rta/pos", 0), ("/-prefs/rta/det", 1), ("/-prefs/rta/decay", 0.0)):
            self.mixer.raw(ad, x)

    def pause(self):
        with self.lock:
            if self.running:
                self.running = False
                self.ramps.targets.clear()
                self._undo_measuring()
                self.say("Auto mix paused; the mix stays exactly as it is now")

    def _undo_measuring(self):
        for a in ("/-stat/rta/source", "/-stat/rta/pos", "/-prefs/rta/det", "/-prefs/rta/decay"):
            if self.backup and a in self.backup:
                self.mixer.raw(a, self.backup[a])

    def _write_back(self):
        """Put every managed setting back. Returns addresses that did not take."""
        values = {a: v for a, v in self.backup.items() if not (isinstance(v, float) and v != v)}
        link = self.link_addr
        slot_types = [(a, v) for a, v in values.items() if a.endswith("/type") and a.startswith("/fx/")]
        rest = [(a, v) for a, v in values.items() if a != link and (a, v) not in slot_types]
        self.mixer.set_verified([("/bus/%d/mix/on" % b, 0) for b in self.buses])
        self.mixer.set_verified([(link, values[link])])
        self.mixer.set_verified(slot_types)
        self.mixer.sleep(0.3)
        # Bus mutes last, so the old mix only opens once it is complete.
        mutes = [(a, v) for a, v in rest if a in ("/bus/%d/mix/on" % b for b in self.buses)]
        failed = self.mixer.set_verified([p for p in rest if p not in mutes])
        return [a for a in failed + self.mixer.set_verified(mutes) if not a.startswith("/-")]

    def undo(self):
        with self.lock:
            if self.backup is None:
                return {"error": "Nothing to undo yet."}
            self.running = False
            self.ramps.targets.clear()
            failed = self._write_back()
            if failed:
                return {"error": "%d settings could not be restored (first: %s). Check the connection and press "
                                 "Undo again." % (len(failed), failed[0])}
            self.backup = None
            for s in self.strips:
                s.eq_stage, s.eq_text, s.comp_state = 0, [], 0
            self.say("Everything is back to how it was before the AI started")
            return {"ok": True}

    def set_channel(self, n, role=None, hands_off=None):
        with self.lock:
            s = next((s for s in self.strips if s.n == n), None)
            if s is None:
                return {"error": "No such channel"}
            if role is not None:
                if role and role not in ROLES:
                    return {"error": "Unknown type"}
                self.cfg["roles"].pop(str(n), None)
                if role:
                    self.cfg["roles"][str(n)] = role
                self._assign_role(s)
                if self.running and len(s.members) == 1:
                    self.mixer.set("/ch/%02d/mix/%02d/pan" % (n, self.buses[0]), s.role.pan)
            if hands_off is not None:
                self.cfg["hands_off"] = sorted((set(self.cfg["hands_off"]) - {n}) | ({n} if hands_off else set()))
                for ch in s.members:
                    self.ramps.drop("/ch/%02d/" % ch)
                if not hands_off:
                    s.held = {}
                    s.eq_target, s.eq_at, s.comp_state = None, -1e9, 0
            return {"ok": True}

    # ------------------------------------------------------------ listening
    def tick(self):
        with self.lock:
            now = self.mixer.clock()
            self._handle_foreign()
            frame = self.mixer.meters.get(1)
            inputs, gr = self.mixer.meters.get(2), self.mixer.meters.get(6)
            if not frame or not inputs or now - frame[0] > 2:
                self.last = None  # no meters: freeze everything rather than guess
                self.mixer.rta.clear()
                return
            if frame[0] == self._last_meter:
                return
            self._last_meter = frame[0]
            dt = min(0.25, now - self.last) if self.last is not None else 0.05
            self.last = now
            self._listen(now, dt, frame[1], inputs[1], gr[1] if gr else [0] * 39)
            if not self.running:
                return
            self._spectrum(now)
            self._mix(now, dt)
            if now >= self._next_step:
                self._next_step = now + STEP
                if self.cfg["shape_channels"]:
                    for s in self.strips:
                        if s.role.send and s.n not in self.cfg["hands_off"]:
                            self._shape(s, now)
                self._master(now)
            self.ramps.tick(dt, self.pos)

    def _muted(self, s):
        v = self.mixer.values
        p = "/ch/%02d/" % s.n
        if v.get(p + "mix/on") == 0:
            return True
        dca = v.get(p + "grp/dca", 0)
        if any(dca >> i & 1 and v.get("/dca/%d/on" % (i + 1)) == 0 for i in range(4)):
            return True
        # Volunteers often pull a mic's fader down instead of muting it. Respect that for microphones.
        return s.role.mic and self.mixer.get(p + "mix/fader", 0) < -60

    def _input_slot(self, ch):
        v, p = self.mixer.values, "/ch/%02d/" % ch
        if v.get(p + "preamp/rtnsw") == 1:
            return 18 + v.get(p + "config/rtnsrc", 0)
        src = v.get(p + "config/insrc", ch - 1)
        return src if src < 18 else None

    def _listen(self, now, dt, pre, inputs, gr):
        for s in self.strips:
            x = max(pre[ch - 1] for ch in s.members)
            slots = [i for i in map(self._input_slot, s.members) if i is not None]
            raw = max((inputs[i] for i in slots), default=-128)
            red = abs(gr[16 + s.n - 1])
            s.in_peak = max(raw, s.in_peak - 0.5 * dt)
            # Track the noise floor (creeps up, drops fast) and the loudest usual level.
            s.floor = min(-52, max(-90, x if x < s.floor else s.floor + 0.1 * dt))
            s.loud = s.loud + (x - s.loud) * min(1, 4 * dt) if x > s.loud else max(-90, s.loud - 0.03 * dt)
            on = not self._muted(s) and x > max(s.floor + 10, s.loud - 16, -48)
            if on:
                s.active_until = now + 0.3
                s.recent_until = now + (2.5 if s.role.mic else 15)
                s.heard += dt
                s.level = self._avg(s.level, x, dt / min(20, s.heard + 0.3))
                s.quick = self._avg(s.quick, x, dt / min(2.5, s.heard + 0.3))
                s.in_loud = self._avg(s.in_loud if s.in_loud > -90 else None, raw, dt / min(20, s.heard + 0.3))
                s.gr += (red - s.gr) * dt / min(8, s.gr_w + 0.3)
                s.gr_w += dt
            s.active = now < s.active_until
        voices = [s for s in self.strips if s.role.speech]
        singers = [s for s in self.strips if s.role_key in ("lead", "bgv", "choir")]
        self.speaking = any(now < s.active_until + 1.2 for s in voices)
        self.singing = any(now < s.active_until + 1.5 for s in singers)
        self.playing = any(now < s.active_until + 3 for s in self.strips if s.role.band)
        b = max(pre[25 + x] for x in self.buses)
        if b > -50:
            self.bus_time += dt
            tau = min(25, self.bus_time + 0.3)
            self.bus_level = self._avg(self.bus_level, b, dt / tau)
            self.bus_gr += (max(abs(gr[31 + x]) for x in self.buses) - self.bus_gr) * dt / tau
        self.bus_peak = max(b, self.bus_peak - 3 * dt)

    @staticmethod
    def _avg(old, x, k):
        """Running average of power, in dB."""
        if old is None:
            return x
        k = min(1, k)
        return 10 * math.log10((1 - k) * 10 ** (old / 10) + k * 10 ** (x / 10))

    def _handle_foreign(self):
        """Someone moved a control in X AIR: from then on that control is theirs."""
        batch = []
        while self._foreign:
            batch.append(self._foreign.popleft())
        if any(a.endswith("/config/name") or a.startswith("/config/chlink") for a, _ in batch) and self.strips:
            self._build_strips()
        now = self.mixer.clock()
        if not self.running or now < self.settle_until:
            return
        mine = set()
        if batch:
            if not hasattr(self, "_managed_set"):
                self._managed_set = set(self._managed())
            mine = {a for a, _ in batch if a in self._managed_set and not a.startswith(("/-", "/routing"))}
        self._burst = [(t, a) for t, a in self._burst if now - t < 2] + [(now, a) for a in mine]
        if len(self._burst) > 25:
            self.running = False
            self.ramps.targets.clear()
            self.message = "A scene or snapshot was loaded, so the AI stepped back. Press Start to mix again."
            self.say(self.message)
            return
        for a in mine:
            part = a.split("/")
            if part[1] == "bus":
                if not self.bus_held:
                    self.bus_held = True
                    self.ramps.drop("/bus/")
                    self.say("Someone adjusted the stream bus by hand; the AI leaves the master alone now")
            elif part[1] == "ch":
                s = next((s for s in self.strips if int(part[2]) in s.members), None)
                sendnum = part[4] if part[3] == "mix" else None
                group = ("send" if int(sendnum) in self.buses else "verb") if sendnum else part[3]
                if s and group not in s.held:
                    s.held[group] = True
                    for ch in s.members:
                        base = "/ch/%02d/" % ch
                        if group == "send":
                            for b in self.buses:
                                self.ramps.drop(base + "mix/%02d/" % b)
                        elif group == "verb":
                            for f in self._slots():
                                self.ramps.drop(base + "mix/%02d/" % (6 + f))
                        else:
                            self.ramps.drop(base + group)
                    self.say("%s: someone changed the %s by hand; the AI leaves it alone now" % (
                        self.name(s), {"send": "stream level", "verb": "reverb", "dyn": "compressor",
                                       "preamp": "low cut", "eq": "EQ"}.get(group, group)))

    # ------------------------------------------------------------ spectrum analyser
    def _spectrum(self, now):
        """The mixer has one analyser: share it between the channels that are playing."""
        frames, self.mixer.rta = self.mixer.rta, []
        src = self.mixer.values.get("/-stat/rta/source")
        if self.rta_src is not None and src == self.rta_src:
            strip = next((s for s in self.strips if s.n - 1 == src), None)
            for t, bins in frames:
                if t - self.rta_since < 0.25 or len(bins) != 100 or max(bins) < -75:
                    continue
                if strip and strip.active:
                    strip.spec_w = min(60, strip.spec_w + FRAME)
                    k = FRAME / strip.spec_w
                    strip.spec = [o + (n - o) * k for o, n in zip(strip.spec, bins)]
                elif src == 20 + self.buses[0] and self.playing:
                    self.bus_w = min(40, self.bus_w + FRAME)
                    k = FRAME / self.bus_w
                    self.bus_spec = [o + (n - o) * k for o, n in zip(self.bus_spec, bins)]
        lost = strip_idle = False
        if self.rta_src is not None:
            lost = src != self.rta_src
            cur = next((s for s in self.strips if s.n - 1 == self.rta_src), None)
            strip_idle = cur is not None and now > cur.active_until + 0.5
        if self.rta_src is None or lost or now - self.rta_since > 1.6 or (strip_idle and now - self.rta_since > 0.8):
            self.rta_turn += 1
            want = [s for s in self.strips if s.active and s.role.curve]
            turn = lambda s: s.spec_w * (0.4 if s.role.mic else 1)  # voices matter most
            if want and self.rta_turn % 6:
                pick = min(want, key=turn).n - 1
                if pick == self.rta_src and len(want) > 1:
                    pick = min((s for s in want if s.n - 1 != pick), key=turn).n - 1
            else:
                pick = 20 + self.buses[0]
            if pick != self.rta_src or lost:
                self.mixer.raw("/-stat/rta/source", pick)
                self.rta_since = now
            else:
                self.rta_since = now - 0.25
            self.rta_src = pick

    # ------------------------------------------------------------ channel tone and dynamics
    def _each(self, s, part):
        return ["/ch/%02d/%s" % (ch, part) for ch in s.members]

    def _shape(self, s, now):
        if s.heard < 1.5 or self._muted(s):
            return
        if "preamp" not in s.held:
            self._low_cut(s)
        if "eq" not in s.held:
            self._eq(s, now)
        if "dyn" not in s.held and s.heard > 4:
            self._comp(s, now)
        if "gate" not in s.held and s.role.gate and not s.gate_done and s.heard > 12 and s.in_loud > -45:
            self._gate(s)

    def _low_cut(self, s):
        want = s.role.hpf
        if not want:
            return
        for a, on in zip(self._each(s, "preamp/hpf"), self._each(s, "preamp/hpon")):
            if self.mixer.values.get(on) != 1:
                self.pos[a] = 20
                self.mixer.set(a, 20)
                self.mixer.set(on, 1)
            if abs(math.log2(self.mixer.get(a) / want)) > 0.05:
                self.ramps.to(a, want, 0.5)

    def _eq(self, s, now):
        r = s.role
        due = (2.5, 6, 15)
        need = due[s.eq_stage] if s.eq_stage < 3 else 20
        if r.curve and s.spec_w >= need and (s.eq_stage < 3 or now - s.eq_at > 45):
            confidence = (0.6, 0.85, 1)[min(2, s.eq_stage)]
            bands = dsp.design_eq(s.spec, r.curve, max(60 if r.mic else 30, r.hpf * 1.3), r.hi,
                                  r.strength * confidence, 6 * confidence, r.max_boost, notch=r.mic)
            s.eq_stage, s.eq_at = min(3, s.eq_stage + 1), now
            old = s.eq_target or []
            change = max(abs(a - b) for a, b in zip(dsp.curve([(EQ_PEQ, *b) for b in bands]),
                                                    dsp.curve([(EQ_PEQ, *b) for b in old if b[1]])))
            if s.eq_target is None or change > 1.2:
                s.eq_target = bands + [(None, 0, 1)] * (4 - len(bands))
                s.eq_text = dsp.explain(bands)
                if bands:
                    self.say("%s: %s" % (self.name(s), ", ".join(s.eq_text)))
        if s.eq_target is None:
            return
        for ch in s.members:
            p = "/ch/%02d/eq/" % ch
            if self.mixer.values.get(p + "on") != 1:
                for i in range(1, 5):
                    self.mixer.set(p + "%d/type" % i, EQ_PEQ)
                    self.mixer.set(p + "%d/g" % i, 0.0)
                    self.pos.pop(p + "%d/g" % i, None)
                self.mixer.set(p + "on", 1)
            for i, (f, g, q) in enumerate(s.eq_target, 1):
                self._move_band(p + "%d/" % i, f, g, q)

    def _move_band(self, p, f, g, q):
        """Fade a band out before re-tuning it, so the change is not heard as a sweep."""
        m = self.mixer
        tuned = f is None or (m.values.get(p + "type") == EQ_PEQ and
                              same(m.values.get(p + "f"), scale_for(p + "f").to_float(f)) and
                              same(m.values.get(p + "q"), scale_for(p + "q").to_float(q)))
        if m.values.get(p + "type") in (EQ_LCUT, 5):  # cut filters have no gain to fade
            m.set(p + "g", 0.0)
            m.set(p + "type", EQ_PEQ)
        if not tuned:
            if abs(m.get(p + "g")) > 0.1:
                self.ramps.to(p + "g", 0.0, 1.5)
                return
            m.set(p + "type", EQ_PEQ)
            m.set(p + "f", f)
            m.set(p + "q", q)
        self.ramps.to(p + "g", g, 0.75)

    def _comp(self, s, now):
        r = s.role
        thr = self._each(s, "dyn/thr")
        if not r.comp:
            return
        ratio, attack, release, goal = r.comp
        if s.comp_state == 0:  # open an existing compressor fully before changing its character
            on = [self.mixer.values.get(a) == 1 for a in self._each(s, "dyn/on")]
            if any(on) and any(self.mixer.get(a) < -0.5 for a in thr):
                for a in thr:
                    self.ramps.to(a, 0.0, 4)
                for a in self._each(s, "dyn/mgain"):
                    self.ramps.to(a, 0.0, 1)
                s.comp_state = 1
                return
            s.comp_state = 1
        if s.comp_state == 1:
            if self.ramps.busy(thr + self._each(s, "dyn/mgain")):
                return
            for part, v in (("mode", 0), ("det", 1), ("keysrc", 0), ("filter/on", 0), ("auto", 0), ("thr", 0.0),
                            ("ratio", RATIOS.index(ratio)), ("knee", 3), ("mgain", 0.0), ("attack", attack),
                            ("hold", 10), ("release", release), ("mix", 100), ("on", 1)):
                for a in self._each(s, "dyn/" + part):
                    self.mixer.set(a, v)
            s.comp_state, s.gr, s.gr_w, s.trim_at = 2, 0.0, 0.0, now
            s.level = s.quick  # processing changes the level; relearn from here
            return
        if s.comp_state == 2:
            if now - s.trim_at < 3 or s.level is None:
                return
            s.comp_base = max(-45, min(-5, s.level - goal / (1 - 1 / ratio)))
            s.comp_thr, s.comp_state, s.trim_at, s.gr_w = s.comp_base, 3, now, 0.0
            for a in thr:
                self.ramps.to(a, s.comp_thr, 1.5)
            return
        if not self.ramps.busy(thr) and s.gr_w > 10 and now - s.trim_at > 10 and abs(s.gr - goal) > 1:
            move = max(-1.0, min(1.0, (s.gr - goal) * 0.5))
            new = max(s.comp_base - 8, min(s.comp_base + 8, s.comp_thr + move))
            s.trim_at = now
            if new != s.comp_thr:
                s.comp_thr = new
                for a in thr:
                    self.ramps.to(a, new, 0.5)

    def _gate(self, s):
        """Drums only: a partial gate that lowers bleed between hits, never a hard chop."""
        depth, hold, release = s.role.gate
        s.gate_done = True
        for part, v in (("mode", 3), ("keysrc", 0), ("filter/on", 0), ("range", 3), ("attack", 1), ("hold", hold),
                        ("release", release), ("thr", max(-60, s.in_loud - 14)), ("on", 1)):
            for a in self._each(s, "gate/" + part):
                self.mixer.set(a, v)
        for a in self._each(s, "gate/range"):
            self.ramps.to(a, depth, 1)

    # ------------------------------------------------------------ the stream mix
    def _mix(self, now, dt):
        crowd = {}
        for s in self.strips:
            if now < s.recent_until:
                crowd[s.role_key] = crowd.get(s.role_key, 0) + 1
        # Speech over music: slide the band under the voice.
        goal = -7.0 if self.speaking and not self.singing else 0.0
        self.duck += max(-6 * dt, min(2 * dt, goal - self.duck))
        for s in self.strips:
            r = s.role
            if "send" in s.held and "verb" in s.held:
                continue
            if not r.send or self._muted(s):
                want, rate = OFF, 80
                s.send = None
            else:
                want = self._send_target(s, crowd.get(s.role_key, 1))
                if s.send is None:
                    s.send = want
                # Slow for ordinary riding, quicker while still learning this channel's level.
                pace = (1.0 if s.heard > 15 else 5.0) * dt
                s.send += max(-pace, min(pace, want - s.send))
                # Unused inputs only add noise and spill: keep them low until something plays.
                goal_open = 0.0 if now < s.recent_until or s.role_key == "ambience" else -10.0
                step = 80 * dt if goal_open > s.open_gain else 5 * dt
                s.open_gain += max(-step, min(step, goal_open - s.open_gain))
                want, rate = s.send + s.open_gain + (self.duck if r.band else 0), 90
            if "send" not in s.held:
                self._level(s, self.buses, want, rate)
            if "verb" not in s.held:
                for slot, amount in zip(self._slots(), (r.vocal_verb, r.room_verb)):
                    self._level(s, (6 + slot,), OFF if amount is None else max(OFF, want + amount), rate)

    def _level(self, s, sends, want, rate):
        for ch in s.members:
            for x in sends:
                a = "/ch/%02d/mix/%02d/level" % (ch, x)
                # Ignore tiny moves so the mixer is not flooded with messages.
                if abs(self.mixer.get(a, OFF) - want) > 0.4 or want <= OFF:
                    self.mixer.set(a, want)

    def _send_target(self, s, count):
        r = s.role
        aim = r.level - HEADROOM - 2 * math.log2(count)
        if s.level is None:
            return max(-20, min(0, aim + 24))  # not heard yet: assume a normal, healthy level
        ride = 0.0
        if r.mic and s.quick is not None:
            ride = max(-4, min(4, 0.6 * (s.level - s.quick)))
        s.short = aim - s.level - MAX_SEND
        return max(-30, min(MAX_SEND, aim - s.level + ride))

    # ------------------------------------------------------------ stream bus mastering and reverb
    def _master(self, now):
        a = self.buses[0]
        # Reverb: aim for a set wetness below the voices, and pull it back for talking.
        frame = self.mixer.meters[1][1]
        for slot, goal in zip(self._slots(), (-44.0, -47.0)):
            st = self.verb.setdefault(slot, {"trim": -10.0, "wet": None, "dry": 0.0})
            wet = max(frame[16 + 2 * slot], frame[17 + 2 * slot])
            if self.singing and self.playing and wet > -60:
                st["wet"] = self._avg(st["wet"], wet, STEP / 10)
                err = goal - (st["wet"] + st["trim"])
                st["trim"] = max(-30, min(6, st["trim"] + max(-0.3, min(0.3, err))))
            talk = (self.speaking and not self.singing) or (self.singing and not self.playing)
            st["dry"] += max(-2.0, min(0.8, (-14.0 if talk else 0.0) - st["dry"]))
            for b in self.buses:
                self.ramps.to("/rtn/%d/mix/%02d/level" % (slot, b), st["trim"] + st["dry"], 12)
        if self.bus_held or self.bus_level is None or self.bus_level < -45:
            return
        # Glue compression.
        if now - self.bus_comp_at > 10 and self.bus_time > 5:
            self.bus_comp_at = now
            if self.bus_thr == 0:
                self.bus_thr = max(-38, min(-12, self.bus_level - self.mixer.get("/bus/%d/dyn/mgain" % a, 0) - 3))
            elif abs(self.bus_gr - 2.5) > 1:
                self.bus_thr = max(-38, min(-12, self.bus_thr + math.copysign(0.5, self.bus_gr - 2.5)))
            for b in self.buses:
                self.ramps.to("/bus/%d/dyn/thr" % b, self.bus_thr, 1)
        # Overall stream loudness: the channels are already levelled, so this only drifts slowly,
        # with a fast pull-down if peaks get close to clipping.
        out = self.bus_level + self.master
        if self.bus_peak + self.master > -3:
            self.master -= 1.0
        elif abs(self.cfg["stream_level"] - out) > 0.7 and (out > self.cfg["stream_level"] or self.bus_peak + self.master < -5):
            self.master += math.copysign(0.2 if self.bus_time < 30 else 0.04, self.cfg["stream_level"] - out)
        self.master = max(-15, min(9, self.master))
        for b in self.buses:
            self.ramps.to("/bus/%d/mix/fader" % b, self.master, 3)
        # Gentle finishing EQ, from what the finished mix really sounds like.
        if self.bus_w > 15 and now - self.bus_eq_at > 60:
            self.bus_eq_at = now
            bands = dsp.design_eq(self.bus_spec, MIX_CURVE, 45, 13000, 0.4, 3, 2)
            self.bus_target = bands + [(None, 0, 1)] * (4 - len(bands))
            text = ", ".join(dsp.explain(bands))
            if text and text != self.bus_text:
                self.say("Stream mix: " + text)
            self.bus_text = text
        for i, (f, g, q) in enumerate(self.bus_target, 2):
            for b in self.buses:
                self._move_band("/bus/%d/eq/%d/" % (b, i), f, g, q)

    # ------------------------------------------------------------ status for the screen
    def advice(self, s):
        if not s.role.send:
            return ""
        if s.in_peak > -3:
            return "Input is overloading. Turn this channel's GAIN down about %d dB." % math.ceil(s.in_peak + 10)
        if s.heard > 10 and s.short > 2 and s.role_key != "ambience":
            return "Very quiet at the input. Turn this channel's GAIN up about %d dB (watch for feedback)." % min(
                15, math.ceil(s.short + 3))
        if not s.named and s.heard > 5:
            return "What is this? Choose a type so the AI can mix it properly."
        return ""

    def status(self):
        with self.lock:
            now = self.mixer.clock()
            info = self.mixer.values.get("/xinfo") or ["", "", "", ""]
            online = now - self.mixer.last_seen < 3
            frame = self.mixer.meters.get(1)
            rows = []
            for s in self.strips:
                sends = self.mixer.get("/ch/%02d/mix/%02d/level" % (s.n, self.buses[0]), OFF)
                rows.append({
                    "n": s.n, "pair": len(s.members) == 2, "name": self.name(s), "role": s.role_key,
                    "named": s.named, "heard": s.heard > 1.5, "muted": self._muted(s), "active": s.active,
                    "level": round(frame[1][s.n - 1], 1) if frame else -90,
                    "send": round(sends, 1), "eq": s.eq_text, "gr": round(s.gr, 1) if s.comp_state == 3 else 0,
                    "hands_off": s.n in self.cfg["hands_off"], "held": sorted(s.held),
                    "progress": min(1, s.spec_w / 20) if s.role.curve else 1, "advice": self.advice(s)})
            return {"online": online, "mixer": info[1], "model": info[2], "running": self.running,
                    "can_undo": self.backup is not None, "message": self.message,
                    "speaking": self.speaking, "singing": self.singing, "playing": self.playing,
                    "out": round(self.bus_level + self.master, 1) if self.bus_level is not None else None,
                    "bus": list(self.buses), "usb": list(self._usb_pair()) if self.cfg["usb"] else None,
                    "shape_channels": self.cfg["shape_channels"], "strips": rows, "log": list(self.log)}


def restore_file(mixer, path):
    """Write a saved backup file to the mixer. Returns the addresses that failed."""
    with open(path, encoding="utf-8") as f:
        values = dict(json.load(f)["values"])
    link = next(a for a in values if a.startswith("/config/buslink/"))
    e = Engine(mixer, {**DEFAULTS, "stream_bus": int(link.split("/")[-1].split("-")[0])})
    e.backup = values
    return e._write_back()
