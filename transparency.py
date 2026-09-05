#!/usr/bin/env python3
"""
transparency.py — AirPods-style listening modes for wired earphones on macOS.

Modes (like the AirPods Off / Transparency / Conversation Awareness toggle):

  voice    (Conversation Awareness) — music sits at full; the instant a real person
           nearby talks, the music ducks (or pauses) and a mic passthrough fades in.
           Goes quiet again when they stop.

  ambient  (Transparency) — the room is *always* gently blended into the music, so it
           feels natural, as if the music were playing in the room. Leans in further
           (more room, less music) when someone actually speaks.

Speech detection = WebRTC VAD gated by an adaptive noise floor, so steady fan/AC noise
does not trigger it. Live keyboard controls (this is a terminal app) adjust master
volume and the music/room balance while it runs. A --spatial knob narrows the hard
in-your-head headphone stereo toward a more "in the room / in front of you" image.

Signal flow (see README for the one-time device setup):

    Music apps ─▶ BlackHole 2ch ─┐
                                 ├─▶ [ Aggregate input ] ─▶ this app ─▶ Earphones
    Built-in mic ────────────────┘         (Mic, BH_L, BH_R)   (mix)      (out)
"""

import argparse
import shutil
import subprocess
import sys
import threading
import queue
import collections
import numpy as np
import sounddevice as sd
import webrtcvad

# ─────────────────────────────── Tunables ───────────────────────────────
SAMPLE_RATE   = 48_000
BLOCK_MS      = 20            # 20ms = 960 frames @48k = one WebRTC VAD frame
BLOCK_FRAMES  = SAMPLE_RATE * BLOCK_MS // 1000
LATENCY       = 0.05         # bigger buffer than "low" → far fewer cross-device overflows

# voice mode levels
DUCK_LEVEL    = 0.18          # music level while someone talks
MUSIC_FULL    = 1.0
MIC_GAIN_TALK = 1.4           # passthrough gain while talking

# ambient mode baseline (always-on room blend)
AMBIENT_MUSIC = 0.85          # music level with nobody talking
AMBIENT_MIC   = 0.35          # continuous room passthrough

ATTACK_MS     = 90            # engage speed (duck / fade voice in)
RELEASE_MS    = 500           # recover speed (fade voice out / music back)
HANGOVER_MS   = 700           # keep treating as speech this long after last voiced frame

VAD_AGGRESSIVENESS = 3        # 0..3; 3 = strictest (rejects most non-speech)
VAD_TRIGGER_FRAMES = 3        # need this many gated-voiced frames in the window to engage
VAD_WINDOW_FRAMES  = 6        # sliding window length (frames)

# Adaptive noise gate — a voice must rise above the tracked background floor.
GATE_RATIO    = 3.0           # speech must be >= this * noise_floor (≈ +9.5 dB)
GATE_ABS_MIN  = 8e-4          # absolute RMS floor so dead silence never trips
FLOOR_RISE    = 0.02          # how fast the noise floor creeps up (per block)

# Denoiser for the room passthrough: high-pass + downward expander (pull steady hiss down).
HP_HZ         = 100.0         # high-pass cutoff — removes rumble / AC hum below this
NR_OPEN_RATIO = 2.5           # rms this * floor -> expander fully open (real sound passes)
NR_SHUT_RATIO = 1.3           # rms this * floor -> expander at its residual floor (hiss pulled down)
NR_ATTACK_MS  = 15            # expander open speed
NR_RELEASE_MS = 180           # expander close speed (slow = no pumping)

# Channel map inside the aggregate. This build's order is [Mic, BH_L, BH_R].
MIC_CH   = 0
MUSIC_CH = (1, 2)
AGG_NAME_HINT = "transparency"
# ─────────────────────────────────────────────────────────────────────────


def _one_pole_alpha(time_ms: float) -> float:
    if time_ms <= 0:
        return 1.0
    return 1.0 - np.exp(-BLOCK_MS / time_ms)


