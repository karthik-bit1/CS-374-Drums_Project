import os
import re
import select
import sys
import termios
import time
import tty
import wave
import threading
import numpy as np
import sounddevice as sd

SAMPLE_RATE = 44100

# Each line contains an instrument definition.
# Instrument : Key -> "filename" optional_choke_group
# This program creates the sounds itself.
# The filenames are stored.

CONFIG_SCRIPT = """

[Standard]
Bass      : B -> "bass.wav"
Kick      : Z -> "kick.wav"
Snare     : X -> "snare.wav"
HighTom   : A -> "tom_high.wav"
MidTom    : S -> "tom_mid.wav"
LowTom    : D -> "tom_low.wav"
ClosedHat : C -> "hat_closed.wav" choke=hihat
OpenHat   : V -> "hat_open.wav" choke=hihat
Cowbell   : G -> "cowbell.wav"

[Deep]
Bass      : B -> "bass.wav" pitch=0.8 length=1.3
Kick      : Z -> "kick.wav" pitch=0.8 length=1.4 punch=0.7 drive=0.3
Snare     : X -> "snare.wav" pitch=0.85 length=1.3 punch=0.8
HighTom   : A -> "tom_high.wav" pitch=0.8 length=1.3
MidTom    : S -> "tom_mid.wav" pitch=0.8 length=1.3
LowTom    : D -> "tom_low.wav" pitch=0.8 length=1.3
ClosedHat : C -> "hat_closed.wav" choke=hihat pitch=0.85 length=1.2 punch=0.6
OpenHat   : V -> "hat_open.wav" choke=hihat pitch=0.85 length=1.3
Cowbell   : G -> "cowbell.wav" pitch=0.8 length=1.3

[Tight]
Bass      : B -> "bass.wav" pitch=1.15 length=0.5 punch=1.5 drive=0.5
Kick      : Z -> "kick.wav" pitch=1.15 length=0.45 punch=2.0 drive=0.8
Snare     : X -> "snare.wav" pitch=1.1 length=0.55 punch=2.0 drive=0.6
HighTom   : A -> "tom_high.wav" pitch=1.15 length=0.5 punch=1.8 drive=0.4
MidTom    : S -> "tom_mid.wav" pitch=1.15 length=0.5 punch=1.8 drive=0.4
LowTom    : D -> "tom_low.wav" pitch=1.15 length=0.5 punch=1.8 drive=0.4
ClosedHat : C -> "hat_closed.wav" choke=hihat pitch=1.2 length=0.6 punch=1.8
OpenHat   : V -> "hat_open.wav" choke=hihat pitch=1.2 length=0.45 punch=1.5
Cowbell   : G -> "cowbell.wav" pitch=1.25 length=0.5 punch=1.5
"""


# 1. Defining tokens.

TOKEN_SPEC = [
    ("COMMENT", r"#.*"),
    ("PRESET", r"\[[a-zA-Z0-9_ ]+\]"),
    ("OPTION", r"[a-z]+=-?[a-zA-Z0-9_.]+"),
    ("ARROW", r"->"),
    ("COLON", r":"),
    ("STRING", r'"[^"\n]+"'),
    ("IDENT", r"[a-zA-Z0-9_]+"),
    ("SKIP", r"[ \t\r\n]+"),
    ("MISMATCH", r"."),
]


# 2. Turn the configuration text into tokens.

def lex_config(text):
    patterns = []

    for token_name, token_pattern in TOKEN_SPEC:
        named_pattern = (
            f"(?P<{token_name}>{token_pattern})"
        )
        patterns.append(named_pattern)

    combined_pattern = "|".join(patterns)
    tokens = []

    for match in re.finditer(combined_pattern, text):
        token_type = match.lastgroup
        token_value = match.group()

        if token_type == "SKIP" or token_type == "COMMENT":
            continue

        if token_type == "MISMATCH":
            raise SyntaxError(
                "Unexpected character: " + repr(token_value)
            )

        tokens.append((token_type, token_value))

    return tokens


