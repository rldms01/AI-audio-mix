"""What each kind of source should sound like in a worship livestream."""
import re
from dataclasses import dataclass, field

from .dsp import interp


@dataclass
class Role:
    label: str
    level: float                    # target average level in the stream mix, dB
    hpf: float = 0                  # low cut, 0 = leave off
    tone: dict = field(default_factory=dict)  # target spectrum {Hz: dB}
    strength: float = 0.5           # how much of the tone error to correct
    hi: float = 13000               # do not judge tone above this
    max_boost: float = 3
    comp: tuple = None              # ratio, attack ms, release ms, average gain reduction dB
    gate: tuple = None              # range dB, hold ms, release ms
    mic: bool = False               # open voice mic: turn down when unused, look for rings
    speech: bool = False
    band: bool = False              # instrument: ducks under speech
    vocal_verb: float = None        # dB relative to the channel's stream send
    room_verb: float = None
    pan: float = 0
    send: bool = True               # goes to the stream at all


VOICE = {80: -14, 125: -4, 200: -1, 500: 0, 1000: -5, 2000: -8, 3150: -9, 5000: -11, 8000: -14, 12000: -19}
SPEECH = {80: -14, 125: -4, 200: -2, 500: 0, 1000: -5, 2000: -8.5, 3150: -10, 5000: -13, 8000: -16, 12000: -22}

ROLES = {
    "speech": Role("Speaker / pastor", -15.5, 90, SPEECH, 0.75, 12000, 2, (3.0, 8, 160, 4), mic=True, speech=True),
    "lead": Role("Lead vocal", -18, 110, VOICE, 0.7, 13000, 2, (3.0, 12, 140, 4), mic=True, vocal_verb=-8),
    "bgv": Role("Backing vocal", -23, 140, VOICE, 0.7, 13000, 2, (4.0, 10, 140, 5), mic=True, vocal_verb=-5),
    "choir": Role("Choir", -22, 130, VOICE, 0.55, 13000, 1.5, (2.0, 25, 250, 2), room_verb=-7),
    "kick": Role("Kick drum", -22, 35, {40: -3, 60: 0, 90: -1, 200: -10, 400: -17, 1000: -17, 3000: -14, 6000: -20, 10000: -28},
                 0.55, 9000, 3, (4.0, 25, 120, 3), (12, 120, 180), band=True),
    "snare": Role("Snare", -23, 90, {100: -10, 200: 0, 400: -5, 800: -7, 2000: -6, 5000: -6, 10000: -10}, 0.55, 13000, 3,
                  (3.0, 15, 120, 3), (10, 120, 200), band=True, room_verb=-8),
    "tom": Role("Tom", -25, 60, {60: -4, 100: 0, 200: -4, 400: -11, 1000: -14, 4000: -12, 8000: -20}, 0.55, 10000, 3,
                (3.0, 15, 140, 3), (12, 250, 300), band=True, room_verb=-10),
    "hihat": Role("Hi-hat", -33, 300, {300: -14, 1000: -10, 4000: -3, 8000: 0, 14000: -3}, 0.45, 15000, 2, band=True, pan=25),
    "overhead": Role("Overheads / drum mix", -27, 100, {100: -6, 200: -3, 500: -4, 1000: -5, 4000: -5, 9000: -4, 14000: -8},
                     0.5, 15000, 2, (2.0, 25, 200, 2), band=True),
    "bass": Role("Bass", -23, 35, {40: -3, 70: 0, 120: 0, 250: -6, 500: -12, 1000: -17, 2500: -22, 5000: -32}, 0.55, 4000, 3,
                 (4.0, 25, 180, 5), band=True),
    "acoustic": Role("Acoustic guitar", -25, 100, {100: -5, 200: 0, 400: -3, 1000: -6, 3000: -8, 6000: -11, 12000: -17},
                     0.6, 14000, 3, (3.0, 20, 160, 3), band=True, room_verb=-10, pan=-25),
    "electric": Role("Electric guitar", -25, 100, {100: -7, 200: -1, 500: 0, 1000: -3, 2500: -5, 5000: -13, 9000: -26},
                     0.55, 8000, 3, (2.5, 25, 180, 2), band=True, room_verb=-10, pan=25),
    "keys": Role("Keys / piano", -25, 45, {60: -5, 150: 0, 300: -2, 600: -4, 1500: -8, 4000: -13, 8000: -21, 12000: -28},
                 0.5, 12000, 3, (2.0, 25, 200, 2), band=True, room_verb=-12),
    "strings": Role("Strings / brass / wind", -25, 120, {120: -8, 250: -1, 600: 0, 1500: -4, 4000: -10, 9000: -19}, 0.5,
                    12000, 2, (2.0, 20, 200, 2), band=True, room_verb=-7),
    "playback": Role("Tracks / video / computer", -21, band=True),
    "ambience": Role("Audience / room mic", -36, 150, {150: -3, 500: 0, 2000: -5, 8000: -14}, 0.3, 12000, 1),
    "other": Role("Other / not sure", -25, 60, band=True),
    "off": Role("Not in the stream (click, talkback, spare)", -90, send=False),
}
for _r in ROLES.values():
    _r.curve = interp(_r.tone) if _r.tone else None

