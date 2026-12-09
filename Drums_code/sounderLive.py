import re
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
Bass      : B -> "bass.wav"
Kick      : Z -> "kick.wav"
Snare     : X -> "snare.wav"
HighTom   : A -> "tom_high.wav"
MidTom    : S -> "tom_mid.wav"
LowTom    : D -> "tom_low.wav"
ClosedHat : C -> "hat_closed.wav" choke=hihat
OpenHat   : V -> "hat_open.wav" choke=hihat
Cowbell   : G -> "cowbell.wav"
"""


# 1. Defining tokens.

TOKEN_SPEC = [
    ("COMMENT", r"#.*"),
    ("CHOKE", r"choke=[a-zA-Z0-9_]+"),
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


# 3. Create the sound for each instrument.

def create_sound(instrument):
    if instrument == "Bass" or instrument == "OpenHat":
        duration = 0.6
    else:
        duration = 0.25

    sample_count = int(SAMPLE_RATE * duration)
    times = np.arange(sample_count) / SAMPLE_RATE

    if instrument == "Bass":
        tone = np.sin(2 * np.pi * 55 * times)
        volume = np.exp(-4 * times)
        sound = tone * volume

    elif instrument == "Kick":
        frequencies = 140 * np.exp(-22 * times) + 42

        # Add the changing frequency over time to create the tone.
        phase = 2 * np.pi * np.cumsum(frequencies) / SAMPLE_RATE

        tone = np.sin(phase)
        volume = np.exp(-8 * times)
        sound = tone * volume

    elif instrument == "Snare":
        noise = np.random.uniform(-1, 1, sample_count)
        noise = noise * np.exp(-15 * times)

        tone = np.sin(2 * np.pi * 180 * times)
        tone = tone * np.exp(-20 * times)

        sound = 0.6 * noise + 0.4 * tone

    elif instrument in ("HighTom", "MidTom", "LowTom"):
        if instrument == "HighTom":
            pitch = 210
        elif instrument == "MidTom":
            pitch = 150
        else:
            pitch = 100

        frequencies = pitch * np.exp(-6 * times)
        phase = 2 * np.pi * np.cumsum(frequencies) / SAMPLE_RATE

        tone = np.sin(phase)
        volume = np.exp(-10 * times)
        sound = tone * volume

    elif instrument == "ClosedHat" or instrument == "OpenHat":
        if instrument == "ClosedHat":
            decay = 35
        else:
            decay = 6

        noise = np.random.uniform(-1, 1, sample_count)
        volume = np.exp(-decay * times)
        sound = noise * volume

    elif instrument == "Cowbell":
        first_tone = np.sin(2 * np.pi * 540 * times)
        second_tone = np.sin(2 * np.pi * 800 * times)
        volume = np.exp(-14 * times)

        sound = (first_tone + second_tone) * volume

    else:
        raise ValueError("Unknown instrument: " + instrument)

    sound = np.clip(sound, -1, 1)
    sound = sound * 0.6

    return sound.astype(np.float32)


# 4. Read the tokens and connect each key to an instrument.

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

        if len(key) != 1 or key == "q":
            raise ValueError(
                "Choose a single key other than Q: " + key
            )

        if key in keymap:
            raise ValueError("Key is already assigned: " + key)

        index = index + 5
        choke_group = None

        # A choke group is optional.
        if index < len(tokens):
            if tokens[index][0] == "CHOKE":
                choke_text = tokens[index][1]
                choke_group = choke_text.split("=")[1]
                index = index + 1

        pad = {
            "name": instrument,
            "filename": filename,
            "sound": create_sound(instrument),
            "choke": choke_group,
        }

        keymap[key] = pad

    return keymap


# 5. Read one key without requiring the user to press Enter. This is a blocking call.

def get_key():
    terminal = sys.stdin.fileno()
    old_settings = termios.tcgetattr(terminal)

    try:
        tty.setraw(terminal)
        key = sys.stdin.read(1)
    finally:
        termios.tcsetattr(
            terminal,
            termios.TCSADRAIN,
            old_settings,
        )

    return key.lower()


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
            # Same rule as the saved file: a new hit in a choke group
            # cuts off the older sounds in that group.
            if pad["choke"] is not None:
                self.voices = [
                    voice for voice in self.voices
                    if voice["choke"] != pad["choke"]
                ]

            self.voices.append({
                "sound": pad["sound"],
                "choke": pad["choke"],
                "position": 0,
            })

    # Called by the audio system on its own thread. Keep it fast.
    def callback(self, outdata, frames, time_info, status):
        mix = np.zeros(frames, dtype=np.float32)

        with self.lock:
            still_playing = []

            for voice in self.voices:
                start = voice["position"]
                chunk = voice["sound"][start:start + frames]
                mix[:len(chunk)] += chunk
                voice["position"] = start + frames

                if voice["position"] < len(voice["sound"]):
                    still_playing.append(voice)

            self.voices = still_playing

        outdata[:, 0] = np.clip(mix, -1.0, 1.0)


# 6. Record which instruments are played and when.

def record_performance(keymap):
    print("Terminal Drum and Bass Recorder")
    print("Press an instrument key to record a hit.")
    print("Press Q to save and quit.")
    print("You will hear each sound live, and the take is saved as output.wav.")
    print()

    for key, pad in keymap.items():
        print(key.upper(), "->", pad["name"])

    print()

    hits = []

    mixer = LiveMixer()
    mixer.start()

    try:
        recording_loop(keymap, mixer, hits)
    finally:
        mixer.stop()

    return hits


def recording_loop(keymap, mixer, hits):
    start_time = None

    while True:
        key = get_key()

        if key == "q" or key == "\x03":
            print("\nFinished recording.")
            break

        if key not in keymap:
            continue

        # Play the sound first so there is as little delay as possible.
        mixer.trigger(keymap[key])
        current_time = time.perf_counter()

        # Start the recording clock on the first hit.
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
            f"{hit_time:.2f} seconds: {pad['name']}",
            flush=True,
        )


# 7. Mix the recorded sounds and save a WAV file.

def save_performance(hits):
    if not hits:
        print("Nothing recorded, so no file was saved.")
        return

    # Find when the last sound finishes.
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

                    allowed_samples = next_start - start_sample
                    sound = sound[:allowed_samples]
                    break

        end_sample = start_sample + len(sound)
        mixed_sound[start_sample:end_sample] += sound
        
    mixed_sound = np.clip(mixed_sound, -1.0, 1.0)

    audio_data = (mixed_sound * 32767).astype("<i2")

    with wave.open("output.wav", "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(SAMPLE_RATE)
        wav_file.writeframes(audio_data.tobytes())

    print("Saved to output.wav")


# 8. Run the program.

def main():
    tokens = lex_config(CONFIG_SCRIPT)
    keymap = build_sampler(tokens)
    hits = record_performance(keymap)
    save_performance(hits)


if __name__ == "__main__":
    main()