# 2b. Split the token list into one token list per preset.

def split_presets(tokens):
    presets = {}
    current = None

    for token_type, value in tokens:
        if token_type == "PRESET":
            current = value[1:-1].strip()

            if current in presets:
                raise ValueError("Preset defined twice: " + current)

            presets[current] = []

        elif current is None:
            raise SyntaxError(
                "Instrument found before the first [Preset] header"
            )

        else:
            presets[current].append((token_type, value))

    if not presets:
        raise SyntaxError("No presets found in the configuration")

    return presets


# 3. Sound design.

PEAK_LEVEL = 0.7
ATTACK_TIME = 0.001                     # seconds, removes the click at the start
END_FADE_TIME = 0.010                   # seconds, removes the click at the end
CHOKE_FADE = int(0.006 * SAMPLE_RATE)   # samples, fade when a hit is choked
MAX_FREQUENCY = 0.45 * SAMPLE_RATE      # keep sine waves below Nyquist

INSTRUMENT_LEVEL = {
    "Bass": 0.95,
    "Kick": 1.0,
    "Snare": 0.9,
    "HighTom": 0.85,
    "MidTom": 0.9,
    "LowTom": 0.95,
    "ClosedHat": 0.5,
    "OpenHat": 0.5,
    "Cowbell": 0.55,
}

HAT_PARTIALS = (3300.0, 4870.0, 5890.0, 8350.0, 8640.0, 12800.0)

def smooth_step(x, start, end):
    t = np.clip((x - start) / (end - start), 0.0, 1.0)
    return t * t * (3 - 2 * t)

def band_filter(signal, low_hz=None, high_hz=None):
    spectrum = np.fft.rfft(signal)
    frequencies = np.fft.rfftfreq(len(signal), 1 / SAMPLE_RATE)
    gain = np.ones(len(frequencies))

    if low_hz is not None:
        gain = gain * smooth_step(frequencies, low_hz * 0.6, low_hz)

    if high_hz is not None:
        gain = gain * (
            1 - smooth_step(frequencies, high_hz, high_hz * 1.4)
        )

    return np.fft.irfft(spectrum * gain, len(signal))


def make_noise(rng, count, low_hz=None, high_hz=None):
    noise = rng.uniform(-1, 1, count)

    if low_hz is not None or high_hz is not None:
        noise = band_filter(noise, low_hz, high_hz)

    return noise / max(np.max(np.abs(noise)), 1e-9)


def make_times(base_decay, length):
    decay = base_decay / length
    duration = 5.0 / decay
    count = int(SAMPLE_RATE * duration)
    return np.arange(count) / SAMPLE_RATE, decay


def envelope(times, decay, attack=ATTACK_TIME):
    fall = np.exp(-decay * times)
    rise = np.minimum(1.0, times / attack)
    return fall * rise


def sweep_phase(times, start_hz, end_hz, rate):
    # the changing frequency into a smooth phase. It starts at exactly 0.
    frequencies = end_hz + (start_hz - end_hz) * np.exp(-rate * times)
    phase = 2 * np.pi * np.cumsum(frequencies) / SAMPLE_RATE
    return phase - phase[0]


def saturate(sound, amount):
    if amount <= 0:
        return sound

    return np.tanh(sound * (1 + 2 * amount))


def fade_out(sound, count):
    count = min(count, len(sound))
    sound = sound.copy()
    ramp = 0.5 + 0.5 * np.cos(np.linspace(0, np.pi, count))
    sound[len(sound) - count:] *= ramp
    return sound


def normalize(sound, peak_level):
    peak = np.max(np.abs(sound))

    if peak < 1e-9:
        return sound

    return sound / peak * peak_level

