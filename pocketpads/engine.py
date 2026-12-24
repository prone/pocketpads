"""PocketPads audio engine: sample pads, step sequencer, effects, SDL audio output.

How it fits together
--------------------
* A Pad "bakes" its sample: trim, reverse, pitch, filter and fades are applied once, when a setting
  changes, into a ready-to-play buffer. Playing a pad is then just adding slices of that buffer.
* Engine.render(n) produces n stereo frames: it starts voices for sequencer steps and note repeats at
  their exact sample positions, mixes the voices, runs the shared delay and reverb, then the whole-mix
  performance effects and a soft limiter.
* A background thread (Engine._run) calls render() and queues the result to SDL2 through ctypes.

Threads
-------
The UI thread and the audio thread share this object. The rules that keep that safe:
* The UI may assign simple settings directly (pad.vol, engine.bpm, pattern steps, a new pad.buf).
  Each is a single reference swap, and a voice keeps its own reference to the buffer it started with.
* The song chain is a list the UI edits; the audio thread takes a snapshot of it at each bar.
* `on_note`, if set, is called on the audio thread for each pad that plays; it must only queue.
* Anything that changes the audio thread's own state (voices, held repeats, transport) goes through
  the `cmds` queue: use trigger(), hold(), release(), note_off(), play(), stop(), preview().
* bake() never modifies a buffer in place; it builds a new one and swaps it in.

Units: pitch in semitones, fine in cents, filt -100..100 (negative low-pass, positive high-pass),
stretch in percent of the original length,
fin/fout (fade in/out) in milliseconds, start/end as fractions of the file, sends 0..1.
"""
import ctypes
import glob
import json
import math
import os
import shutil
import re
import struct
import sys
import threading
import time
import traceback
from collections import deque

import numpy as np

SR = 44100
BLOCK = 512
BANK = 16                            # pads shown at once
NBANKS = 4
NPADS = BANK * NBANKS                # 64 pads in all
NPAT = 8
PAT_NAMES = "ABCDEFGH"
MIN_STEPS, MAX_STEPS = 16, 128
SONG_SLOTS = 64                      # longest pattern chain
NOTE_RANGE = 24                      # a step can play up to two octaves above or below the pad's pitch
VARIANT_MAX_BYTES = 48 * 1024 * 1024   # most memory one pad's note copies may use
VARIANT_MAX_SECONDS = 12             # pads longer than this ignore step notes (each note keeps its own copy)
FADE = 256
HEADROOM = 0.7
KNEE = 0.7
MAX_VOICES = 32
APP_DIR = os.path.dirname(os.path.abspath(__file__))
# Where the user's own files live: projects, samples, settings. Beside the program everywhere but Android,
# where the program's folder is emptied by every update, so they get a folder of their own next to it.
if "ANDROID_ARGUMENT" in os.environ and os.environ.get("ANDROID_PRIVATE"):
    DATA_DIR = os.path.join(os.environ["ANDROID_PRIVATE"], "pocketpads-data")
    if not os.path.isdir(DATA_DIR):
        os.makedirs(DATA_DIR, exist_ok=True)
        for _name in ("projects", "samples", "state.json", "buttons.json"):     # from before this folder existed
            _old = os.path.join(APP_DIR, _name)
            try:
                if os.path.isdir(_old):
                    shutil.copytree(_old, os.path.join(DATA_DIR, _name))
                elif os.path.isfile(_old):
                    shutil.copy2(_old, DATA_DIR)
            except OSError:
                pass
elif sys.platform == "ios":
    # The program's folder is read-only on an iPad; Documents is the app's own, and shows in the Files app.
    DATA_DIR = os.path.join(os.path.expanduser("~"), "Documents")
    os.makedirs(DATA_DIR, exist_ok=True)
elif os.environ.get("PP_DATA"):
    # The Mac and Windows apps: the program is sealed inside the app, so the user's files get a folder of their own.
    DATA_DIR = os.environ["PP_DATA"]
    os.makedirs(DATA_DIR, exist_ok=True)
else:
    DATA_DIR = APP_DIR
_RAMP = np.linspace(1.0, 0.0, FADE, dtype=np.float32)

# Musical lengths, in sequencer steps (one step is a sixteenth note).
RATES = [("1/4", 4.0), ("1/8", 2.0), ("1/8T", 4 / 3), ("1/16", 1.0), ("1/16T", 2 / 3), ("1/32", 0.5)]
DELAY_TIMES = [("1/16", 1.0), ("1/8", 2.0), ("1/8 DOT", 3.0), ("1/4", 4.0)]
STUTTERS = [("1/8", 2.0), ("1/16", 1.0), ("1/32", 0.5)]
CHOKE_GROUPS = 4
# Lo-fi, per pad: fewer bits adds grit and noise, a lower sample rate adds the dull, ringing top of old samplers.
CRUSH_BITS = [0, 12, 10, 8, 6, 4]            # 0 = off
CRUSH_RATES = [1, 2, 4, 8, 16]               # divide the sample rate by this (1 = off)
COMP_RATIO = 4.0
ONESHOT, HOLD, LOOP = 0, 1, 2
MODES = ["ONE-SHOT", "HOLD", "LOOP"]
# A pad can play its sound as a chord: these are the notes added above the root, in semitones.
# Projects store the position in this list, so add new chords at the end.
CHORDS = [("OFF", ()), ("MAJOR", (4, 7)), ("MINOR", (3, 7)), ("7TH", (4, 7, 10)), ("MAJOR 7", (4, 7, 11)),
          ("MINOR 7", (3, 7, 10)), ("SUS 2", (2, 7)), ("SUS 4", (5, 7)), ("DIM", (3, 6)), ("POWER", (7, 12)),
          ("OCTAVE", (12,))]
CHORD_UPPER = 0.7                    # the added notes sit a little under the root
CHORD_MAX_SECONDS = 20               # longer sounds are left as single notes (each chord note is rendered whole)
FITS = [("1 BEAT", 1), ("2 BEATS", 2), ("1 BAR", 4), ("2 BARS", 8), ("4 BARS", 16)]
EXPORT_MAX_SECONDS = 300             # longest export; about 100 MB of audio in memory while it is written
MAX_CAPTURE_BLOCKS = 60 * 44100 // 512      # resampling stops collecting after a minute
MAX_WAV_BYTES = 256 * 1024 * 1024    # largest file load_wav will read
MAX_BAKE_SECONDS = 240               # longest playable buffer a pad may hold (pitching down stretches it)
STRETCH_WIN = 1024                   # time-stretch window, samples (23 ms)
STRETCH_MIN, STRETCH_MAX = 50.0, 200.0   # allowed stretch, percent of the original length
HSIZE = 1 << 17          # master history for stutter / tape stop (about 3 s)
TAPS = 127               # master filter length
_HAM = np.hamming(TAPS)
_ARANGE = {}


def _ar(n):
    a = _ARANGE.get(n)
    if a is None:
        a = _ARANGE[n] = np.arange(n)
    return a


def fft_filter(seg, amount):
    """One-knob filter for a pad: negative closes a low-pass, positive raises a high-pass."""
    if abs(amount) < 0.01:
        return seg
    n = len(seg)
    size = 1 << max(8, (n + 4096 - 1).bit_length())      # room for the filter to ring out instead of wrapping round
    f = np.fft.rfftfreq(size, 1.0 / SR)
    if amount < 0:
        fc = 18000.0 * (120.0 / 18000.0) ** (-amount)
        h = 1.0 / np.sqrt(1.0 + (f / fc) ** 8)
    else:
        fc = 30.0 * (6000.0 / 30.0) ** amount
        h = 1.0 / np.sqrt(1.0 + (fc / np.maximum(f, 1e-3)) ** 8)
    out = np.empty_like(seg)
    for c in range(seg.shape[1]):
        out[:, c] = np.fft.irfft(np.fft.rfft(seg[:, c], size) * h, size)[:n]
    return out