# Finished-mix tone (used gently on the stream bus only)
MIX_CURVE = interp({40: -3, 60: 0, 120: 0, 250: -2, 500: -4, 1000: -7, 2000: -10, 4000: -13, 8000: -18, 14000: -26})

# First match wins, so specific names come before general ones.
_NAMES = [(role, re.compile(rx, re.I)) for role, rx in [
    ("off", r"click|metro|talk ?back|\btb\b|cue|guide|spare|unused|empty|\bn/?a\b"),
    ("ambience", r"ambi|audience|crowd|room|congreg|house ?mic"),
    ("bgv", r"\bb\.?g\.?v|back(ing|ground)|\bbv|harmon|alto|tenor|sopran"),
    ("choir", r"choir|chorus|ensemble"),
    ("kick", r"kick|\bkik|\bbd\b|bass ?drum|\bkd\b"),
    ("snare", r"snare|\bsn(r|\b)|\bsd\b|clap"),
    ("hihat", r"hi?-?hat|\bhh\b|\bhats?\b"),
    ("tom", r"\btoms?\b|floor|rack|\btom ?\d"),
    ("overhead", r"over ?head|\bo\.?h|cymbal|drum|cajon|perc|conga|djembe"),
    ("electric", r"electric|\be\.?[ -]?g(tr|uit|t)?\b|\bel\.? ?g|lead ?g(tr|uit)|\bamp\b"),
    ("acoustic", r"acou|\ba\.?[ -]?g(tr|uit|t)?\b|\bac\.? ?g|gtr|guit|ukul|mandol|banjo"),
    ("lead", r"lead|worship|\bwl\b|vox|voc|sing"),
    ("speech", r"pastor|preach|pulpit|speak|speech|lectern|podium|sermon|head ?set|\blav|lapel|reverend|\brev\b|host|"
               r"announ|handheld|wireless|\bmc\b|minister|priest|reader|pray"),
    ("bass", r"bass"),
    ("keys", r"key|piano|\bpno|synth|organ|rhodes|nord|\bpads?\b"),
    ("strings", r"violin|cello|viola|fiddle|string|sax|trump|horn|brass|flute|clar|tromb|wind"),
    ("playback", r"track|video|\bpc\b|laptop|comput|propres|media|ipad|music|usb|mp3|dvd|bluetooth|\bbt\b|\bmac|playb"),
    ("speech", r"\bmic\b"),
]]


def guess_role(name):
    """Role from the channel name typed into X AIR. Unnamed channels are reported as None."""
    name = (name or "").replace("_", " ").strip()
    if not name or re.fullmatch(r"(ch|channel|in|input)? ?\d*", name, re.I):
        return None
    return next((role for role, rx in _NAMES if rx.search(name)), "other")