def create_sound(
    instrument,
    pitch=1.0,
    length=1.0,
    punch=1.0,
    drive=0.0,
    level=1.0,
):
    rng = np.random.default_rng(sum(ord(c) for c in instrument))
    base_drive = 0.0

    if instrument == "Bass":
        times, decay = make_times(5.0, length)

        glide = 1 + 0.3 * punch
        phase = sweep_phase(times, 55 * glide * pitch, 55 * pitch, 40)

        tone = (
            np.sin(phase)
            + 0.3 * np.sin(2 * phase)
            + 0.1 * np.sin(3 * phase)
        )

        sound = tone * envelope(times, decay)
        base_drive = 0.5

    elif instrument == "Kick":
        times, decay = make_times(9.0, length)

        # Punch deepens the pitch drop and strengthens the click.
        start = (100 + 60 * punch) * pitch
        phase = sweep_phase(times, start, 48 * pitch, 28)
        body = np.sin(phase) * envelope(times, decay)

        click = make_noise(rng, len(times), 1500, 7000)
        click = click * np.exp(-700 * times)
        click = click * np.minimum(1.0, times / 0.0002)

        sound = body + 0.4 * punch * click
        base_drive = 0.6

    elif instrument == "Snare":
        times, decay = make_times(16.0, length)
        count = len(times)

        # The tuned body of the drum
        phase = sweep_phase(times, 260 * pitch, 180 * pitch, 40)
        body = np.sin(phase) * envelope(times, 28 / length)

        # The snare wires: filtered noise.
        rattle = make_noise(
            rng, count, 1500 * pitch, min(9000 * pitch, 18000)
        )
        rattle = rattle * envelope(times, decay)

        # A very short bright crack at the start.
        crack = make_noise(rng, count, 2500, 10000)
        crack = crack * np.exp(-150 * times)
        crack = crack * np.minimum(1.0, times / 0.0002)

        sound = 0.6 * rattle + 0.55 * body + 0.6 * punch * crack
        base_drive = 0.3

    elif instrument in ("HighTom", "MidTom", "LowTom"):
        if instrument == "HighTom":
            base = 210
        elif instrument == "MidTom":
            base = 150
        else:
            base = 100

        base = base * pitch
        times, decay = make_times(11.0, length)

        # The pitch settles on the tom's note instead of falling to 0 Hz.
        start = base * (1.2 + 0.3 * punch)
        phase = sweep_phase(times, start, base, 20)
        body = np.sin(phase) * envelope(times, decay)

        # A quieter, faster overtone gives the shell some character.
        overtone = np.sin(1.58 * phase) * envelope(times, decay * 2)

        stick = make_noise(rng, len(times), 2000, 8000)
        stick = stick * np.exp(-500 * times)
        stick = stick * np.minimum(1.0, times / 0.0002)

        sound = body + 0.25 * overtone + 0.3 * punch * stick
        base_drive = 0.3

    elif instrument == "ClosedHat" or instrument == "OpenHat":
        if instrument == "ClosedHat":
            times, decay = make_times(45.0, length)
        else:
            times, decay = make_times(7.0, length)

        count = len(times)

        # Metallic ring: inharmonic sine waves.
        ring = np.zeros(count)

        for frequency in HAT_PARTIALS:
            frequency = min(frequency * pitch, MAX_FREQUENCY)
            ring = ring + np.sin(2 * np.pi * frequency * times)

        ring = ring / len(HAT_PARTIALS)

        # High-passed noise for the sizzle.
        shimmer = make_noise(rng, count, 6500 * pitch, None)

        # A quick tick on the front of the hit.
        tick = make_noise(rng, count, 5000, None)
        tick = tick * np.exp(-400 * times)
        tick = tick * np.minimum(1.0, times / 0.0002)

        sound = (0.55 * shimmer + 0.45 * ring) * envelope(times, decay)
        sound = sound + 0.5 * punch * tick

    elif instrument == "Cowbell":
        times, decay = make_times(9.0, length)

        # Two band-limited square waves, as in classic drum machines.
        tone = np.zeros(len(times))

        for frequency in (540, 800):
            frequency = frequency * pitch
            harmonic = 1

            while harmonic * frequency < 12000:
                tone = tone + (
                    np.sin(2 * np.pi * harmonic * frequency * times)
                    / harmonic
                )
                harmonic = harmonic + 2

        tone = band_filter(tone, 450 * pitch, 6000)

        # A sharp hit followed by a softer ring.
        hit = 0.65 * punch * np.exp(-45 * times)
        ring = 0.35 * np.exp(-decay * times)
        rise = np.minimum(1.0, times / ATTACK_TIME)

        sound = tone * (hit + ring) * rise

    else:
        raise ValueError("Unknown instrument: " + instrument)

    # Finishing: even out the level, saturate, fade the end to exactly
    # zero, then set the final level.
    sound = normalize(sound, 1.0)
    sound = saturate(sound, base_drive + drive)
    sound = fade_out(sound, int(END_FADE_TIME * SAMPLE_RATE))
    sound = normalize(sound, PEAK_LEVEL)
    sound = sound * INSTRUMENT_LEVEL[instrument] * level

    return sound.astype(np.float32)


