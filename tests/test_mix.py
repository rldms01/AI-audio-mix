import math
import os
import random
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from aimix import dsp, xair
from aimix.engine import DEFAULTS, HEADROOM, Engine, restore_file
from aimix.fake import BAND, FakeServer, FakeXR18
from aimix.roles import ROLES, guess_role


class Rig:
    """Engine + fake mixer on a virtual clock, so minutes of 'service' run in seconds."""

    def __init__(self, drop=0.0, **cfg):
        self.now = 1000.0
        self.fake = FakeXR18(clock=lambda: self.now)
        rng = random.Random(3)
        up = lambda d: None if rng.random() < drop else self.fake.handle(d, self.down)
        self.down = lambda d: None if rng.random() < drop else self.mixer.receive(d)
        self.mixer = xair.Mixer(up, clock=lambda: self.now, sleep=self.sleep)
        self.dir = tempfile.mkdtemp()
        self.cfg = {**DEFAULTS, "roles": {}, "hands_off": [], **cfg}
        self.engine = Engine(self.mixer, self.cfg, self.dir)

    def sleep(self, s):
        self.now += s

    def run(self, seconds, each=None):
        for i in range(int(seconds / 0.05)):
            self.now += 0.05
            self.mixer.keepalive()
            self.fake.send_frame()
            self.engine.tick()
            if each:
                each(i)

    def db(self, a):
        return xair.scale_for(a).to_eng(self.fake.v[a])


def snapshot(fake):
    return dict(fake.v)


def differences(a, b):
    return [k for k in a if not xair.same(a[k], b[k])]


class Protocol(unittest.TestCase):
    def test_roundtrip(self):
        msg = xair.encode("/ch/01/x", 1, 0.5, "hey", b"abc")
        self.assertEqual(xair.decode(msg), ("/ch/01/x", [1, 0.5, "hey", b"abc"]))
        self.assertEqual(xair.encode("/xinfo"), b"/xinfo\0\0")
        self.assertEqual(len(msg) % 4, 0)

    def test_scales_match_the_console(self):
        cases = [("/ch/01/mix/fader", 0.7498, 0), ("/ch/01/eq/1/f", 0.5, 632.5), ("/ch/01/eq/1/g", 0.6, 3),
                 ("/ch/01/eq/1/q", 0, 10), ("/ch/01/eq/1/q", 1, 0.3), ("/ch/01/dyn/thr", 0.5, -30),
                 ("/ch/01/dyn/release", 0.51, 151.4), ("/ch/01/mix/05/level", 0.5, -10), ("/ch/01/mix/05/level", 0.25, -30)]
        for a, f, eng in cases:
            s = xair.scale_for(a)
            self.assertAlmostEqual(s.to_eng(f), eng, delta=abs(eng) * 0.01 + 0.02, msg=a)
            self.assertAlmostEqual(s.to_float(eng), f, delta=0.004, msg=a)
        for s in (xair.FADER, xair.SEND):
            for i in range(s.steps):
                f = i / (s.steps - 1)
                self.assertAlmostEqual(s.to_float(s.to_eng(f)), f, places=6)

    def test_meters(self):
        self.assertEqual(xair.decode_meters(xair.encode_meters([-10.5, -128])), [-10.5, -128])

    def test_garbage_is_ignored(self):
        m = xair.Mixer(lambda d: None)
        for junk in (b"", b"x", b"/a\0\0,f\0\0", b"\xff" * 9, b"/meters/1\0\0\0,b\0\0\0\0\0\x02ab\0\0"):
            m.receive(junk)