def list_devices():
    print("\nAudio devices (index: name  [in/out channels]):\n")
    for i, d in enumerate(sd.query_devices()):
        print(f"  {i:>2}: {d['name']!r:40}  in={d['max_input_channels']} out={d['max_output_channels']}")
    print("\nTip: the aggregate you build in Audio MIDI Setup should show in>=3 (mic + BlackHole L+R).")
    print("Your earphones are the device with out=2 that isn't BlackHole.\n")


def find_device(name_hint, want_input):
    hint = name_hint.lower()
    for i, d in enumerate(sd.query_devices()):
        ch = d["max_input_channels"] if want_input else d["max_output_channels"]
        if hint in d["name"].lower() and ch > 0:
            return i
    return None


def find_aggregate_input(min_channels=3):
    """The transparency aggregate is the only input device with >=3 channels
    (mics have 1, BlackHole has 2). Pick the widest such input. CoreAudio reorders
    device indices across launches, so never hardcode them."""
    best, best_ch = None, min_channels - 1
    for i, d in enumerate(sd.query_devices()):
        if d["max_input_channels"] > best_ch:
            best, best_ch = i, d["max_input_channels"]
    return best if best_ch >= min_channels else None


class PlayerControl:
    """Pause/resume the system 'now playing' app off the audio thread (via nowplaying-cli)."""
    def __init__(self):
        self.cli = shutil.which("nowplaying-cli")
        self.q = queue.Queue()
        self.enabled = self.cli is not None
        if self.enabled:
            threading.Thread(target=self._worker, daemon=True).start()

    def _worker(self):
        while True:
            cmd = self.q.get()
            try:
                subprocess.run([self.cli, cmd], capture_output=True, timeout=2)
            except Exception:
                pass

    def send(self, cmd):  # "pause" | "play"
        if self.enabled:
            self.q.put(cmd)


class KeyControl(threading.Thread):
    """Read single keystrokes (no Enter) from the terminal to adjust levels live."""
    HELP = ("keys:  -/+ volume   [ / ] room   , / . music   m mute   q quit")

    def __init__(self, app):
        super().__init__(daemon=True)
        self.app = app

    def run(self):
        if not sys.stdin.isatty():
            return
        import termios, tty, select
        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        try:
            tty.setcbreak(fd)
            while not self.app.stop:
                if select.select([sys.stdin], [], [], 0.2)[0]:
                    self.app.handle_key(sys.stdin.read(1))
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)


