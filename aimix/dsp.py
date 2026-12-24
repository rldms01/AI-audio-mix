"""Tone analysis: filter responses and turning a measured spectrum into a 4-band EQ."""
import math

from .xair import EQ_HCUT, EQ_HSHV, EQ_LCUT, EQ_LSHV

# The mixer's RTA: 100 bands, 1/10 octave apart, 20 Hz to 20 kHz.
FREQS = [20 * 1000 ** (i / 99) for i in range(100)]


def band_gain(kind, f0, gain, q, f):
    """Response in dB of one EQ band at frequency f."""
    w = f / f0
    if kind == EQ_LCUT:
        return -10 * math.log10(1 + w ** -4)
    if kind == EQ_HCUT:
        return -10 * math.log10(1 + w ** 4)
    if gain == 0:
        return 0.0
    a = 10 ** (gain / 40)
    if kind in (EQ_LSHV, EQ_HSHV):
        if kind == EQ_HSHV:
            w = 1 / w
        k = math.sqrt(a) / 0.7
        num = complex(a - w * w, k * w) * a
        den = complex(1 - a * w * w, k * w)
        return 20 * math.log10(abs(num / den))
    num = complex(1 - w * w, w * a / q)
    den = complex(1 - w * w, w / (a * q))
    return 20 * math.log10(abs(num / den))


def low_cut(f0, f):
    """Channel low cut, 18 dB/octave."""
    return -10 * math.log10(1 + (f0 / f) ** 6)


def curve(bands):
    """Combined response of [(type, f, gain, q)] at every RTA frequency."""
    return [sum(band_gain(k, f0, g, q, f) for k, f0, g, q in bands) for f in FREQS]


def interp(points):
    """Piecewise-linear (in log f) curve through {Hz: dB}, sampled at the RTA frequencies."""
    pts = sorted(points.items())
    out = []
    for f in FREQS:
        if f <= pts[0][0]:
            out.append(pts[0][1])
        elif f >= pts[-1][0]:
            out.append(pts[-1][1])
        else:
            for (f1, d1), (f2, d2) in zip(pts, pts[1:]):
                if f <= f2:
                    out.append(d1 + (d2 - d1) * math.log(f / f1) / math.log(f2 / f1))
                    break
    return out


def smooth(x, half):
    return [sum(x[max(0, i - half):i + half + 1]) / len(x[max(0, i - half):i + half + 1]) for i in range(len(x))]


def tone_error(spectrum, target, lo, hi):
    """How far the sound is from its target tone, dB per band (0 outside lo..hi), ignoring loudness."""
    idx = [i for i, f in enumerate(FREQS) if lo <= f <= hi]
    top = max(spectrum[i] for i in idx)
    s = smooth([max(v, top - 50) for v in spectrum], 2)
    diff = [s[i] - target[i] for i in range(100)]
    core = [diff[i] for i in idx if 150 <= FREQS[i] <= 6000] or [diff[i] for i in idx]
    mid = sorted(core)[len(core) // 2]  # median: one big resonance does not shift the reference
    inside = set(idx)
    return [diff[i] - mid if i in inside else 0.0 for i in range(100)]


_QS = (0.7, 1.0, 1.5, 2.2, 3.5)
_SHAPES = [(FREQS[c], q, [band_gain(2, FREQS[c], 6, q, f) / 6 for f in FREQS])
           for c in range(12, 96, 3) for q in _QS]


def design_eq(spectrum, target, lo, hi, strength, max_cut, max_boost, notch=False):
    """Pick up to 4 bands that pull `spectrum` towards `target`. Returns [(f, gain, q)], low to high.

    Corrects only part of the error (`strength`), ignores small errors, and cuts more readily than
    it boosts: boosts on open microphones are what cause feedback.
    """
    err = tone_error(spectrum, target, lo, hi)
    bands = []
    if notch:  # a narrow ring standing out of its surroundings gets its own tight cut
        # (compare with the octave around it, so ordinary broad tone is not mistaken for a ring)
        wide = smooth(spectrum, 6)
        i = max((i for i, f in enumerate(FREQS) if max(lo, 150) <= f <= 8000), key=lambda i: spectrum[i] - wide[i])
        sticks_out = spectrum[i] - wide[i]
        if sticks_out > 5:
            g = -min(max_cut, 0.7 * sticks_out)
            bands.append((FREQS[i], round(g * 4) / 4, 5.0))
            err = [e + band_gain(2, FREQS[i], g, 5.0, f) for e, f in zip(err, FREQS)]
    want = []
    for e in err:
        over = max(0.0, abs(e) - 1.5)
        want.append(max(-max_cut, min(max_boost, -math.copysign(over, e) * strength)))
    left = want[:]
    while len(bands) < 4:
        best = None
        for f, q, shape in _SHAPES:
            if not lo * 1.1 <= f <= hi / 1.1:
                continue
            ss = sum(s * s for s in shape)
            g = max(-max_cut, min(max_boost, sum(a * b for a, b in zip(left, shape)) / ss))
            gainful = 2 * g * sum(a * b for a, b in zip(left, shape)) - g * g * ss
            if abs(g) >= 0.75 and (best is None or gainful > best[0]):
                best = (gainful, f, g, q, shape)
        if best is None or best[0] < 4:
            break
        _, f, g, q, shape = best
        bands.append((f, round(g * 4) / 4, q))
        left = [a - g * s for a, s in zip(left, shape)]
    # Overlapping boosts may add up; keep the total inside the limit.
    peak = max(curve([(2, f, g, q) for f, g, q in bands]), default=0)
    if peak > max_boost + 0.5:
        k = max_boost / peak
        bands = [(f, round(g * k * 4) / 4 if g > 0 else g, q) for f, g, q in bands]
    return sorted(b for b in bands if b[1])


def explain(bands):
    """One phrase per reason, strongest move first."""
    seen = {}
    for f, g, _ in sorted(bands, key=lambda b: -abs(b[1])):
        text = describe(f, g)
        seen.setdefault(text.split(" (")[0], text)
    return list(seen.values())


def describe(f, gain):
    """Plain-English reason for an EQ move."""
    zones = ((130, "rumble", "weight"), (320, "muddiness", "warmth"), (750, "boxiness", "body"),
             (1600, "honk", "presence"), (5000, "harshness", "clarity"), (9500, "sharp S sounds", "detail"),
             (99999, "hiss", "air"))
    cut, boost = next((c, b) for top, c, b in zones if f < top)
    hz = "%.1f kHz" % (f / 1000) if f >= 1000 else "%d Hz" % f
    return ("less " + cut if gain < 0 else "more " + boost) + " (%+.1f dB at %s)" % (gain, hz)