class Tone(unittest.TestCase):
    def test_filter_shapes(self):
        self.assertAlmostEqual(dsp.band_gain(2, 1000, 6, 1, 1000), 6, places=6)
        self.assertAlmostEqual(dsp.band_gain(1, 1000, 6, 1, 20), 6, places=1)
        self.assertAlmostEqual(dsp.band_gain(1, 1000, 6, 1, 20000), 0, places=1)
        self.assertAlmostEqual(dsp.band_gain(4, 1000, -6, 1, 20000), -6, places=1)

    def test_good_sound_is_left_alone(self):
        for key, r in ROLES.items():
            if r.curve:
                self.assertEqual(dsp.design_eq(r.curve, r.curve, max(30, r.hpf), r.hi, 0.6, 6, 3, notch=r.mic), [], key)

    def test_mud_is_cut_and_ring_is_notched(self):
        r = ROLES["lead"]
        mud = [t + dsp.band_gain(2, 300, 9, 1, f) for t, f in zip(r.curve, dsp.FREQS)]
        bands = dsp.design_eq(mud, r.curve, 140, 13000, 0.6, 6, 2)
        self.assertTrue(any(200 < f < 450 and g < -2 for f, g, q in bands), bands)
        ring = [t + dsp.band_gain(2, 2500, 12, 8, f) for t, f in zip(r.curve, dsp.FREQS)]
        bands = dsp.design_eq(ring, r.curve, 140, 13000, 0.6, 6, 2, notch=True)
        self.assertTrue(any(2200 < f < 2800 and g < -3 and q == 5 for f, g, q in bands), bands)

    def test_limits_hold_for_any_input(self):
        rng = random.Random(0)
        for _ in range(60):
            r = rng.choice([r for r in ROLES.values() if r.curve])
            spec = [rng.uniform(-90, -10) if rng.random() < .3 else t - 40 + rng.gauss(0, 9) for t in r.curve]
            bands = dsp.design_eq(spec, r.curve, max(30, r.hpf * 1.3), r.hi, r.strength, 6, r.max_boost, r.mic)
            self.assertLessEqual(len(bands), 4)
            self.assertTrue(all(-6 <= g <= r.max_boost and 20 <= f <= 20000 for f, g, q in bands), bands)
            self.assertLessEqual(max(dsp.curve([(2, *b) for b in bands])), r.max_boost + 0.8)

    def test_names(self):
        for name, role in {"Pastor John": "speech", "Lead Vox": "lead", "BGV 2": "bgv", "Kick": "kick", "OH L": "overhead",
                           "Bass": "bass", "Bass Drum": "kick", "Ac Gtr": "acoustic", "E Gtr": "electric", "EG 1": "electric",
                           "Piano": "keys", "Click": "off", "Talkback": "off", "Vox 1": "lead", "Drums": "overhead",
                           "Video PC": "playback", "Violin": "strings", "Lapel": "speech", "Choir L": "choir", "Tom 1": "tom",
                           "Hi Hat": "hihat", "Lead Guitar": "electric", "Guitar": "acoustic", "Wireless 2": "speech",
                           "Drum Room": "ambience", "Worship Leader": "lead", "Ch 07": None, "": None, "Zzz": "other"}.items():
            self.assertEqual(guess_role(name), role, name)