# 3b. Shared mixing helpers, used by both live playback and the saved file.

def soft_clip(signal):
    # Linear up to the threshold, then a smooth curve that never passes 1.
    # Several hits at once get squeezed gently instead of hard-clipping.
    threshold = 0.7
    size = np.abs(signal)
    over = np.maximum(size - threshold, 0.0) / (1 - threshold)
    squeezed = threshold + (1 - threshold) * np.tanh(over)
    result = np.where(size <= threshold, signal, np.sign(signal) * squeezed)
    return result.astype(np.float32)


def choke_cut(sound, allowed):
    # Cut a sound at sample `allowed`, using the same short fade as the
    # live mixer so the saved file matches what you heard.
    allowed = max(allowed, 0)

    if allowed >= len(sound):
        return sound

    end = min(len(sound), allowed + CHOKE_FADE)
    sound = sound[:end].copy()
    steps = np.arange(end - allowed)
    sound[allowed:] *= (1.0 - steps / CHOKE_FADE).astype(np.float32)
    return sound


# 4. Read the tokens and connect each key to an instrument.

def read_number(options, name, default, low, high):
    if name not in options:
        return default

    try:
        value = float(options.pop(name))
    except ValueError:
        raise ValueError(name + " must be a number")

    if value < low or value > high:
        raise ValueError(f"{name} must be between {low} and {high}")

    return value


def build_sampler(tokens):
    keymap = {}
    index = 0

    expected_types = [
        "IDENT",
        "COLON",
        "IDENT",
        "ARROW",
        "STRING",
    ]

    while index < len(tokens):
        # Each instrument needs at least five tokens.
        if len(tokens) - index < 5:
            raise SyntaxError("Incomplete instrument configuration")

        # Check that the tokens appear in the correct order.
        for offset in range(5):
            actual_type = tokens[index + offset][0]
            expected_type = expected_types[offset]

            if actual_type != expected_type:
                raise SyntaxError(
                    "Expected " + expected_type
                    + ", but found " + actual_type
                )

        instrument = tokens[index][1]
        key = tokens[index + 2][1].lower()

        # Remove the quotation marks around the filename.
        filename = tokens[index + 4][1][1:-1]

        if len(key) != 1 or key == "q" or key.isdigit():
            raise ValueError(
                "Choose a single key other than Q or a digit: " + key
            )

        if key in keymap:
            raise ValueError("Key is already assigned: " + key)

        index = index + 5
        options = {}

        # Any number of options may follow.
        while index < len(tokens) and tokens[index][0] == "OPTION":
            name, value = tokens[index][1].split("=")
            options[name] = value
            index = index + 1

        choke_group = options.pop("choke", None)
        pitch = read_number(options, "pitch", 1.0, 0.25, 3.0)
        length = read_number(options, "length", 1.0, 0.1, 4.0)
        punch = read_number(options, "punch", 1.0, 0.0, 4.0)
        drive = read_number(options, "drive", 0.0, 0.0, 4.0)
        level = read_number(options, "level", 1.0, 0.0, 2.0)

        if options:
            raise ValueError(
                "Unknown options for " + instrument + ": "
                + ", ".join(options)
            )

        sound = create_sound(
            instrument, pitch, length, punch, drive, level
        )

        pad = {
            "name": instrument,
            "filename": filename,
            "sound": sound,
            "choke": choke_group,
        }

        keymap[key] = pad

    if not keymap:
        raise ValueError("A preset has no instruments")

    return keymap


