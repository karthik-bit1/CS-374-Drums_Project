import re
import sys
import termios
import time
import tty
import wave
import numpy as np

SAMPLE_RATE = 44100

# 1. Lexer for Sampler Configuration DSL
CONFIG_SCRIPT = """
Bass      : B -> "bass.wav"
Kick      : Z -> "kick.wav"
Snare     : X -> "snare.wav"
HighTom   : A -> "tom_high.wav"
MidTom    : S -> "tom_mid.wav"
LowTom    : D -> "tom_low.wav"
ClosedHat : C -> "hat_closed.wav" choke=hihat
OpenHat   : V -> "hat_open.wav"   choke=hihat
Cowbell   : G -> "cowbell.wav"
"""

TOKEN_SPEC = [
    ("COMMENT", r"\#.*"),
    ("CHOKE", r"choke=[a-zA-Z0-9_]+"),
    ("ARROW", r"->"),
    ("COLON", r":"),
    ("STRING", r'"[^"]+"'),
    ("IDENT", r"[a-zA-Z0-9_]+"),
    ("SKIP", r"[ \t\r\n]+"),
    ("MISMATCH", r"."),
]


def lex_config(text):
  regex = "|".join(f"(?P<{name}>{pattern})" for name, pattern in TOKEN_SPEC)
  tokens = []
  for match in re.finditer(regex, text):
    kind = match.lastgroup
    val = match.group()
    if kind in ("SKIP", "COMMENT"):
      continue
    if kind == "MISMATCH":
      raise SyntaxError(f"Unexpected character: {val!r}")
    tokens.append((kind, val))
  return tokens


# 2. Synthesize Drum & Bass Waveforms
def synthesize_wave(name):
  dur = 0.6 if name in ("Bass", "OpenHat") else 0.25
  t = np.linspace(0, dur, int(SAMPLE_RATE * dur), False)

  if name == "Bass":
    wave = np.sin(2 * np.pi *  55 * t) * np.exp(-4 * t)
  elif name == "Kick":
    freq = 140 * np.exp(-22 * t) + 42
    wave = np.sin(2 * np.pi * freq * t) * np.exp(-8 * t)
  elif name == "Snare":
    noise = np.random.uniform(-1, 1, len(t)) * np.exp(-15 * t)
    body = np.sin(2 * np.pi * 180 * t) * np.exp(-20 * t)
    wave = 0.6 * noise + 0.4 * body
  elif "Tom" in name:
    pitch = {"HighTom": 210, "MidTom": 150, "LowTom": 100}[name]
    wave = np.sin(2 * np.pi * (pitch * np.exp(-6 * t)) * t) * np.exp(-10 * t)
  elif "Hat" in name:
    decay = 35 if name == "ClosedHat" else 6
    wave = np.random.uniform(-1, 1, len(t)) * np.exp(-decay * t)
  elif name == "Cowbell":
    wave = (
        np.sin(2 * np.pi * 540 * t) + np.sin(2 * np.pi * 800 * t)
    ) * np.exp(-14 * t)
  else:
    wave = np.zeros_like(t)

  return np.float32(np.clip(wave, -1, 1) * 0.6)


# 3. Parse Tokens & Build Keymap
def build_sampler(tokens):
  keymap = {}
  i = 0
  while i < len(tokens):
    inst = tokens[i][1]
    key_char = tokens[i + 2][1].lower()
    i += 5
    choke_group = None
    if i < len(tokens) and tokens[i][0] == "CHOKE":
      choke_group = tokens[i][1].split("=")[1]
      i += 1
    keymap[key_char] = {
        "name": inst,
        "wave": synthesize_wave(inst),
        "choke": choke_group,
    }
  return keymap


keymap = build_sampler(lex_config(CONFIG_SCRIPT))


# 4. Capture Raw Keystrokes in Terminal
def get_key():
  fd = sys.stdin.fileno()
  old_settings = termios.tcgetattr(fd)
  try:
    tty.setraw(fd)
    return sys.stdin.read(1)
  finally:
    termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)


# 5. Live Terminal Session + WAV Renderer
print("Live Terminal Drum & Bass Sampler (Press 'q' to save & quit)")
for k, v in keymap.items():
  print(f"  [{k.upper()}] -> {v['name']}")

recorded_hits = []
start_time = None

while True:
  ch = get_key().lower()
  if ch in ("q", "\x03"):
    print("\nSaving performance to output.wav...")
    break
  if ch in keymap:
    now = time.time()
    if start_time is None:
      start_time = now
    timestamp = now - start_time
    pad = keymap[ch]
    recorded_hits.append((timestamp, pad))
    print(
        f"\r[{timestamp:5.2f}s] Hit: {pad['name']:<12}", end="", flush=True
    )

if recorded_hits:
  total_samples = int((recorded_hits[-1][0] + 1.0) * SAMPLE_RATE)
  mix = np.zeros(total_samples, dtype=np.float32)

  # Apply hi-hat choke cutoffs
  choke_times = {}
  for idx in range(len(recorded_hits) - 1, -1, -1):
    t, pad = recorded_hits[idx]
    grp = pad["choke"]
    if grp:
      if grp in choke_times:
        cut_samples = max(1, int((choke_times[grp] - t) * SAMPLE_RATE))
        recorded_hits[idx] = (t, {**pad, "wave": pad["wave"][:cut_samples]})
      choke_times[grp] = t

  for t, pad in recorded_hits:
    start_idx = int(t * SAMPLE_RATE)
    wave_data = pad["wave"]
    end_idx = min(total_samples, start_idx + len(wave_data))
    mix[start_idx:end_idx] += wave_data[: end_idx - start_idx]

  pcm = np.int16(np.clip(mix, -1.0, 1.0) * 32767)
  with wave.open("output.wav", "w") as wf:
    wf.setnchannels(1)
    wf.setsampwidth(2)
    wf.setframerate(SAMPLE_RATE)
    wf.writeframes(pcm.tobytes())
  print("Done! Saved to output.wav")
