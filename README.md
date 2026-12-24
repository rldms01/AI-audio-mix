# AI Mix: automatic livestream sound for the Behringer XR18

AI Mix runs on a computer next to your XR18 and does the job of a livestream sound person. It listens
through the mixer's own meters and spectrum analyser and keeps adjusting:

| | What it does |
|---|---|
| **EQ** | Cuts mud, boxiness, harshness and ringing on each channel; adds a little clarity. Low cut on every mic. |
| **Compressor** | Evens out voices and instruments, tuned from the gain reduction it actually measures. |
| **Levels** | Keeps the speaker, singers and band balanced. Tucks music under speech. Turns down unused mics. |
| **FX** | Reverb on vocals and instruments, in the stream only, pulled back when someone is talking. |
| **Stream master** | Steady overall loudness, gentle glue compression, finishing EQ. |

X AIR keeps working as normal alongside it. Nothing is sent to the internet: the "AI" is a rule-based
mixing engine that runs entirely on your computer, not a chatbot.

> **Not yet proven on a real desk.** It has been tested against a simulated XR18 only. Do your first run at a
> rehearsal, never during a service, and save a snapshot in X AIR first.

## Try it without the mixer

Install [Python](https://www.python.org/downloads/) 3.9 or newer (on Windows, tick **Add python.exe to PATH**).
Nothing else is needed. Then double-click **Try the demo.bat**, or run:

```bash
python3 -m aimix --demo
```

A pretend church band plays (meters only, no audible sound) and you can press every button safely.

## First-time setup (at a rehearsal)

1. **Save a snapshot in X AIR**, so you have your own way back.
2. **Name your channels in X AIR**: `Pastor`, `Lead Vox`, `BGV 1`, `Kick`, `Bass`, `Keys`, `Ac Gtr`, `Click`...
   The AI uses the names to know what each channel is. You can also pick the type on the dashboard.
3. **Check Aux 5 and 6 on the mixer.** The AI builds the stream mix on Bus 5/6, so no speaker, monitor or in-ear
   system may be plugged in there. (To use another pair, see *Settings*.)
4. **Send that mix to the stream**, one of two ways:
   - *USB cable from the XR18 to the streaming computer:* in OBS, vMix etc. use XR18 inputs **17 and 18**.
     If your software only offers inputs 1/2, set the mixer's USB mode to 2x2; the AI then uses 1/2.
   - *Audio cable:* connect **Aux 5 (left) and Aux 6 (right)** to the streaming device.
5. **Put a computer on the same network as the mixer** and double-click **Start AI Mix.bat** (Windows) or
   **Start AI Mix.command** (Mac). The dashboard opens in the browser.
   If the mixer is not found, type the address X AIR connects to.
6. Press **Start auto mix** and have everyone play and speak. Tone needs a few minutes of sound to settle.
   Follow any orange advice such as *"Turn this channel's GAIN down about 6 dB"*. The AI never touches preamp gain.
7. **Listen to the stream on headphones** before you trust it. In OBS, add a *Limiter* filter at -1.5 dB, and use
   a *Gain* filter if the stream is too quiet overall.

## On Sunday

Start it, press **Start auto mix**, leave the window open. If the computer or network drops out, the mixer simply
stays where it was.

- **Mute works as usual.** Muting a channel also removes it from the stream. For mics, pulling the fader all the way
  down does too.
- **People win.** Move an EQ, compressor or stream send in X AIR and the AI leaves that control alone from then on
  (until you press Start again). Loading a scene pauses the AI.
- **Pause** freezes the mix as it is. **Undo everything** puts back every setting from before the AI started.

If the program is not running, the newest backup can be restored with:

```bash
python3 -m aimix restore
```

## What it does to the sound in the room

It never touches preamp gain, phantom power, channel faders, mutes, monitor sends, or Main LR.

But on an XR18 each channel has **one** EQ, compressor and gate, shared by the room, the monitors and the stream. So those
changes are heard in the room too. They are therefore limited (cuts up to 6 dB, boosts up to 3 dB, 2 dB on
mics), faded in slowly, and never add compressor make-up gain. Expect loud moments in the room to come down a few dB.
To leave the room completely alone, untick **Also clean up each channel**: the AI then does only stream
levels, reverb and mastering. For one channel, tick **Hands off**. Unticking stops further changes; use *Undo everything*
to remove those already made.

It cannot fix a mic that is too far away, clipping at the preamp, or feeding back. Mic placement and gain still matter most.

## Settings

`aimix-data/settings.json` appears after you change something on the dashboard. Close the program before editing.

| Setting | Meaning |
|---|---|
| `stream_bus` | First bus of the stream pair: 1, 3 or 5 (default 5) |
| `vocal_fx`, `room_fx` | FX slots for the stream reverbs (default 3 and 4) |
| `usb` | Route the stream mix to USB 17/18 (default true) |
| `stream_level` | Average stream level in dB (default -18) |
| `ip` | Mixer address; empty = search |

Start with `--lan` to open the dashboard from a phone at `http://<computer address>:8018`. Anyone on that network can
then control it, so do not use it on public Wi-Fi.

## For developers

Pure Python standard library. `aimix/xair.py` (OSC protocol and client), `dsp.py` (EQ design), `roles.py` (targets per
source), `engine.py` (decisions), `fake.py` (simulated XR18), `web.py` + `page.html` (dashboard).

```bash
python3 -m unittest tests.test_mix
```