# 5. Read keys without requiring the user to press Enter.

class KeyReader:
    def __enter__(self):
        self.fd = sys.stdin.fileno()
        self.old_settings = termios.tcgetattr(self.fd)
        tty.setcbreak(self.fd)
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        termios.tcsetattr(self.fd, termios.TCSADRAIN, self.old_settings)


    def read(self):
        data = os.read(self.fd, 1)

        if data == b"":
            return "q"

        if data == b"\x1b":
            while select.select([self.fd], [], [], 0.02)[0]:
                os.read(self.fd, 1)

            return ""

        return data.decode("latin-1").lower()


# 5b. Live playback. The sound card pulls audio from this mixer in small
# blocks through a callback, so several drums can ring at the same time.

class LiveMixer:
    def __init__(self):
        self.voices = []
        self.lock = threading.Lock()
        self.stream = sd.OutputStream(
            samplerate=SAMPLE_RATE,
            channels=1,
            dtype="float32",
            latency="low",
            callback=self.callback,
        )

    def start(self):
        self.stream.start()

    def stop(self):
        self.stream.stop()
        self.stream.close()

    def trigger(self, pad):
        with self.lock:
            # A new hit in a choke group fades out the older sounds in
            # that group. A short fade avoids the click of a hard cut.
            if pad["choke"] is not None:
                for voice in self.voices:
                    same_group = voice["choke"] == pad["choke"]

                    if same_group and voice["fade_position"] is None:
                        voice["fade_position"] = 0

            self.voices.append({
                "sound": pad["sound"],
                "choke": pad["choke"],
                "position": 0,
                "fade_position": None,
            })

    # Called by the audio system on its own thread. Keep it fast.
    def callback(self, outdata, frames, time_info, status):
        mix = np.zeros(frames, dtype=np.float32)

        with self.lock:
            still_playing = []

            for voice in self.voices:
                start = voice["position"]
                chunk = voice["sound"][start:start + frames]
                fade_done = False

                if voice["fade_position"] is not None:
                    fade_start = voice["fade_position"]
                    steps = fade_start + np.arange(len(chunk))
                    gain = np.clip(1.0 - steps / CHOKE_FADE, 0.0, 1.0)
                    chunk = chunk * gain.astype(np.float32)

                    voice["fade_position"] = fade_start + len(chunk)
                    fade_done = voice["fade_position"] >= CHOKE_FADE

                mix[:len(chunk)] += chunk
                voice["position"] = start + frames

                if voice["position"] < len(voice["sound"]) and not fade_done:
                    still_playing.append(voice)

            self.voices = still_playing

        outdata[:, 0] = soft_clip(mix)


# 6. Choose a preset, then record which instruments are played and when.

def choose_preset(names):
    # A preset name can be given on the command line.
    if len(sys.argv) > 1:
        wanted = " ".join(sys.argv[1:])

        for name in names:
            if name.lower() == wanted.lower():
                return name

        raise SystemExit(
            "Unknown preset. Choose from: " + ", ".join(names)
        )

    print("Presets:")

    for number, name in enumerate(names, start=1):
        print(f"  {number}. {name}")

    # Normal line input, so this must happen before raw key reading.
    choice = input("Pick a preset [1]: ").strip() or "1"

    if not choice.isdigit() or not 1 <= int(choice) <= len(names):
        raise SystemExit("Not a valid preset number: " + choice)

    return names[int(choice) - 1]