class Service(unittest.TestCase):
    """A four-minute pretend service: songs, then preaching, then songs."""

    @classmethod
    def setUpClass(cls):
        cls.rig = r = Rig()
        cls.before = snapshot(r.fake)
        r.run(1)
        r.fake.writes.clear()
        assert r.engine.start() == {"ok": True}
        cls.jumps, last = [], {}
        cls.levels = {"song": [], "talk": []}
        cls.balance = {}

        def watch(i):
            for a, v in r.fake.v.items():
                if "/eq/" in a and a.endswith("/g") or a.endswith("dyn/thr"):
                    if a in last and abs(v - last[a]) * (30 if a.endswith("g") else 60) > 2:
                        cls.jumps.append((a, last[a], v))
                    last[a] = v
            t = (r.now - r.fake.t0)
            if t > 140:
                part = t % 100
                if 15 < part < 53:
                    cls.levels["song"].append(r.fake.stream_level())
                elif 65 < part < 93:
                    cls.levels["talk"].append(r.fake.stream_level())
                for n in range(16):
                    if r.fake.playing(n) and r.fake.out["raw"][n] > -45 and (15 < part < 53 or 65 < part < 93):
                        lv = r.fake.out["pre"][n] + r.db("/ch/%02d/mix/05/level" % (n + 1))
                        cls.balance.setdefault((n, part > 60), []).append(lv)

        r.run(300, watch)

    def avg(self, x):
        return 10 * math.log10(sum(10 ** (v / 10) for v in x) / len(x))

    def test_house_is_protected(self):
        for a, _ in self.rig.fake.writes:
            self.assertFalse(a.startswith(("/lr", "/headamp", "/dca", "/main", "/config/chlink", "/routing/aux",
                                           "/bus/1", "/bus/2", "/bus/3", "/bus/4", "/-snap")), a)
            if a.startswith("/ch/"):
                self.assertNotRegex(a, r"mix/(on|fader|lr|pan)$|mix/0[1-4]/|mix/0[78]/")

    def test_changes_are_gradual(self):
        self.assertEqual(self.jumps, [])

    def test_no_extra_gain_in_the_room(self):
        for n in range(1, 17):
            self.assertEqual(self.rig.db("/ch/%02d/dyn/mgain" % n), 0)
            for i in range(1, 5):
                g = self.rig.db("/ch/%02d/eq/%d/g" % (n, i))
                self.assertTrue(-6.01 <= g <= 3.01)

    def test_tone_improves(self):
        fake = self.rig.fake
        for n, (name, role, _, faults, when) in enumerate(BAND):
            r = ROLES[role]
            if not faults or when == "never":
                continue
            lo = max(60 if r.mic else 30, r.hpf * 1.3)
            power = fake._shape("/ch/%02d/" % (n + 1), 4, True)
            after = [s + 10 * math.log10(k) for s, k in zip(fake.spec[n], power)]
            size = lambda spec: math.sqrt(sum(e * e for e in dsp.tone_error(spec, r.curve, lo, r.hi)) / 100)
            before = size(fake.spec[n])
            self.assertLess(size(after), before * 0.85 if before > 2 else 2, name)  # already good: stay good

    def test_balance(self):
        for (n, talk), x in self.balance.items():
            role = BAND[n][1]
            if BAND[n][0] in ("Click", "Keys R"):  # Keys R is the other half of a pair levelled together
                continue
            want = ROLES[role].level - HEADROOM - (7 if talk and ROLES[role].band else 0)
            if role == "bgv":
                want -= 2
            s = next((s for s in self.rig.engine.strips if n + 1 in s.members))
            if s.short > 2:  # preamp too low to reach the level: the AI must ask for gain, not touch it
                self.assertIn("GAIN up", self.rig.engine.advice(s))
                want -= s.short
            self.assertAlmostEqual(self.avg(x), want, delta=3.5, msg=BAND[n][0])

    def test_loudness_is_steady(self):
        song, talk = self.avg(self.levels["song"]), self.avg(self.levels["talk"])
        self.assertAlmostEqual(song, -18, delta=2.5)
        self.assertLess(abs(song - talk), 4)
        self.assertLess(max(self.levels["song"] + self.levels["talk"]), -1)

    def test_compressors_work_moderately(self):
        for s in self.rig.engine.strips:
            if s.role.comp and s.heard > 40:
                self.assertAlmostEqual(s.gr, s.role.comp[3], delta=2.5, msg=self.rig.engine.name(s))

    def test_click_stays_out(self):
        self.assertEqual(self.rig.fake.v["/ch/13/mix/05/level"], 0)

    def test_reverb_only_for_the_stream(self):
        v = self.rig.fake.v
        self.assertEqual((v["/rtn/3/mix/lr"], v["/rtn/4/mix/lr"]), (0, 0))
        self.assertGreater(v["/ch/02/mix/09/level"], 0)
        self.assertEqual(v["/ch/01/mix/09/level"], 0)

    def test_usb_gets_the_stream_mix(self):
        v = self.rig.fake.v
        self.assertEqual([v["/routing/usb/%d/src" % n] for n in (17, 18)], [30, 31])

    def test_zz_undo_restores_everything(self):
        self.assertEqual(self.rig.engine.undo(), {"ok": True})
        self.assertEqual(differences(self.before, self.rig.fake.v), [])


