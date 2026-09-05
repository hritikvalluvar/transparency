# transparency

AirPods-style listening modes for wired earphones on macOS.

Wired earphones have no transparency mode of their own. `transparency` adds the two
AirPods behaviours in software, driven off the Mac's own microphone:

- **`voice`** (Conversation Awareness) — music sits at full; the moment a real person
  nearby talks, the music **ducks (or pauses)** and a live mic passthrough fades in so you
  hear them. Fades back when they stop.
- **`ambient`** (Transparency) — a **constant** blend of the room and the music, no speech
  detection at all, so it feels natural, as if the music were playing in the room. The room
  is lightly denoised first (high-pass to kill rumble + a downward expander that pulls steady
  hiss/white-noise down while letting real sounds through).

A `--spatial` knob narrows the hard in-your-head headphone stereo toward a more
"in front of you, in the room" image.

## How it works

The Mac has no per-app volume API, so the music is routed through the free **BlackHole**
virtual driver to give the mixer independent control over "music" vs "voice":

```
Music apps ─▶ BlackHole 2ch ─┐
                             ├─▶ [ Aggregate input ] ─▶ transparency.py ─▶ Earphones
Built-in mic ────────────────┘        (BH_L, BH_R, Mic)      (mix)          (out)
```

A WebRTC voice-activity detector runs on the mic. On speech it ramps toward
`music × duck_level + mic × mic_gain`; on silence it ramps back to full music, no mic.
A hangover timer keeps brief pauses from chopping the effect.

## One-time setup

1. **Install BlackHole**

   ```sh
   brew install blackhole-2ch
   ```

2. **Install Python deps** (uses a local venv)

   ```sh
   cd ~/Projects/transparency
   python3 -m venv .venv
   ./.venv/bin/pip install -r requirements.txt
   ```

3. **Build the aggregate input device** in *Audio MIDI Setup*
   (`open -a "Audio MIDI Setup"`):
   - Click **+** (bottom-left) → **Create Aggregate Device**.
   - Rename it **Transparency**.
   - Tick, **in this order**: **BlackHole 2ch**, then **Built-in Microphone**.
     (Order matters — it makes the channels `BH_L, BH_R, Mic` = the app's defaults.)
   - Leave clock source on the default.

4. **Route audio**: set the system **output** to **BlackHole 2ch**
   (Control Center ▸ Sound, or System Settings ▸ Sound ▸ Output) so your music flows
   into the mixer. The app sends the final mix to your earphones directly.

## Run

`run.sh` routes system output into BlackHole on start and restores it on exit
(needs `brew install switchaudio-osx`; otherwise switch output to BlackHole 2ch by hand).
The aggregate input and earphones output are auto-detected — no device indices to manage.

```sh
./run.sh                              # Conversation Awareness: duck music, hear voices
./run.sh --on-speech pause            # same, but pause the player (brew install nowplaying-cli)
./run.sh --mode ambient --spatial 0.3 # Transparency: always blend the room, roomy image
```

Or call the app directly (you then set system output to BlackHole yourself):

```sh
./.venv/bin/python transparency.py --mode ambient
./.venv/bin/python transparency.py --list     # list devices + channel counts
```

Device auto-detect: the input is the only ≥3-channel device (your aggregate); the output is
your headphones. Override with `--in-device` / `--out-device` if needed (indices from `--list`;
note CoreAudio reorders them between launches, so prefer auto-detect).

## Live keyboard controls

While it runs (in the terminal), no GUI needed — the status line updates as you press:

| key | effect |
|-----|--------|
| `-` / `+` | master volume down / up |
| `[` / `]` | room (passthrough / "surround") level down / up |
| `,` / `.` | music level down / up |
| `m` | mute / unmute |
| `q` | quit |

The status line shows `vol / music / room` and `rms / floor` — watch `rms` vs `floor`
to tune the noise gate (a voice should push `rms` well above `floor`).

## Tuning

| flag | default | effect |
|------|---------|--------|
| `--mode` | `voice` | `voice` = Conversation Awareness, `ambient` = always-on room blend |
| `--on-speech` | `duck` | on speech: `duck` the music, or `pause` the player |
| `--spatial` | `0.0` | `0` full stereo … `1` mono/centered; `~0.3` feels "in the room" |
| `--volume` | `1.0` | starting master volume (`0..2`); adjust live with `-`/`+` |
| `--denoise` | `0.7` | room-passthrough hiss removal `0` (off/raw) … `1` (max); used in ambient mode |
| `--gate` | `3.0` | (voice mode) speech must be this × the noise floor to count (**raise if fan noise triggers it**) |
| `--vad` | `3` | VAD aggressiveness `0..3` (higher = ignores more non-speech) |
| `--duck` | `0.18` | music level while someone talks (lower = music drops more) |
| `--mic-gain` | `1.4` | passthrough loudness while talking |
| `--music-ch` / `--mic-ch` | `1 2` / `0` | channel map if you built the aggregate in a different order |

**Fan/AC still triggering it?** Raise `--gate 4` (or `5`). **Missing quiet speech?** Lower
`--gate 2.5`. More timing knobs (attack/release/hangover, floor tracking) are at the top of
`transparency.py`.

## Notes

- The passthrough uses a simple gate for now; the Swift port will run the mic through
  Apple's Voice Isolation DSP for a cleaner voice.
- To go back to normal audio, set system output back to your earphones and stop the app.