def _kernel(fc, highpass):
    m = np.arange(TAPS) - (TAPS - 1) / 2
    h = np.sinc(2.0 * fc / SR * m) * _HAM
    h /= h.sum()
    if highpass:
        h = -h
        h[(TAPS - 1) // 2] += 1.0
    return h.astype(np.float32)


class Delay:
    """Tempo-synced ping-pong delay on a shared send bus."""
    SIZE = 1 << 17

    def __init__(self):
        self.ring = np.zeros((self.SIZE, 2), np.float32)
        self.w = 0
        self.prev = np.zeros(2, np.float32)
        self.tail = 0

    def process(self, inp, n, d, fb):
        if inp is None and self.tail <= 0:
            return None
        mask = self.SIZE - 1
        ar = _ar(n)
        rd = self.ring[(self.w - d + ar) & mask]
        damp = np.empty_like(rd)
        damp[1:] = 0.65 * rd[1:] + 0.35 * rd[:-1]
        damp[0] = 0.65 * rd[0] + 0.35 * self.prev
        self.prev = rd[-1].copy()
        wr = damp[:, ::-1] * fb
        if inp is not None:
            wr[:, 0] += inp.sum(axis=1) * 0.6
            repeats = np.log(1e-3) / np.log(min(0.95, max(0.05, fb)))
            self.tail = int(min(6000, (repeats + 1) * d / n + 2))
        else:
            self.tail -= 1
            if self.tail <= 0:
                self.ring.fill(0)
                self.prev[:] = 0
        self.ring[(self.w + ar) & mask] = wr
        self.w = (self.w + n) & mask
        return rd


class Reverb:
    """Eight-line feedback delay network: a dense tail from a few vector operations per block."""
    LENS = np.array([1117, 1361, 1559, 1733, 1933, 2137, 2339, 2543])
    SIZE = 4096

    def __init__(self):
        self.ring = np.zeros((8, self.SIZE), np.float32)
        self.w = 0
        self.prev = np.zeros(8, np.float32)
        self.tail = 0
        self.signs = np.array([1, -1, 1, -1, -1, 1, -1, 1], np.float32)[:, None]
        self.rows = np.arange(8)[:, None]

    def process(self, inp, n, t60):
        if inp is None and self.tail <= 0:
            return None
        mask = self.SIZE - 1
        ar = _ar(n)
        rd = self.ring[self.rows, (self.w - self.LENS[:, None] + ar[None, :]) & mask]
        damp = np.empty_like(rd)
        damp[:, 1:] = 0.7 * rd[:, 1:] + 0.3 * rd[:, :-1]
        damp[:, 0] = 0.7 * rd[:, 0] + 0.3 * self.prev
        self.prev = rd[:, -1].copy()
        g = (10.0 ** (-3.0 * self.LENS / (SR * t60))).astype(np.float32)[:, None]
        wr = (damp - 0.25 * damp.sum(axis=0)) * g
        if inp is not None:
            wr += (inp.sum(axis=1) * 0.25)[None, :] * self.signs
            self.tail = int(t60 * SR / n) + 4
        else:
            self.tail -= 1
            if self.tail <= 0:
                self.ring.fill(0)
                self.prev[:] = 0
        self.ring[self.rows, (self.w + ar[None, :]) & mask] = wr
        self.w = (self.w + n) & mask
        out = np.empty((n, 2), np.float32)
        out[:, 0] = rd[0::2].sum(axis=0)
        out[:, 1] = rd[1::2].sum(axis=0)
        return out * 0.3


# ---------------------------------------------------------------- WAV files
def _onsets(mono):
    """Sample positions where a hit starts: the level jumps to at least twice what came just before."""
    size = 220                                        # 5 ms
    frames = len(mono) // size
    if frames < 8:
        return []
    # Look at the sample-to-sample change as well as the level: that brings out a hi-hat or snare
    # arriving on top of a loud bass note, which the level alone would hide.
    edge = np.abs(np.diff(mono, prepend=mono[:1]))
    found = set()
    for sig in (np.abs(mono), edge):
        env = sig[:frames * size].reshape(frames, size).max(axis=1)
        csum = np.concatenate(([0.0], np.cumsum(env, dtype=np.float64)))
        idx = np.arange(frames)
        lo = np.maximum(0, idx - 4)
        before = (csum[idx] - csum[lo]) / np.maximum(1, idx - lo)
        for f in np.nonzero((env > 0.05 * float(env.max())) & (env > 1.7 * before + 1e-6))[0]:
            near = edge[f * size:(f + 3) * size]         # the attack itself is the steepest point close by
            found.add(f * size + int(np.argmax(near > 0.5 * near.max())))
    out = []
    for at in sorted(found):
        if not out or at - out[-1] > 1764:            # hits closer than 40 ms count as one
            out.append(at)
    return out


def time_stretch(a, factor):
    """Make audio `factor` times as long without changing its pitch.

    Overlap-add with a search (WSOLA): the output is built from overlapping 23 ms windows of the input.
    Windows are taken closer together or further apart than they are laid down, and each is nudged by
    up to 12 ms to where it lines up best with the audio already written, so waveforms join without
    phase cancellation.

    Plain WSOLA doubles or drops drum hits, so hits are found first and handled separately: each one is
    copied across untouched at its exact new time, and only the sound between hits is stretched.
    Long sustained notes can still turn slightly grainy at large settings.
    """
    n = len(a)
    n_out = max(2, int(round(n * factor)))
    if abs(factor - 1.0) < 1e-3 or n < 4 * STRETCH_WIN:
        return resample(a, n / n_out) if n_out != n else a
    win, hop, tol = STRETCH_WIN, STRETCH_WIN // 2, STRETCH_WIN // 2
    pad = tol + hop                      # x[pad] is the first input sample; out[hop] is the first output sample
    x = np.concatenate([np.zeros((pad, a.shape[1]), np.float32), a,
                        np.zeros((2 * win + tol, a.shape[1]), np.float32)])
    mono = x.sum(axis=1)
    hits = _onsets(mono)
    w = np.hanning(win + 1)[:win].astype(np.float32)[:, None]      # these overlap to exactly 1.0
    frames = n_out // hop + 3
    out = np.zeros((frames * hop + win, a.shape[1]), np.float32)
    last = pad + n                       # highest allowed read position
    pos = tol                            # where the previous window was read from
    out[:win] += x[pos:pos + win] * w
    j, lock_end, floor = 0, -1, 0        # next hit, end of the untouched copy, earliest position allowed
    while j < len(hits) and hits[j] < pos + win:
        j, lock_end, floor = j + 1, hits[j] + win, hits[j] + hop // 2
    for k in range(1, frames):
        t = k * hop
        hit = hits[j] if j < len(hits) else None
        if pos + hop <= lock_end:        # still copying a hit across unchanged
            pos += hop
        elif hit is not None and (hit - pad) * factor + hop - t < win:
            # The hit belongs in this window: read from exactly where it lands on time.
            pos = max(0, hit - max(0, int((hit - pad) * factor + hop - t)))
            j, lock_end, floor = j + 1, hit + win, hit + hop // 2
        else:
            ceiling = last if hit is None else max(floor, hit - win)   # never reach into the next hit early
            ideal = pad + int((t - hop) / factor)
            follow = min(last, pos + hop)                              # what would come next unstretched
            lo = min(max(ideal - tol, floor), ceiling)
            hi = min(max(ideal + tol, lo), ceiling)
            if hi > lo:
                match = np.correlate(mono[lo:hi + win], mono[follow:follow + win], "valid")
                pos = lo + int(np.argmax(match))
            else:
                pos = lo
        pos = min(pos, last)
        out[t:t + win] += x[pos:pos + win] * w
    return out[hop:hop + n_out]


def resample(a, ratio):
    """Linear resample of an (n, 2) float array; ratio > 1 shortens it."""
    n = len(a)
    n_out = max(2, int(n / ratio))
    out = np.empty((n_out, a.shape[1]), np.float32)
    step = 1 << 18                       # work in pieces so a long sample never needs huge temporaries
    for lo in range(0, n_out, step):
        pos = np.arange(lo, min(n_out, lo + step), dtype=np.float64) * ratio
        i0 = np.minimum(pos.astype(np.int64), n - 1)
        i1 = np.minimum(i0 + 1, n - 1)
        frac = (pos - i0).astype(np.float32)[:, None]
        out[lo:lo + len(pos)] = a[i0] + (a[i1] - a[i0]) * frac
    return out


def load_wav(path, max_seconds=180):
    """Read a PCM or float WAV into an (n, 2) float32 array at SR."""
    if not os.path.isfile(path):         # never block on a device node or pipe named in a project file
        raise ValueError("not a file")
    with open(path, "rb") as f:
        data = f.read(MAX_WAV_BYTES)
    if data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise ValueError("not a WAV file")
    pos, fmt, pcm = 12, None, None
    while pos + 8 <= len(data):
        cid = data[pos:pos + 4]
        size = struct.unpack("<I", data[pos + 4:pos + 8])[0]
        if cid == b"data" and (size == 0 or pos + 8 + size > len(data)):
            body = data[pos + 8:]
        else:
            body = data[pos + 8:pos + 8 + size]
        if cid == b"fmt ":
            fmt = body
        elif cid == b"data":
            pcm = body
        pos += 8 + size + (size & 1)
    if fmt is None or pcm is None or len(fmt) < 16:
        raise ValueError("WAV has no audio data")
    tag, ch, rate, _, _, bits = struct.unpack("<HHIIHH", fmt[:16])
    if tag == 0xFFFE and len(fmt) >= 26:
        tag = struct.unpack("<H", fmt[24:26])[0]
    if ch < 1 or rate < 1:
        raise ValueError("bad WAV header")
    pcm = pcm[:rate * max_seconds * ch * (bits // 8)]
    if tag == 1 and bits == 8:
        a = (np.frombuffer(pcm, np.uint8).astype(np.float32) - 128.0) / 128.0
    elif tag == 1 and bits == 16:
        a = np.frombuffer(pcm[:len(pcm) // 2 * 2], "<i2").astype(np.float32) / 32768.0
    elif tag == 1 and bits == 24:
        b = np.frombuffer(pcm[:len(pcm) // 3 * 3], np.uint8).reshape(-1, 3).astype(np.int32)
        v = b[:, 0] | (b[:, 1] << 8) | (b[:, 2] << 16)
        v = np.where(v >= 1 << 23, v - (1 << 24), v)
        a = v.astype(np.float32) / 8388608.0
    elif tag == 1 and bits == 32:
        a = np.frombuffer(pcm[:len(pcm) // 4 * 4], "<i4").astype(np.float32) / 2147483648.0
    elif tag == 3 and bits == 32:
        a = np.frombuffer(pcm[:len(pcm) // 4 * 4], "<f4").astype(np.float32)
    elif tag == 3 and bits == 64:
        a = np.frombuffer(pcm[:len(pcm) // 8 * 8], "<f8").astype(np.float32)
    else:
        raise ValueError("unsupported WAV format (%d, %d-bit)" % (tag, bits))
    a = a[:len(a) // ch * ch].reshape(-1, ch)
    if ch == 1:
        a = np.repeat(a, 2, axis=1)
    elif ch > 2:
        a = a[:, :2]
    if len(a) < 2:
        raise ValueError("WAV is empty")
    if rate != SR:
        a = resample(a, rate / SR)
    # A float WAV can carry NaN or infinity, which would ring round the delay and reverb for ever.
    a = np.clip(np.nan_to_num(a, nan=0.0, posinf=1.0, neginf=-1.0), -8.0, 8.0)
    return np.ascontiguousarray(a, np.float32)


class Spec(ctypes.Structure):
    """SDL's description of an audio device."""
    _fields_ = [("freq", ctypes.c_int), ("format", ctypes.c_uint16),
                ("channels", ctypes.c_uint8), ("silence", ctypes.c_uint8),
                ("samples", ctypes.c_uint16), ("padding", ctypes.c_uint16),
                ("size", ctypes.c_uint32), ("callback", ctypes.c_void_p),
                ("userdata", ctypes.c_void_p)]


def load_sdl():
    """The SDL2 library pygame itself uses, for the calls pygame does not offer (queued audio, recording)."""
    cands = []
    try:
        import pygame
        d = os.path.dirname(pygame.__file__)
        cands += glob.glob(os.path.join(d, ".dylibs", "libSDL2-2*.dylib"))
        cands += glob.glob(os.path.join(d, "..", "pygame.libs", "libSDL2-2*.so*"))
        cands += glob.glob(os.path.join(d, "SDL2.dll"))                 # Windows
        for base in (d, getattr(sys, "_MEIPASS", d)):                   # inside a packaged Mac or Windows app
            for pat in ("__dot__dylibs/libSDL2-2*.dylib", "libSDL2-2*.dylib", "SDL2.dll", "pygame/SDL2.dll"):
                cands += glob.glob(os.path.join(base, pat))
    except ImportError:
        pass
    cands += ["libSDL2-2.0.so.0", "libSDL2.so", "libSDL2.dylib", "SDL2.dll"]
    if sys.platform == "ios":                   # SDL is a framework inside the app there
        cands = [os.path.join(os.path.dirname(sys.executable), "Frameworks", "SDL2.framework", "SDL2"), None]
    sdl = None
    for c in cands:
        try:
            sdl = ctypes.CDLL(c)
            break
        except OSError:
            continue
    if sdl is None:
        raise RuntimeError("SDL2 library not found")
    sdl.SDL_InitSubSystem.argtypes = [ctypes.c_uint32]
    sdl.SDL_OpenAudioDevice.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.POINTER(Spec),
                                        ctypes.POINTER(Spec), ctypes.c_int]
    sdl.SDL_OpenAudioDevice.restype = ctypes.c_uint32
    sdl.SDL_DequeueAudio.argtypes = [ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32]
    sdl.SDL_DequeueAudio.restype = ctypes.c_uint32
    sdl.SDL_PauseAudioDevice.argtypes = [ctypes.c_uint32, ctypes.c_int]
    sdl.SDL_CloseAudioDevice.argtypes = [ctypes.c_uint32]
    sdl.SDL_GetError.restype = ctypes.c_char_p
    return sdl


class SdlRecorder:
    """Records the default microphone to a WAV file through SDL: the iPad, a Mac, Windows. It stands in for
    the handheld's arecord process, so it answers poll(), send_signal(), kill() and stderr.read()."""

    def __init__(self, path, seconds):
        self.path, self.seconds = path, seconds
        self.stderr, self.error, self.done = self, "", False
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        dev = sdl = None
        try:
            sdl = load_sdl()
            if sdl.SDL_InitSubSystem(0x10) != 0:
                raise RuntimeError("audio would not start")
            want, have = Spec(), Spec()
            want.freq, want.format, want.channels, want.samples = SR, 0x8010, 1, 1024
            dev = sdl.SDL_OpenAudioDevice(None, 1, ctypes.byref(want), ctypes.byref(have), 0)
            if not dev:
                raise RuntimeError("no microphone: %s" % sdl.SDL_GetError().decode("utf-8", "replace"))
            sdl.SDL_PauseAudioDevice(dev, 0)
            buf = ctypes.create_string_buffer(8192)
            size, limit = 0, int(self.seconds * SR) * 2
            with open(self.path, "wb") as f:
                head = lambda n: (b"RIFF" + struct.pack("<I", 36 + n) + b"WAVEfmt "
                                  + struct.pack("<IHHIIHH", 16, 1, 1, SR, SR * 2, 2, 16) + b"data" + struct.pack("<I", n))
                f.write(head(0))
                while size < limit and not self._stop.is_set():
                    n = sdl.SDL_DequeueAudio(dev, buf, min(len(buf), limit - size)) & ~1
                    if n:
                        f.write(buf.raw[:n])
                        f.flush()
                        size += n
                    else:
                        time.sleep(0.01)
                f.seek(0)
                f.write(head(size))
        except Exception as e:
            self.error = str(e) or type(e).__name__
        finally:
            if dev:
                sdl.SDL_CloseAudioDevice(dev)
            self.done = True

    def poll(self):
        return 0 if self.done else None

    def read(self):
        return self.error.encode("utf-8", "replace")

    def send_signal(self, _signal=None):
        self._stop.set()

    kill = send_signal


def write_wav(path, audio):
    """Write 16-bit PCM; a 1-D array is mono, an (n, 2) array is stereo."""
    ch = audio.shape[1] if getattr(audio, "ndim", 1) == 2 else 1
    size = len(audio) * ch * 2
    with open(path, "wb") as f:
        f.write(b"RIFF" + struct.pack("<I", 36 + size) + b"WAVEfmt ")
        f.write(struct.pack("<IHHIIHH", 16, 1, ch, SR, SR * 2 * ch, 2 * ch, 16))
        f.write(b"data" + struct.pack("<I", size))
        for lo in range(0, len(audio), 1 << 18):         # converted a piece at a time to keep memory flat
            f.write((np.clip(audio[lo:lo + (1 << 18)], -1, 1) * 32767).astype("<i2").tobytes())


def find_chops(raw, count=16):
    """Slice a recording at its hits. Returns (start, end) fractions, at most `count` of them.

    Finds moments where the level jumps, keeps the strongest ones, and runs each slice to the
    next hit. A recording with no clear hits is cut into equal pieces instead.
    """
    mono = np.abs(raw).max(axis=1) if raw.ndim == 2 else np.abs(raw)
    n = len(mono)
    hop = SR // 200                                   # 5 ms
    frames = n // hop
    if frames < 40:
        return [(0.0, 1.0)]
    env = mono[:frames * hop].reshape(frames, hop).max(axis=1)
    peak = float(env.max())
    if peak <= 0:
        return [(0.0, 1.0)]
    floor = max(peak * 0.02, float(np.percentile(env, 20)) * 2.0)
    loud = np.nonzero(env > floor)[0]
    first, last = (int(loud[0]), int(loud[-1]) + 1) if len(loud) else (0, frames)   # trim quiet ends
    csum = np.concatenate(([0.0], np.cumsum(env, dtype=np.float64)))
    idx = np.arange(frames)
    lo = np.maximum(0, idx - 8)
    before = (csum[idx] - csum[lo]) / np.maximum(1, idx - lo)      # mean level of the 40 ms before each frame
    rise = env / (before + floor)
    gap = 16                                          # hits at least 80 ms apart
    hits = []
    for i in np.argsort(-rise):
        if rise[i] < 1.8 or env[i] < floor * 2:
            continue
        if first <= i < last and all(abs(i - h) >= gap for h in hits):
            hits.append(int(i))
        if len(hits) >= count:
            break
    hits.sort()
    if len(hits) < 3:
        count = max(1, min(count, (last - first) // 50))   # no slice shorter than a quarter second
        edges = np.linspace(first, last, count + 1)
        return [(a * hop / n, z * hop / n) for a, z in zip(edges, edges[1:])]
    starts = [max(first, h - 1) for h in hits]        # 5 ms of lead-in keeps the attack
    ends = starts[1:] + [last]
    return [(a * hop / n, min(1.0, z * hop / n)) for a, z in zip(starts, ends)]


_cache = {}


def load_cached(path):
    """Load a WAV once and share it between pads (slices of one long sample cost no extra memory)."""
    st = os.stat(path)
    key = (os.path.abspath(path), st.st_mtime, st.st_size)
    hit = _cache.get(key)
    if hit is None:
        raw = load_wav(path)
        mono = np.abs(raw).max(axis=1)
        cols = 512
        pad_to = -(-len(mono) // cols) * cols
        peaks = np.pad(mono, (0, pad_to - len(mono))).reshape(cols, -1).max(axis=1)
        hit = _cache[key] = (raw, peaks)
    return hit


def prune_cache(pads):
    """Forget samples no pad uses any more."""
    used = {id(p.raw) for p in pads if p.raw is not None}
    for k in [k for k, v in _cache.items() if id(v[0]) not in used]:
        del _cache[k]


# ---------------------------------------------------------------- model
class Pad:
    def __init__(self, index):
        self.index = index
        self.notes_wanted = set()        # offsets the patterns use; survives clear() and reloads
        self.clear()

    def clear(self):
        self.name, self.path = "EMPTY", ""
        self.raw = self.buf = self.peaks = None
        self.variants = {}               # semitone offset -> buffer, for steps that play the pad at another note
        self._variant_src = None         # the baked buffer those copies were made from
        self.vol, self.pitch, self.start, self.end = 0.8, 0, 0.0, 1.0
        self.filt, self.dsend, self.rsend, self.choke = 0, 0.0, 0.0, 0
        self.fine, self.mode, self.rev, self.fin, self.fout = 0, 0, False, 0, 0
        self.stretch = 100.0             # length in percent, pitch unchanged
        self.crush, self.down = 0, 0     # lo-fi: indexes into CRUSH_BITS and CRUSH_RATES
        self.chord = 0                   # index into CHORDS; 0 plays the sound as it is
        self.mute = self.solo = False

    def copy_settings(self, other):
        for k in ("vol", "pitch", "fine", "start", "end", "filt", "dsend", "rsend", "choke", "mode", "rev", "fin", "fout", "stretch", "crush", "down", "chord"):
            setattr(self, k, getattr(other, k))

    def region_seconds(self):
        """Length of the trimmed sample at its original pitch, before any stretch."""
        return 0.0 if self.raw is None else (self.end - self.start) * len(self.raw) / SR

    def baked_seconds(self, pitch=None):
        """How long the playable sound is (or would be at another pitch), after stretch and pitch."""
        semis = (self.pitch if pitch is None else pitch) + self.fine / 100.0
        return self.region_seconds() * (self.stretch / 100.0) / 2.0 ** (semis / 12.0)

    def chord_fits(self):
        """False when the sound is too long to be made into a chord (it then plays as a single note)."""
        return self.baked_seconds() <= CHORD_MAX_SECONDS

    def load(self, path):
        self.raw, self.peaks = load_cached(path)
        self.path = path
        name = os.path.splitext(os.path.basename(path))[0].upper()
        self.name = re.sub(r"^\d{1,2}[ _-]+", "", name) or name     # drop "01 " style numbering, keep "808 KICK"
        self.bake()

    def bake(self):
        """Render the playable buffer: trim, reverse, stretch, pitch, filter, then fades."""
        if self.raw is None:
            self.buf = None
            return
        n = len(self.raw)
        a = max(0, min(int(self.start * n), n - 16))
        b = max(a + 16, int(self.end * n))
        seg = self.raw[a:b]
        if self.rev:
            seg = seg[::-1]
        ratio = 2.0 ** ((self.pitch + self.fine / 100.0) / 12.0)
        factor = self.stretch / 100.0
        seg = seg[:int(MAX_BAKE_SECONDS * SR * ratio / factor)]
        if abs(factor - 1.0) > 1e-3:
            seg = time_stretch(seg, factor)
        if self.pitch or self.fine:
            seg = resample(seg, ratio)
        notes = CHORDS[self.chord][1]
        if notes and len(seg) <= CHORD_MAX_SECONDS * SR:
            # A chord: the sound once more for each added note, a little quieter, on top of the root. The level
            # is then brought back so a chord is about as loud as the single note and does not hit the limiter.
            peak = float(np.abs(seg).max()) if len(seg) else 0.0
            out = seg.astype(np.float32, copy=True)
            for semis in notes:
                v = resample(seg, 2.0 ** (semis / 12.0))
                m = min(len(v), len(out))
                fo = min(441, m // 2)       # a higher note is shorter than the root: fade its end, or it clicks
                if fo:
                    v[m - fo:m] *= np.linspace(1, 0, fo, dtype=np.float32)[:, None]
                out[:m] += CHORD_UPPER * v[:m]
            out *= 1.0 / math.sqrt(1.0 + CHORD_UPPER * CHORD_UPPER * len(notes))
            top = float(np.abs(out).max()) if len(out) else 0.0
            if peak > 0 and top > 1.25 * peak:
                out *= 1.25 * peak / top
            seg = out
        seg = fft_filter(seg, self.filt / 100.0) if self.filt else seg.copy()
        k = CRUSH_RATES[self.down]
        if k > 1:                        # hold every k-th sample: the stepped, aliased sound of a low sample rate
            seg = np.repeat(seg[::k], k, axis=0)[:len(seg)]
        bits = CRUSH_BITS[self.crush]
        if bits:
            q = float(2 ** (bits - 1))
            seg = np.round(seg * q) / q
            seg = seg.astype(np.float32)
        fi = min(max(44, int(self.fin * SR / 1000)), len(seg) // 2)
        fo = min(max(220, int(self.fout * SR / 1000)), len(seg) // 2)
        seg[:fi] *= np.linspace(0, 1, fi, dtype=np.float32)[:, None]
        seg[-fo:] *= np.linspace(1, 0, fo, dtype=np.float32)[:, None]
        self.buf = seg
        self.set_variants(self.notes_wanted)

    def set_variants(self, offsets):
        """Keep a repitched copy of the baked sound for each semitone offset the patterns use."""
        self.notes_wanted = {n for n in offsets if n}
        buf, out, used = self.buf, {}, 0
        same = buf is self._variant_src
        if buf is not None and len(buf) <= VARIANT_MAX_SECONDS * SR:
            for n in sorted(self.notes_wanted, key=abs):
                v = self.variants.get(n) if same else None      # an unchanged sound keeps the copies it has
                if v is None:
                    if used > VARIANT_MAX_BYTES:                 # out of budget: this note plays at the pad's pitch
                        continue
                    v = resample(buf, 2.0 ** (n / 12.0))
                    fo = min(220, len(v) // 2)
                    v[-fo:] *= np.linspace(1, 0, fo, dtype=np.float32)[:, None]
                used += v.nbytes
                out[n] = v
        self._variant_src = buf
        self.variants = out              # one swap, so the audio thread never sees a half-built table

    def seconds(self):
        return 0.0 if self.buf is None else len(self.buf) / SR


NAME_MAX = 14                        # longest project name
NAME_CHARS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 -&'"


def clean_name(text):
    """A project name as it is kept: capitals, digits and a few marks, single spaces, at most NAME_MAX long."""
    kept = "".join(c for c in str(text or "").upper() if c in NAME_CHARS)
    return " ".join(kept.split())[:NAME_MAX].strip()


def new_pattern():
    """An empty pattern. steps: 0 off, 1 on, 2 accent. notes: semitones above the pad's own pitch."""
    return {"length": 16, "steps": [[0] * MAX_STEPS for _ in range(NPADS)],
            "notes": [[0] * MAX_STEPS for _ in range(NPADS)]}


def _rel(path):
    try:
        r = os.path.relpath(path, DATA_DIR)
        return path if r.startswith("..") else r
    except ValueError:
        return path


# ---------------------------------------------------------------- engine
class Engine:
    def __init__(self):
        self.pads = [Pad(i) for i in range(NPADS)]
        self.patterns = [new_pattern() for _ in range(NPAT)]
        self.cur_pat, self.pending_pat = 0, None
        self.song, self.song_on, self.song_pos = [], False, 0     # chain of pattern numbers; next slot to play
        self.bpm, self.swing, self.master = 120.0, 50.0, 0.8
        self.name = ""                   # the project's name; empty means it is known by its slot only
        self._comp_amt = 0.0
        self.comp, self._comp_gain = 0.0, 1.0      # master compressor amount 0..1, and its current gain
        self.delay_div, self.delay_fb, self.reverb_size = 1, 0.45, 0.4
        self.repeat_on, self.repeat_div, self.stutter_div = False, 3, 1
        self.delay, self.reverb = Delay(), Reverb()
        self.holds = {}
        self.cap = None
        self.on_note = None              # callback(pad, velocity, semitones) when a pad is played or sequenced
        self.perf = {"lp": False, "hp": False, "stutter": False, "tape": False}
        self.hist = np.zeros((HSIZE, 2), np.float32)
        self.hw = 0
        self._st_loop, self._st_pos, self._st_steps = None, 0, 0.0
        # Stick effects, set by the UI as plain numbers: how far each stick is pushed, 0 to 1
        # (fx_filt is -1 to 1: low-pass to the left, high-pass to the right).
        self.fx_filt = self.fx_echo = self.fx_verb = self.fx_fade = self.fx_crush = self.fx_stut = 0.0
        self.fx_tempo = self.fx_pan = 0.0       # -1 to 1 as well: slower / faster, left / right
        self.fx_tape = False
        self._fade_g, self._crush_amt, self._pan = 1.0, 0.0, 0.0
        self._fir_last, self._fir_fc = None, 0.0
        self._echo_g = self._verb_g = self._tempo_g = 0.0
        self._tape_pos, self._tape_rate, self._tape_was = None, 1.0, False
        self._fir_tail = np.zeros((TAPS - 1, 2), np.float32)
        self._fir_p, self._fir_hp, self._fir_on = 0.0, False, False
        self._bar_clock = 0.0
        self.playing = self.rec = False
        self.step = -1
        self.song_slot = 0               # chain slot now playing
        self.bars_played = 0             # patterns completed since play started
        self.voices = []
        self.cmds = deque()
        self.pad_flash = [0.0] * NPADS
        self.peak = 0.0
        self._clock = 0
        self._base = self._next_time = self._step_clock = 0.0
        self._next_step = 0
        self._skip = set()
        self.running = False
        self.sdl = self.dev = None
        # Blocks kept ready ahead of the sound card: each is 12 ms more between a hit and its sound. Three is
        # what a slow handheld needs to never run dry; PP_QUEUE sets another number.
        # A Retroid Pocket 4 Pro crackled with one and is clean with two.
        self.queue_blocks = max(1, int(os.environ.get("PP_QUEUE", 0) or (2 if "ANDROID_ARGUMENT" in os.environ else 3)))
        # Held by the audio thread while it renders a block. The screen code waits on it between
        # drawing steps (see breathe in main.py), so a block is rendered without the two threads
        # fighting over the interpreter, which on a handheld made blocks late and the sound crackle.
        self.gate = threading.Lock()
        self.underruns = 0
        self.render_errors, self.last_error = 0, ""
        self.max_render_ms = 0.0
        self.audio_error = ""

    # ----- control (called from the UI thread)
    def trigger(self, pad, vel=1.0, echo=True):
        """Play a pad now. echo=False keeps it off MIDI out (used for notes that came in over MIDI)."""
        self.cmds.append(("trig", pad, vel, echo))
        self.pad_flash[pad] = time.time()
        if self.playing and self.rec:
            sf = self.step_frames()
            latency = (self.queue_blocks + 1) * BLOCK
            k = int(round((self._clock - latency - self._step_clock) / sf))
            pat = self.patterns[self.cur_pat]
            target = (self.step + k) % pat["length"]
            if not pat["steps"][pad][target]:
                pat["notes"][pad][target] = 0
                pat["steps"][pad][target] = 1
            if k >= 1:
                self._skip.add((pad, target))

    def note_off(self, pad):
        """Fade out whatever this pad is playing (pad released in HOLD mode, or a preview stopped)."""
        self.cmds.append(("off", pad))

    def preview(self, pad, buf):
        """Play an arbitrary buffer through a pad's channel, e.g. a whole file while chopping live."""
        if getattr(buf, "ndim", 0) == 2 and buf.shape[1] == 2:
            self.cmds.append(("raw", pad, buf))

    def capture_start(self):
        self.cap = []

    def capture_stop(self):
        """Stop resampling; returns everything played since capture_start as an (n, 2) array."""
        blocks, self.cap = self.cap, None
        return np.concatenate(blocks) if blocks else np.zeros((0, 2), np.float32)

    def hold(self, pad):
        """Note repeat: keep retriggering this pad at the repeat rate until release()."""
        self.cmds.append(("hold", pad))
        self.pad_flash[pad] = time.time()

    def release(self, pad):
        self.cmds.append(("rel", pad))

    def play(self):
        self.cmds.append(("play",))

    def stop(self):
        self.cmds.append(("stop",))

    def toggle_play(self):
        self.stop() if self.playing else self.play()

    def select_pattern(self, index):
        if self.playing:
            self.pending_pat = None if index == self.cur_pat else index
        else:
            self.cur_pat, self.pending_pat = index, None

    def set_note(self, pat, pad, step, note):
        """Give one step a note, in semitones from the pad's pitch, and prepare the audio for it."""
        self.patterns[pat]["notes"][pad][step] = int(min(NOTE_RANGE, max(-NOTE_RANGE, note)))
        self.refresh_variants(pad)

    def refresh_variants(self, pad=None):
        """Make sure every note used in the patterns has audio ready (call after editing notes or loading)."""
        for i in (range(NPADS) if pad is None else (pad,)):
            used = {n for pat in self.patterns for n, on in zip(pat["notes"][i], pat["steps"][i]) if n and on}
            if used != self.pads[i].notes_wanted:
                self.pads[i].set_variants(used)

    def copy_pattern(self, src, dst):
        a = self.patterns[src]
        self.patterns[dst] = {"length": a["length"], "steps": [r[:] for r in a["steps"]],
                              "notes": [r[:] for r in a["notes"]]}

    def clear_pattern(self, index):
        fresh = new_pattern()
        fresh["length"] = self.patterns[index]["length"]
        self.patterns[index] = fresh         # swapped in complete, so the audio thread never sees a short one
        self.refresh_variants()

    def song_steps(self):
        """Total length of the song in steps (0 if the chain is empty)."""  # 16 steps = one bar
        return sum(self.patterns[i]["length"] for i in self.song)

    def step_frames(self):
        # fx_tempo is the stick's tempo bend: -1 is two thirds of the speed, +1 is half as fast again
        return SR * 60.0 / (self.bpm * 1.5 ** self.fx_tempo) / 4.0

    # ----- rendering (audio thread)
    def _start_voice(self, pad, vel, off, gate=None, buf=None, manual=False, note=None):
        p = self.pads[pad]
        if buf is None:
            buf = p.buf
        if buf is None:
            return
        group = p.choke
        was_looping = False
        for v in self.voices:
            if not v[5] and (v[3] == pad or (group and self.pads[v[3]].choke == group)):
                was_looping = was_looping or (v[3] == pad and v[9])
                v[5], v[6] = True, off
        own = buf is p.buf or bool(note)        # the pad's own sound (possibly at a step note), not a preview
        if manual and p.mode == LOOP and was_looping and own:
            return                      # played by hand, a looping pad is a switch: the second hit turns it off
        if p.mode != HOLD:
            gate = None
        if note is not None and self.on_note:
            self.on_note(pad, vel, note)        # tell MIDI out; it only queues, so this is safe here
        # A voice is a plain list for speed. Fields, by index:
        #   0 buf         the pad's baked audio            6 fade offset  where in the block the fade starts
        #   1 pos         next sample to play              7 delay send
        #   2 gain                                         8 reverb send
        #   3 pad         index of the owning pad          9 loop         wrap round at the end
        #   4 offset      start position inside the block 10 gate         frames left before a HOLD pad fades
        #   5 fading      being faded out                 11 fade done    samples of the fade already played
        self.voices.append([buf, 0, p.vol * vel, pad, off, False, 0, p.dsend, p.rsend,
                            p.mode == LOOP and own, gate, 0])
        if len(self.voices) > MAX_VOICES:
            # Too many at once: fade the oldest out rather than cutting it dead, which clicks. A fading voice
            # lasts a few milliseconds more, so the list may run a little over for one block.
            for v in self.voices:
                if not v[5]:
                    v[5], v[6] = True, off
                    break
            if len(self.voices) > MAX_VOICES + 16:
                self.voices.pop(0)

    def render(self, n):
        out = np.zeros((n, 2), np.float32)
        while self.cmds:
            c = self.cmds.popleft()
            if c[0] == "trig":
                self._start_voice(c[1], c[2], 0, manual=True, note=0 if c[3] else None)
            elif c[0] == "relall":
                self.holds.clear()
            elif c[0] == "off":
                for v in self.voices:
                    if v[3] == c[1] and not v[5]:
                        v[5], v[6] = True, 0
            elif c[0] == "raw":
                self._start_voice(c[1], 1.0, 0, buf=c[2])
            elif c[0] == "hold":
                iv = self.step_frames() * RATES[self.repeat_div][1]
                if self.playing:
                    k = np.ceil((self._clock - self._bar_clock) / iv)
                    self.holds[c[1]] = self._bar_clock + k * iv
                else:
                    self.holds[c[1]] = float(self._clock)
            elif c[0] == "rel":
                self.holds.pop(c[1], None)
            elif c[0] == "play":
                self.playing = True
                self._base = self._next_time = self._bar_clock = float(self._clock)
                self._next_step = 0
                self.song_pos = self.bars_played = 0
                self._skip.clear()
            elif c[0] == "stop":
                for v in self.voices:           # looping pads stop with the beat
                    if v[9] and not v[5]:
                        v[5], v[6] = True, 0
                self.playing = False
                self.step = -1
                self.pending_pat = None
        end = self._clock + n
        if self.holds:
            sf = self.step_frames()
            iv = sf * RATES[self.repeat_div][1]
            for pad in list(self.holds):
                t = self.holds[pad]
                while t < end:
                    self._start_voice(pad, 1.0, max(0, int(t - self._clock)), note=0)
                    self.pad_flash[pad] = time.time()
                    if self.playing and self.rec:
                        pat = self.patterns[self.cur_pat]
                        k = int(round((t - self._bar_clock) / sf))
                        st = k % pat["length"]
                        if not pat["steps"][pad][st]:
                            pat["notes"][pad][st] = 0
                            pat["steps"][pad][st] = 1
                        if self._bar_clock + k * sf >= self._base - 2:
                            self._skip.add((pad, st))
                    t += iv
                self.holds[pad] = t
        if self.playing:
            while self._next_time < end:
                off = max(0, int(self._next_time - self._clock))
                st = self._next_step
                if st >= self.patterns[self.cur_pat]["length"]:     # the pattern was shortened under the playhead
                    st = 0
                song = tuple(self.song)                 # a snapshot: the UI may edit the chain at any moment
                if st == 0 and self.song_on and song:
                    # song mode: each pattern plays once, then the next
                    self.song_slot = self.song_pos % len(song)
                    self.cur_pat, self.pending_pat = song[self.song_slot] % NPAT, None
                    self.song_pos = (self.song_slot + 1) % len(song)
                elif st == 0 and self.pending_pat is not None:
                    self.cur_pat, self.pending_pat = self.pending_pat, None
                pat = self.patterns[self.cur_pat]
                length = pat["length"]
                if st >= length:
                    st = 0
                any_solo = any(p.solo for p in self.pads)
                now = time.time()
                for i in range(NPADS):
                    v = pat["steps"][i][st]
                    if not v:
                        continue
                    if (i, st) in self._skip:
                        self._skip.discard((i, st))
                        continue
                    p = self.pads[i]
                    if p.mute or (any_solo and not p.solo):
                        continue
                    note = pat["notes"][i][st]
                    self._start_voice(i, 1.0 if v == 1 else 1.3, off, gate=self.step_frames(),
                                      buf=p.variants.get(note) if note else None, note=note)
                    self.pad_flash[i] = now
                self.step = st
                self._step_clock = self._next_time
                if st == 0:
                    self._bar_clock = self._base
                sf = self.step_frames()
                self._base += sf
                nxt = (st + 1) % length
                if nxt == 0:
                    self.bars_played += 1
                self._next_step = nxt
                # MPC-style swing: 50% is straight, 66% is a triplet feel, 75% is the maximum.
                self._next_time = self._base + ((self.swing - 50.0) / 50.0 * sf if nxt % 2 else 0.0)
        dbus = rbus = None
        alive = []
        queue = list(self.voices)
        for v in queue:
            buf, pos, gain, _, off, fade, foff, ds, rs, loop, gate, done = v
            take = min(n - off, len(buf) - pos)
            if take <= 0:
                continue
            if gate is not None and not fade:
                if gate < n - off:              # a HOLD pad played by the sequencer ends after its step
                    fade, foff = True, off + int(gate)
                else:
                    v[10] = gate - (n - off)
            if fade:
                # Play up to the fade point, then as much of the ramp as fits; a fade that reaches the end
                # of the block carries on in the next one instead of being cut short (which clicks).
                pre = 0 if done else max(0, min(take, foff - off))
                m = max(0, min(take - pre, FADE - done))
                chunk = buf[pos:pos + pre + m] * gain
                if m > 0:
                    chunk[pre:] *= _RAMP[done:done + m, None]
                take = len(chunk)
                if done + m < FADE and pos + take < len(buf):
                    v[1], v[4], v[5], v[6], v[11] = pos + take, 0, True, 0, done + m
                    alive.append(v)
            else:
                chunk = buf[pos:pos + take] * gain
                v[1], v[4] = pos + take, 0
                if v[1] < len(buf):
                    alive.append(v)
                elif loop and off + take < n and len(buf) > 64:
                    queue.append([buf, 0, gain, v[3], off + take, False, 0, ds, rs, True, None, 0])
                elif loop and len(buf) > 64:
                    v[1] = 0
                    alive.append(v)
            out[off:off + take] += chunk
            if ds:
                if dbus is None:
                    dbus = np.zeros((n, 2), np.float32)
                dbus[off:off + take] += chunk * ds
            if rs:
                if rbus is None:
                    rbus = np.zeros((n, 2), np.float32)
                rbus[off:off + take] += chunk * rs
        self.voices = alive
        # Stick "throws": the whole mix into the delay or reverb. The amount glides across the block,
        # because the stick is only read 30 times a second and a stepped level crackles.
        e0, e1, v0, v1 = self._echo_g, self.fx_echo, self._verb_g, self.fx_verb
        self._echo_g, self._verb_g = e1, v1
        if e0 > 0.0 or e1 > 0.0:
            send = out * np.linspace(e0, e1, n, dtype=np.float32)[:, None]
            dbus = send if dbus is None else dbus + send
        if v0 > 0.0 or v1 > 0.0:
            send = out * np.linspace(v0, v1, n, dtype=np.float32)[:, None]
            rbus = send if rbus is None else rbus + send
        d = int(min(Delay.SIZE - n, max(n, self.step_frames() * DELAY_TIMES[self.delay_div][1])))
        wet = self.delay.process(dbus, n, d, self.delay_fb)
        if wet is not None:
            out += wet
        wet = self.reverb.process(rbus, n, 0.4 + 5.0 * self.reverb_size ** 2)
        if wet is not None:
            out += wet
        out *= self.master * HEADROOM
        self._perform(out, n)
        self._comp_amt += (self.comp - self._comp_amt) * 0.15       # glide, so switching it off does not jump
        if self._comp_amt < 1e-3:
            self._comp_amt = 0.0
        if self._comp_amt > 0.0 or self._comp_gain < 0.999:
            # Master compressor. The level is measured once per block and the gain glides to it, which lets
            # the front of each drum hit through (punch) and then pulls the body together (glue).
            amount = self._comp_amt
            thresh = 0.5 - 0.42 * amount
            pk = float(np.abs(out).max())
            target = (thresh + (pk - thresh) / COMP_RATIO) / pk if (amount > 0.0 and pk > thresh) else 1.0
            g0 = self._comp_gain
            g1 = target if target < g0 else g0 + (target - g0) * 0.08       # fast down, about 150 ms back up
            out *= np.linspace(g0, g1, n, dtype=np.float32)[:, None]
            out *= 1.0 + 1.3 * amount                                         # make up the lost level
            self._comp_gain = g1
        # Headroom keeps overlapping sounds clean; only real peaks get rounded off.
        mag = np.abs(out)
        over = mag > KNEE
        if over.any():
            out[over] = np.sign(out[over]) * (KNEE + (1 - KNEE) * np.tanh((mag[over] - KNEE) / (1 - KNEE)))
        self.peak = max(float(mag.max()), self.peak * 0.9)
        cap = self.cap                  # read once: the UI thread may set it to None at any moment
        if cap is not None and len(cap) < MAX_CAPTURE_BLOCKS:
            cap.append(out.copy())
        self._clock += n
        return out

    def _perform(self, out, n):
        """Hold-to-apply effects on the whole mix: stutter, tape stop, filter sweeps."""
        pf = self.perf
        mask = HSIZE - 1
        ar = _ar(n)
        self.hist[(self.hw + ar) & mask] = out
        deep = self.fx_stut
        if pf["stutter"] or deep > 0.0:
            # From the stick the loop gets shorter the further it is pushed: 2 steps down to a quarter step.
            steps = 2.0 * 0.5 ** min(3, int(deep * 4)) if deep > 0.0 else STUTTERS[self.stutter_div][1]
            old = None
            if self._st_loop is not None and steps != self._st_steps:
                old = self._st_loop[(self._st_pos + ar) % len(self._st_loop)]   # what the old loop would have played
            if self._st_loop is None or steps != self._st_steps:
                self._st_steps = steps
                length = int(max(256, min(HSIZE // 2, self.step_frames() * steps)))
                loop = self.hist[(self.hw + n - length + np.arange(length)) & mask].copy()
                f = min(64, length // 4)
                loop[:f] *= np.linspace(0, 1, f, dtype=np.float32)[:, None]
                loop[-f:] *= np.linspace(1, 0, f, dtype=np.float32)[:, None]
                self._st_loop, self._st_pos = loop, 0
            length = len(self._st_loop)
            out[:] = self._st_loop[(self._st_pos + ar) % length]
            if old is not None:             # changing the loop length glides instead of jumping
                r = np.linspace(0, 1, n, dtype=np.float32)[:, None]
                out[:] = old * (1 - r) + out * r
            self._st_pos = (self._st_pos + n) % length
        else:
            self._st_loop = None
        if pf["tape"] or self.fx_tape:
            if self._tape_pos is None:
                self._tape_pos, self._tape_rate = float(self.hw), 1.0
            rates = np.maximum(0.0, self._tape_rate - (ar + 1) / (0.7 * SR))
            pos = self._tape_pos + np.cumsum(rates)
            i0 = np.floor(pos).astype(np.int64)
            fr = (pos - i0).astype(np.float32)[:, None]
            a = self.hist[i0 & mask]
            out[:] = (a + (self.hist[(i0 + 1) & mask] - a) * fr) * np.minimum(1.0, rates * 6.0).astype(np.float32)[:, None]
            self._tape_pos, self._tape_rate = float(pos[-1]), float(rates[-1])
            self._tape_was = True
        elif self._tape_was:
            self._tape_pos, self._tape_was = None, False
            out *= np.linspace(0, 1, n, dtype=np.float32)[:, None]
        self.hw = (self.hw + n) & mask
        # filter sweep: closes while held, springs back on release
        held = pf["lp"] or pf["hp"]
        if held and self._fir_p <= 0:
            self._fir_hp = bool(pf["hp"])
        step = n / SR
        af = self.fx_filt
        if af and not held:             # from the stick the filter follows the push instead of sweeping by itself
            if self._fir_p <= 0:
                self._fir_hp = af > 0
            target = abs(af) if (af > 0) == self._fir_hp else 0.0      # crossing over: open up first, then flip
            move = step / 0.08
            self._fir_p = min(target, self._fir_p + move) if self._fir_p < target else max(target, self._fir_p - move)
        else:
            self._fir_p = min(1.0, self._fir_p + step / 1.2) if held else max(0.0, self._fir_p - step / 0.15)
        src = np.concatenate((self._fir_tail, out))
        self._fir_tail = src[-(TAPS - 1):].copy()
        if self._fir_p > 0 or self._fir_on:
            p = self._fir_p
            fc = 40.0 * (3500.0 / 40.0) ** p if self._fir_hp else 16000.0 * (200.0 / 16000.0) ** p
            h = _kernel(fc, self._fir_hp)
            wet = np.empty_like(out)
            wet[:, 0] = np.convolve(src[:, 0], h, "valid")
            wet[:, 1] = np.convolve(src[:, 1], h, "valid")
            now_on = p > 0
            # A moving cutoff glides from the last block's filter to this one's. Switching outright
            # leaves a small jump at every block edge, heard as crackle when a stick moves fast.
            last, self._fir_last = self._fir_last, h
            if now_on and self._fir_on and last is not None and abs(fc - self._fir_fc) > 0.5:
                r = np.linspace(0, 1, n, dtype=np.float32)
                wet[:, 0] = np.convolve(src[:, 0], last, "valid") * (1 - r) + wet[:, 0] * r
                wet[:, 1] = np.convolve(src[:, 1], last, "valid") * (1 - r) + wet[:, 1] * r
            self._fir_fc = fc
            if now_on and self._fir_on:
                out[:] = wet
            else:  # crossfade in or out for one block
                r = np.linspace(0, 1, n, dtype=np.float32)[:, None]
                out[:] = out * (1 - r) + wet * r if now_on else wet * (1 - r) + out * r
            self._fir_on = now_on
        # stick crush: fewer bits and a held sample rate, deeper with the push
        self._crush_amt += (self.fx_crush - self._crush_amt) * 0.5
        c = self._crush_amt
        if c > 0.02:
            k = 1 + int(c * 23)
            if k > 1:
                out[:] = out[(ar // k) * k]
            q = 2.0 ** (12.0 - 9.0 * c)
            np.round(out * q, out=out)
            out /= q
        # stick fade: the whole output down to silence, back up when the stick is let go
        g1 = (1.0 - min(1.0, max(0.0, self.fx_fade))) ** 2
        g0 = self._fade_g
        if g0 < 0.999 or g1 < 0.999:
            out *= np.linspace(g0, g1, n, dtype=np.float32)[:, None]
        self._fade_g = g1
        # stick pan: swing the whole mix to one side
        p0, p1 = self._pan, min(1.0, max(-1.0, self.fx_pan))
        if p0 or p1:
            pan = np.linspace(p0, p1, n, dtype=np.float32)
            out[:, 0] *= np.minimum(1.0, 1.0 - pan)
            out[:, 1] *= np.minimum(1.0, 1.0 + pan)
        self._pan = p1

    def render_pcm(self, n):
        return (self.render(n) * 32767.0).astype("<i2")

    # ----- audio device
    def start_audio(self, enable=True):
        self.running = True
        if enable:
            try:
                self._open_device()
            except Exception as e:  # keep running silently so the UI still works
                self.audio_error = str(e)
                self.sdl = self.dev = None
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _open_device(self):
        sdl = load_sdl()
        sdl.SDL_QueueAudio.argtypes = [ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32]
        sdl.SDL_GetQueuedAudioSize.argtypes = [ctypes.c_uint32]
        sdl.SDL_GetQueuedAudioSize.restype = ctypes.c_uint32
        sdl.SDL_PauseAudioDevice.argtypes = [ctypes.c_uint32, ctypes.c_int]
        sdl.SDL_CloseAudioDevice.argtypes = [ctypes.c_uint32]
        sdl.SDL_GetError.restype = ctypes.c_char_p
        if sdl.SDL_InitSubSystem(0x10) != 0:
            raise RuntimeError("SDL audio init failed: %s" % sdl.SDL_GetError().decode())
        want, have = Spec(), Spec()
        want.freq, want.format, want.channels, want.samples = SR, 0x8010, 2, BLOCK
        dev, direct = 0, os.environ.get("PP_ALSA_DIRECT")
        if direct:
            # TrimUI's own system: straight to the sound chip (trimui/asound.conf). Its shared mixer takes 43 ms of
            # sound at a time, more than we queue, so it leaves gaps. The menu may hold the chip for a moment after it closes.
            os.environ["AUDIODEV"] = direct
            for _ in range(15):
                dev = sdl.SDL_OpenAudioDevice(None, 0, ctypes.byref(want), ctypes.byref(have), 0)
                if dev:
                    break
                time.sleep(0.1)
            self.audio_route = "direct" if dev else "shared mixer (%s)" % sdl.SDL_GetError().decode("utf-8", "replace")
            if not dev:                             # in use: share it, with enough queued to cover the mixer's steps
                del os.environ["AUDIODEV"]
                self.queue_blocks = max(self.queue_blocks, 8)
        if not dev:
            dev = sdl.SDL_OpenAudioDevice(None, 0, ctypes.byref(want), ctypes.byref(have), 0)
        if not dev:
            raise RuntimeError("no audio device: %s" % sdl.SDL_GetError().decode())
        sdl.SDL_PauseAudioDevice(dev, 0)
        self.sdl, self.dev = sdl, dev

    audio_route = ""                    # how the sound leaves, where there is a choice; for the log

    def _run(self):
        target = BLOCK * 4 * self.queue_blocks
        started = False
        while self.running:
            if self.dev is None:
                self.render(BLOCK)
                time.sleep(BLOCK / SR)
                continue
            queued = self.sdl.SDL_GetQueuedAudioSize(self.dev)
            if queued < target:
                if queued == 0 and started:
                    self.underruns += 1
                t0 = time.perf_counter()
                with self.gate:
                    try:
                        pcm = self.render_pcm(BLOCK)
                    except Exception:       # one bad block must not silence the app for good
                        self.render_errors += 1
                        if self.render_errors == 1:
                            self.last_error = traceback.format_exc()
                        self.voices = []
                        pcm = np.zeros((BLOCK, 2), np.int16)
                self.max_render_ms = max(self.max_render_ms, (time.perf_counter() - t0) * 1000)
                self.sdl.SDL_QueueAudio(self.dev, pcm.ctypes.data, pcm.nbytes)
                started = True
            else:
                time.sleep(0.001)

    def shutdown(self):
        self.running = False
        thread = getattr(self, "thread", None)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        if self.dev is not None:
            self.sdl.SDL_CloseAudioDevice(self.dev)
            self.dev = None

    def offline_seconds(self, loops=4):
        """How long render_offline would run, before the tail."""
        steps = self.song_steps() if (self.song_on and self.song) else loops * self.patterns[self.cur_pat]["length"]
        return steps * 60.0 / self.bpm / 4.0

    def render_offline(self, loops=4, tail=2.5, max_seconds=EXPORT_MAX_SECONDS, progress=None):
        """Render the song (or the current pattern `loops` times) to an (n, 2) array, faster than real time.

        Works on a private copy of the settings that shares the audio already in memory, so the live
        engine is untouched and the result is exactly what is heard. Stops at max_seconds.
        `progress`, if given, is called with a 0..1 fraction now and then.
        """
        d = self.to_dict()
        for pd in d["pads"]:
            pd["path"] = ""                         # nothing is read from disk
        twin = Engine()
        twin.from_dict(d)
        for a, b in zip(twin.pads, self.pads):      # bake() never changes a buffer in place, so sharing is safe
            a.raw, a.peaks, a.buf, a.variants, a.name, a.solo = b.raw, b.peaks, b.buf, b.variants, b.name, b.solo
        steps = twin.song_steps() if (twin.song_on and twin.song) else loops * twin.patterns[twin.cur_pat]["length"]
        # Stop a hair before the bar line: rounding up would let the next bar's first hits into the tail.
        end = min(int(steps * twin.step_frames() - 1e-3), int(max_seconds * SR))
        twin.play()
        blocks = []
        while twin._clock < end:
            blocks.append(twin.render(min(BLOCK, end - twin._clock)))
            if progress and len(blocks) % 64 == 0:
                progress(min(0.99, twin._clock / (end + tail * SR)))
        twin.stop()
        for _ in range(int(tail * SR / BLOCK)):     # let the delay, reverb and last notes ring out
            blocks.append(twin.render(BLOCK))
        audio = np.concatenate(blocks)
        del blocks
        f = min(len(audio), int(0.4 * SR))
        audio[-f:] *= np.linspace(1, 0, f, dtype=np.float32)[:, None]
        return audio

    # ----- projects
    def to_dict(self):
        return {
            "version": 3, "name": self.name,       # the name comes first: slot lists read only the start of a file
            "bpm": self.bpm, "swing": self.swing, "master": self.master,
            "delay_div": self.delay_div, "delay_fb": self.delay_fb, "reverb_size": self.reverb_size,
            "repeat_div": self.repeat_div, "stutter_div": self.stutter_div, "comp": self.comp,
            "pattern": self.cur_pat,
            "patterns": [{"length": p["length"], "steps": [r[:p["length"]] for r in p["steps"]],
                          "notes": [r[:p["length"]] for r in p["notes"]]} for p in self.patterns],
            "song": list(self.song), "song_on": self.song_on,     # steps past a pattern's length are not saved
            "pads": [{"path": _rel(p.path) if p.path else "", "vol": p.vol, "pitch": p.pitch,
                      "start": p.start, "end": p.end, "mute": p.mute, "name": p.name,
                      "filt": p.filt, "dsend": p.dsend, "rsend": p.rsend, "choke": p.choke,
                      "fine": p.fine, "stretch": p.stretch, "crush": p.crush, "down": p.down, "chord": p.chord, "mode": p.mode, "rev": p.rev, "fin": p.fin, "fout": p.fout}
                     for p in self.pads],
        }

    def from_dict(self, d):
        """Load a project; returns a list of sample files that could not be loaded."""
        missing = []
        self.name = clean_name(d.get("name") or "")
        self.bpm = float(min(300, max(40, d.get("bpm", 120))))
        sw = float(d.get("swing", 50))
        if sw < 1.0:            # version 1 projects stored swing as 0..0.7
            sw = 50.0 + 25.0 * sw
        self.swing = float(min(75, max(50, sw)))
        self.delay_div = int(d.get("delay_div", 1)) % len(DELAY_TIMES)
        self.delay_fb = float(min(0.9, max(0, d.get("delay_fb", 0.45))))
        self.reverb_size = float(min(1, max(0, d.get("reverb_size", 0.4))))
        self.repeat_div = int(d.get("repeat_div", 3)) % len(RATES)
        self.stutter_div = int(d.get("stutter_div", 1)) % len(STUTTERS)
        self.cmds.append(("relall",))      # the audio thread owns self.holds
        self.master = float(min(1.5, max(0, d.get("master", 0.8))))
        self.comp = float(min(1.0, max(0.0, d.get("comp", 0.0))))
        self.cur_pat = int(d.get("pattern", 0)) % NPAT
        self.pending_pat = None
        for i in range(NPAT):
            pat = new_pattern()
            src = (d.get("patterns") or [])[i:i + 1]
            if src:
                pat["length"] = int(min(MAX_STEPS, max(MIN_STEPS, int(src[0].get("length", 16)))))
                for r, row in enumerate(src[0].get("steps", [])[:NPADS]):
                    for s, v in enumerate(row[:MAX_STEPS]):
                        pat["steps"][r][s] = int(v) if v in (0, 1, 2) else 0
                for r, row in enumerate((src[0].get("notes") or [])[:NPADS]):
                    for s, v in enumerate(row[:MAX_STEPS]):
                        pat["notes"][r][s] = int(min(NOTE_RANGE, max(-NOTE_RANGE, int(v))))
            self.patterns[i] = pat
        self.song = [int(x) % NPAT for x in (d.get("song") or [])[:SONG_SLOTS]]
        self.song_on, self.song_pos = bool(d.get("song_on", False)) and bool(self.song), 0
        for i, p in enumerate(self.pads):
            p.clear()
            src = (d.get("pads") or [])[i:i + 1]
            if not src:
                continue
            s = src[0]
            p.vol = float(min(1.5, max(0, s.get("vol", 0.8))))
            p.pitch = int(min(24, max(-24, s.get("pitch", 0))))
            p.start = float(min(0.999, max(0, s.get("start", 0))))
            p.end = float(min(1, max(p.start + 0.001, s.get("end", 1))))
            p.mute = bool(s.get("mute", False))
            p.filt = int(min(100, max(-100, s.get("filt", 0))))
            p.dsend = float(min(1, max(0, s.get("dsend", 0))))
            p.rsend = float(min(1, max(0, s.get("rsend", 0))))
            p.choke = int(s.get("choke", 0)) % (CHOKE_GROUPS + 1)
            p.fine = int(min(50, max(-50, s.get("fine", 0))))
            p.stretch = float(min(STRETCH_MAX, max(STRETCH_MIN, s.get("stretch", 100.0))))
            p.crush = int(s.get("crush", 0)) % len(CRUSH_BITS)
            p.chord = int(s.get("chord", 0)) % len(CHORDS)
            p.down = int(s.get("down", 0)) % len(CRUSH_RATES)
            p.mode = int(s.get("mode", 0)) % len(MODES)
            p.rev = bool(s.get("rev", False))
            p.fin = int(min(2000, max(0, s.get("fin", 0))))
            p.fout = int(min(2000, max(0, s.get("fout", 0))))
            if s.get("path"):
                path = s["path"] if os.path.isabs(s["path"]) else os.path.join(DATA_DIR, s["path"])
                try:
                    p.load(path)
                    if s.get("name"):
                        p.name = str(s["name"])[:24]
                except (OSError, ValueError):
                    # Keep the assignment: the file may be back next time (SD card not mounted, say),
                    # and saving must not turn a missing sample into an empty pad.
                    p.path, p.name = path, str(s.get("name") or "MISSING")[:24]
                    missing.append(s["path"])
        prune_cache(self.pads)
        self.refresh_variants()
        return missing

    def save(self, path):
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.to_dict(), f)
        os.replace(tmp, path)

    def load(self, path):
        """Load a project file. Raises ValueError if it is not a usable project."""
        with open(path) as f:
            d = json.load(f)
        if not isinstance(d, dict):
            raise ValueError("not a project file")
        try:
            return self.from_dict(d)
        except (TypeError, AttributeError, KeyError, IndexError, OverflowError) as e:
            raise ValueError("project file is damaged (%s)" % type(e).__name__)