class People(unittest.TestCase):
    def setUp(self):
        self.rig = r = Rig()
        r.run(1)
        self.assertEqual(r.engine.start(), {"ok": True})
        r.run(30)

    def strip(self, n):
        return next(s for s in self.rig.engine.strips if s.n == n)

    def test_own_moves_are_not_mistaken_for_people(self):
        self.rig.run(60)
        self.assertEqual([(s.n, s.held) for s in self.rig.engine.strips if s.held], [])
        self.assertFalse(self.rig.engine.bus_held)

    def test_manual_change_wins(self):
        f = self.rig.fake
        f.change("/ch/02/eq/1/g", 0.7)
        f.change("/ch/05/mix/05/level", 0.4)
        self.rig.run(60)
        self.assertEqual(f.v["/ch/02/eq/1/g"], 0.7)
        self.assertEqual(f.v["/ch/05/mix/05/level"], 0.4)
        self.assertEqual(sorted(self.strip(2).held), ["eq"])
        self.assertEqual(sorted(self.strip(5).held), ["send"])

    def test_scene_load_stops_the_ai(self):
        for n in range(1, 17):
            for i in range(1, 5):
                self.rig.fake.change("/ch/%02d/eq/%d/g" % (n, i), 0.123)
        self.rig.run(1)
        self.assertFalse(self.rig.engine.running)
        self.assertIn("scene", self.rig.engine.message.lower())

    def test_mute_reaches_the_stream(self):
        self.rig.fake.change("/ch/02/mix/on", 0)
        self.rig.run(1.5)
        self.assertEqual(self.rig.fake.v["/ch/02/mix/05/level"], 0)
        self.rig.fake.change("/ch/02/mix/on", 1)
        self.rig.run(1)
        self.assertGreater(self.rig.fake.v["/ch/02/mix/05/level"], 0.2)

    def test_hands_off(self):
        self.rig.engine.set_channel(2, hands_off=True)
        before = [self.rig.fake.v["/ch/02/eq/%d/g" % i] for i in range(1, 5)]
        self.rig.run(40)
        self.assertEqual(before, [self.rig.fake.v["/ch/02/eq/%d/g" % i] for i in range(1, 5)])

    def test_pause_and_resume_has_no_gap(self):
        self.rig.run(30)
        self.rig.engine.pause()
        self.rig.run(5)
        done = ["/ch/%02d/dyn/thr" % s.n for s in self.rig.engine.strips if s.comp_state == 3]
        self.assertGreater(len(done), 5)
        self.rig.fake.writes.clear()
        self.assertEqual(self.rig.engine.start(), {"ok": True})
        self.assertNotIn(("/bus/5/mix/on", 0), self.rig.fake.writes)
        self.rig.run(5)
        self.assertFalse(any(a in done and v > 0.97 for a, v in self.rig.fake.writes))

    def test_program_restart_keeps_original_backup(self):
        clean = FakeXR18(clock=lambda: 0).v
        again = Engine(self.rig.mixer, self.rig.cfg, self.rig.dir)
        self.rig.engine = again
        self.rig.run(1)
        self.assertEqual(again.start(), {"ok": True})
        self.rig.run(5)
        self.assertEqual(again.undo(), {"ok": True})
        self.assertEqual(differences(clean, self.rig.fake.v), [])

    def test_lost_connection_freezes(self):
        r, n = self.rig, len(self.rig.fake.writes)
        for _ in range(100):  # meters stop arriving
            r.now += 0.05
            r.engine.tick()
        frozen = len(r.fake.writes)
        for _ in range(200):
            r.now += 0.05
            r.engine.tick()
        self.assertEqual(len(r.fake.writes), frozen)