def print_keymap(preset_name, keymap):
    print()
    print("Preset:", preset_name)

    for key, pad in keymap.items():
        print(" ", key.upper(), "->", pad["name"])

    print()


def record_performance(kits, first_name):
    print("Terminal Drum and Bass Recorder")
    print("Press an instrument key to record a hit.")
    print("Press 1-9 to switch presets while playing.")
    print("Press Q to save and quit.")
    print("You will hear each sound live, and the take is saved as output.wav.")

    print_keymap(first_name, kits[first_name])

    hits = []

    mixer = LiveMixer()
    mixer.start()

    try:
        with KeyReader() as keys:
            try:
                recording_loop(kits, first_name, mixer, hits, keys)
            except KeyboardInterrupt:
                # Ctrl+C still saves the take.
                print("\nFinished recording.")
    finally:
        mixer.stop()

    return hits


def recording_loop(kits, first_name, mixer, hits, keys):
    start_time = None
    names = list(kits)
    current_name = first_name
    keymap = kits[current_name]

    while True:
        key = keys.read()

        if key == "q" or key == "\x03":
            print("\nFinished recording.")
            break

        if key.isdigit():
            number = int(key)

            if 1 <= number <= len(names):
                current_name = names[number - 1]
                keymap = kits[current_name]
                print_keymap(current_name, keymap)

            continue

        if key not in keymap:
            continue

        mixer.trigger(keymap[key])
        current_time = time.perf_counter()

        if start_time is None:
            start_time = current_time

        hit_time = current_time - start_time
        pad = keymap[key]

        hit = {
            "time": hit_time,
            "pad": pad,
        }

        hits.append(hit)

        print(
            f"{hit_time:.2f} seconds: {pad['name']} ({current_name})",
            flush=True,
        )


# 7. Mix the recorded sounds and save a WAV file.

def save_performance(hits):
    if not hits:
        print("Nothing recorded, so no file was saved.")
        return

    total_samples = 0

    for hit in hits:
        start_sample = int(hit["time"] * SAMPLE_RATE)
        end_sample = start_sample + len(hit["pad"]["sound"])

        if end_sample > total_samples:
            total_samples = end_sample

    mixed_sound = np.zeros(total_samples, dtype=np.float32)

    for index in range(len(hits)):
        hit = hits[index]
        pad = hit["pad"]

        start_sample = int(hit["time"] * SAMPLE_RATE)
        sound = pad["sound"]
        choke_group = pad["choke"]

        if choke_group is not None:
            for next_index in range(index + 1, len(hits)):
                next_hit = hits[next_index]
                next_pad = next_hit["pad"]

                if next_pad["choke"] == choke_group:
                    next_start = int(
                        next_hit["time"] * SAMPLE_RATE
                    )

                    sound = choke_cut(sound, next_start - start_sample)
                    break

        end_sample = start_sample + len(sound)
        mixed_sound[start_sample:end_sample] += sound

    mixed_sound = soft_clip(mixed_sound)

    audio_data = (mixed_sound * 32767).astype("<i2")

    with wave.open("output.wav", "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(SAMPLE_RATE)
        wav_file.writeframes(audio_data.tobytes())

    print("Saved to output.wav")


# 8. Run the program.

def main():
    if not sys.stdin.isatty():
        raise SystemExit("Run this in an interactive terminal.")

    presets = split_presets(lex_config(CONFIG_SCRIPT))

    kits = {}

    for name, tokens in presets.items():
        try:
            kits[name] = build_sampler(tokens)
        except (SyntaxError, ValueError) as error:
            raise SystemExit(f"Problem in preset [{name}]: {error}")

    if len(kits) > 9:
        print("Only the first 9 presets can be switched with number keys.")

    first_name = choose_preset(list(kits))
    hits = record_performance(kits, first_name)
    save_performance(hits)

if __name__ == "__main__":
    main()