class Transparency:
    def __init__(self, in_dev, out_dev, music_ch, mic_ch, *, mode, on_speech,
                 duck_level, mic_gain_talk, spatial, vad_aggr, gate_ratio, volume, denoise):
        self.in_dev, self.out_dev = in_dev, out_dev
        self.music_ch, self.mic_ch = music_ch, mic_ch
        self.mode = mode                      # "voice" | "ambient"
        self.on_speech = on_speech            # "duck" | "pause"
        self.duck_level = duck_level
        self.mic_gain_talk = mic_gain_talk
        self.spatial = spatial                # 0 (full stereo) .. 1 (mono/centered)
        self.gate_ratio = gate_ratio

        # live, keyboard-adjustable
        self.volume = volume                  # master output gain
        self.music_trim = 1.0                 # scales music
        self.room_trim = 1.0                  # scales the room/voice passthrough ("surround")
        self._muted_vol = None

        self.ambient = (mode == "ambient")
        self.vad = webrtcvad.Vad(vad_aggr)
        self.vad_aggr = vad_aggr
        self.recent = collections.deque(maxlen=VAD_WINDOW_FRAMES)
        self.noise_floor = GATE_ABS_MIN
        self.last_rms = 0.0

        # denoiser state (high-pass one-pole + downward expander)
        self.denoise = denoise                 # 0 (off) .. 1 (max hiss removal)
        self.nr_floor = max(0.05, 1.0 - denoise)  # residual gain the expander pulls hiss down to
        self.hp_a = float(np.exp(-2.0 * np.pi * HP_HZ / SAMPLE_RATE))
        self.hp_xm1 = 0.0
        self.hp_ym1 = 0.0
        self.nr_gain = 1.0
        self.nr_attack_a = _one_pole_alpha(NR_ATTACK_MS)
        self.nr_release_a = _one_pole_alpha(NR_RELEASE_MS)

        base_music = AMBIENT_MUSIC if mode == "ambient" else MUSIC_FULL
        base_mic   = AMBIENT_MIC   if mode == "ambient" else 0.0
        self.base_music, self.base_mic = base_music, base_mic
        self.music_gain, self.mic_gain = base_music, base_mic

        self.attack_a = _one_pole_alpha(ATTACK_MS)
        self.release_a = _one_pole_alpha(RELEASE_MS)
        self.hangover_blocks = max(1, HANGOVER_MS // BLOCK_MS)
        self.hang = 0
        self.talking = False
        self._was_talking = False
        self._log_counter = 0
        self.xruns = 0
        self.stop = False

        self.player = PlayerControl() if on_speech == "pause" else None

    # ---- track short-term level + adaptive background floor (both modes) ----
    def _track_level(self, mic_block):
        rms = float(np.sqrt(np.mean(mic_block * mic_block)) + 1e-12)
        self.last_rms = rms
        if rms < self.noise_floor:            # snap down instantly, creep up slowly
            self.noise_floor = rms
        else:
            self.noise_floor += (rms - self.noise_floor) * FLOOR_RISE
        self.noise_floor = max(self.noise_floor, GATE_ABS_MIN * 0.5)
        return rms

    # ---- speech detection (voice mode only): WebRTC VAD gated by the noise floor ----
    def _voiced(self, mic_block, rms):
        loud_enough = rms > max(self.noise_floor * self.gate_ratio, GATE_ABS_MIN)
        voiced = False
        if loud_enough and len(mic_block) == BLOCK_FRAMES:
            pcm16 = np.clip(mic_block * 32767.0, -32768, 32767).astype(np.int16).tobytes()
            try:
                voiced = self.vad.is_speech(pcm16, SAMPLE_RATE)
            except Exception:
                voiced = False
        self.recent.append(1 if (voiced and loud_enough) else 0)
        return sum(self.recent) >= VAD_TRIGGER_FRAMES

    def _update_state(self, mic_block, rms):
        # ambient mode never ducks — it's a constant blend, no speech detection
        if self.ambient:
            self.talking = False
            return
        if self._voiced(mic_block, rms):
            self.hang = self.hangover_blocks
        elif self.hang > 0:
            self.hang -= 1
        self.talking = self.hang > 0

        if self.player and self.talking != self._was_talking:
            self.player.send("pause" if self.talking else "play")
        self._was_talking = self.talking

    # ---- denoise the room passthrough: high-pass + downward expander ----
    def _denoise(self, mic_block, rms):
        if self.denoise <= 0:
            return mic_block
        # one-pole high-pass to drop rumble / AC hum
        y = np.empty_like(mic_block)
        a, xm1, ym1 = self.hp_a, self.hp_xm1, self.hp_ym1
        for i in range(len(mic_block)):
            ym1 = a * (ym1 + mic_block[i] - xm1)
            xm1 = mic_block[i]
            y[i] = ym1
        self.hp_xm1, self.hp_ym1 = xm1, ym1

        # downward expander: near the floor -> pull down to nr_floor; loud -> fully open
        r = rms / (self.noise_floor + 1e-9)
        if r >= NR_OPEN_RATIO:
            target = 1.0
        elif r <= NR_SHUT_RATIO:
            target = self.nr_floor
        else:
            frac = (r - NR_SHUT_RATIO) / (NR_OPEN_RATIO - NR_SHUT_RATIO)
            target = self.nr_floor + frac * (1.0 - self.nr_floor)
        alpha = self.nr_attack_a if target > self.nr_gain else self.nr_release_a
        g0 = self.nr_gain
        g1 = g0 + (target - g0) * alpha
        self.nr_gain = g1
        return y * np.linspace(g0, g1, len(mic_block), dtype=np.float32)

    def _targets(self):
        if self.talking:
            music = self.base_music if self.on_speech == "pause" else self.duck_level
            return music, self.mic_gain_talk
        return self.base_music, self.base_mic

    # ---- live keyboard control ----
    def handle_key(self, c):
        step = 0.05
        if c in "+=":
            self.volume = min(2.0, self.volume + step)
        elif c == "-":
            self.volume = max(0.0, self.volume - step)
        elif c == "]":
            self.room_trim = min(2.0, self.room_trim + step)
        elif c == "[":
            self.room_trim = max(0.0, self.room_trim - step)
        elif c == ".":
            self.music_trim = min(2.0, self.music_trim + step)
        elif c == ",":
            self.music_trim = max(0.0, self.music_trim - step)
        elif c == "m":
            if self._muted_vol is None:
                self._muted_vol, self.volume = self.volume, 0.0
            else:
                self.volume, self._muted_vol = self._muted_vol, None
        elif c in "qQ":
            self.stop = True

    def callback(self, indata, outdata, frames, time, status):
        if status:
            self.xruns += 1

        mic = indata[:, self.mic_ch].astype(np.float32)
        rms = self._track_level(mic)
        self._update_state(mic, rms)
        clean_mic = self._denoise(mic, rms)   # VAD runs on raw mic; output uses cleaned mic

        music_target, mic_target = self._targets()
        alpha = self.attack_a if self.talking else self.release_a
        m0, v0 = self.music_gain, self.mic_gain
        m1 = m0 + (music_target - m0) * alpha
        v1 = v0 + (mic_target - v0) * alpha
        music_ramp = np.linspace(m0, m1, frames, dtype=np.float32)
        mic_ramp   = np.linspace(v0, v1, frames, dtype=np.float32)
        self.music_gain, self.mic_gain = m1, v1

        music_l = indata[:, self.music_ch[0]].astype(np.float32)
        music_r = indata[:, self.music_ch[1]].astype(np.float32)
        voice = clean_mic * mic_ramp * self.room_trim

        out_l = music_l * music_ramp * self.music_trim + voice
        out_r = music_r * music_ramp * self.music_trim + voice

        # spatial: narrow the stereo width so it feels less "inside the head", more "in the room"
        if self.spatial > 0:
            mid = 0.5 * (out_l + out_r)
            side = 0.5 * (out_l - out_r) * (1.0 - self.spatial)
            out_l, out_r = mid + side, mid - side

        out_l *= self.volume
        out_r *= self.volume
        outdata[:, 0] = np.clip(out_l, -1.0, 1.0)
        outdata[:, 1] = np.clip(out_r, -1.0, 1.0)

        self._log_counter += 1
        if self._log_counter % 12 == 0:
            state = "🗣  TALK  " if self.talking else ("🌿 ambient" if self.mode == "ambient" else "🎵 music  ")
            xr = f" xrun {self.xruns}" if self.xruns else ""
            print(f"\r{state}  vol {self.volume:0.2f}  music {self.music_trim:0.2f}  room {self.room_trim:0.2f}"
                  f"  | rms {self.last_rms:0.3f} floor {self.noise_floor:0.3f}{xr}   ",
                  end="", flush=True)

    def run(self):
        print(f"\nInput  device #{self.in_dev}: {sd.query_devices(self.in_dev)['name']!r}")
        print(f"Output device #{self.out_dev}: {sd.query_devices(self.out_dev)['name']!r}")
        print(f"Mode: {self.mode}   on-speech: {self.on_speech}   spatial: {self.spatial}"
              f"   vad: {self.vad_aggr}   gate: {self.gate_ratio}")
        if self.on_speech == "pause" and (not self.player or not self.player.enabled):
            print("⚠  --on-speech pause needs `nowplaying-cli` (brew install nowplaying-cli); "
                  "falling back to duck.")
            self.on_speech = "duck"
        print(KeyControl.HELP)
        print("\nRunning. Talk near your mic to test.\n")
        KeyControl(self).start()
        with sd.Stream(device=(self.in_dev, self.out_dev),
                       samplerate=SAMPLE_RATE, blocksize=BLOCK_FRAMES, dtype="float32",
                       channels=(max(self.mic_ch, *self.music_ch) + 1, 2),
                       latency=LATENCY, callback=self.callback):
            try:
                while not self.stop:
                    sd.sleep(100)
            except KeyboardInterrupt:
                pass
        if self.player:
            self.player.send("play")   # don't leave the music paused
        print("\n\nStopped.")


def main():
    p = argparse.ArgumentParser(description="Listening modes for wired earphones (macOS).")
    p.add_argument("--list", action="store_true", help="list audio devices and exit")
    p.add_argument("--mode", choices=["voice", "ambient"], default="voice",
                   help="voice=Conversation Awareness, ambient=always-on room blend")
    p.add_argument("--on-speech", choices=["duck", "pause"], default="duck",
                   help="when someone talks: duck the music, or pause the player")
    p.add_argument("--spatial", type=float, default=0.0,
                   help="0 (full stereo) .. 1 (mono/centered); ~0.3 feels 'in the room'")
    p.add_argument("--volume", type=float, default=1.0, help="starting master volume (0..2)")
    p.add_argument("--in-device", type=int, default=None, help="input device index (the aggregate)")
    p.add_argument("--out-device", type=int, default=None, help="output device index (your earphones)")
    p.add_argument("--music-ch", type=int, nargs=2, default=list(MUSIC_CH))
    p.add_argument("--mic-ch", type=int, default=MIC_CH)
    p.add_argument("--duck", type=float, default=DUCK_LEVEL, help="music level while talking (0..1)")
    p.add_argument("--mic-gain", type=float, default=MIC_GAIN_TALK, help="passthrough gain while talking")
    p.add_argument("--vad", type=int, default=VAD_AGGRESSIVENESS, choices=[0, 1, 2, 3])
    p.add_argument("--gate", type=float, default=GATE_RATIO,
                   help="speech must be this * noise floor to count (higher = ignores more noise)")
    p.add_argument("--denoise", type=float, default=0.7,
                   help="room-passthrough hiss removal 0 (off/raw) .. 1 (max); ambient mode")
    args = p.parse_args()

    if args.list:
        list_devices()
        return

    in_dev = args.in_device
    if in_dev is None:
        in_dev = find_device(AGG_NAME_HINT, want_input=True) or find_aggregate_input()
    if in_dev is None:
        print("Could not auto-find the aggregate input (need a >=3-channel input device).")
        print("Run  python transparency.py --list  and pass --in-device / --out-device.\n")
        list_devices()
        sys.exit(1)

    out_dev = args.out_device
    if out_dev is None:
        for i, d in enumerate(sd.query_devices()):
            name = d["name"].lower()
            if d["max_output_channels"] >= 2 and "blackhole" not in name and \
               ("headphone" in name or "earphone" in name):
                out_dev = i
                break
    if out_dev is None:
        print("Could not auto-find your earphones output. Pass --out-device (see --list).\n")
        list_devices()
        sys.exit(1)

    Transparency(
        in_dev=in_dev, out_dev=out_dev,
        music_ch=tuple(args.music_ch), mic_ch=args.mic_ch,
        mode=args.mode, on_speech=args.on_speech,
        duck_level=args.duck, mic_gain_talk=args.mic_gain,
        spatial=max(0.0, min(1.0, args.spatial)), vad_aggr=args.vad,
        gate_ratio=args.gate, volume=max(0.0, min(2.0, args.volume)),
        denoise=max(0.0, min(1.0, args.denoise)),
    ).run()


if __name__ == "__main__":
    main()