class Edges(unittest.TestCase):
    def test_bus_in_use_needs_confirmation(self):
        r = Rig()
        r.fake.v["/ch/03/mix/05/level"] = 0.5
        r.run(1)
        r.fake.writes.clear()
        self.assertIn("Bus 5/6", r.engine.start()["confirm"][0])
        self.assertEqual(r.fake.writes, [])
        self.assertEqual(r.engine.start(force=True), {"ok": True})

    def test_other_bus_pair(self):
        r = Rig(stream_bus=3)
        before = snapshot(r.fake)
        r.run(1)
        self.assertEqual(r.engine.start(), {"ok": True})
        r.run(10)
        self.assertGreater(r.fake.v["/ch/05/mix/03/level"], 0)
        self.assertFalse([a for a, _ in r.fake.writes if a.startswith("/bus/5") or "/mix/05/" in a])
        self.assertEqual(r.engine.undo(), {"ok": True})
        self.assertEqual(differences(before, r.fake.v), [])

    def test_no_answer(self):
        now = [0.0]
        m = xair.Mixer(lambda d: None, clock=lambda: now[0], sleep=lambda s: None)
        self.assertIn("did not answer", Engine(m, dict(DEFAULTS), tempfile.mkdtemp()).start()["error"])

    def test_lossy_wifi(self):
        r = Rig(drop=0.1)
        before = snapshot(r.fake)
        r.run(1)
        self.assertEqual(r.engine.start(), {"ok": True})
        r.run(60)
        self.assertTrue(r.engine.running)
        self.assertEqual([s.n for s in r.engine.strips if s.held], [])
        while r.engine.undo() != {"ok": True}:
            pass
        self.assertEqual(differences(before, r.fake.v), [])

    def test_stream_only_mode_leaves_channels_alone(self):
        r = Rig(shape_channels=False)
        r.run(1)
        self.assertEqual(r.engine.start(), {"ok": True})
        r.run(60)
        self.assertFalse([a for a, _ in r.fake.writes if a.startswith("/ch/") and "/mix/" not in a])

    def test_existing_compressor_is_eased_out(self):
        r = Rig()
        r.fake.v.update({"/ch/02/dyn/on": 1, "/ch/02/dyn/thr": 0.3, "/ch/02/dyn/mgain": 0.25})
        r.run(1)
        r.engine.start()
        seen = []
        r.run(40, lambda i: seen.append(r.fake.v["/ch/02/dyn/thr"]))
        self.assertLess(max(abs(a - b) for a, b in zip(seen, seen[1:])), 0.04)
        self.assertEqual(r.fake.v["/ch/02/dyn/mgain"], 0)

    def test_real_udp_and_backup_file(self):
        server = FakeServer()
        link = xair.UdpLink("127.0.0.1", server.port)
        try:
            self.assertEqual(link.hello()[2], "XR18")
            before = snapshot(server.fake)
            d = tempfile.mkdtemp()
            e = Engine(link.mixer, {**DEFAULTS, "roles": {}, "hands_off": []}, d)
            self.assertEqual(e.start(), {"ok": True})
            end = time.monotonic() + 8
            while time.monotonic() < end:
                link.mixer.keepalive()
                e.tick()
                time.sleep(0.02)
            self.assertTrue(any(s.heard > 3 for s in e.strips))
            self.assertTrue(differences(before, server.fake.v))
            e.pause()
            self.assertEqual(restore_file(link.mixer, os.path.join(d, os.listdir(d)[0])), [])
            self.assertEqual(differences(before, server.fake.v), [])
        finally:
            link.close()
            server.close()


if __name__ == "__main__":
    unittest.main()
