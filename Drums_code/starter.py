from dataclasses import dataclass
import re


@dataclass
class Token:
  type: str
  value: str
  line: int
  column: int


# Token rules tailored to your CONFIG_SCRIPT syntax
TOKEN_SPECIFICATION = [
    ("ARROW", r"->"),  # Mapping arrow
    ("COLON", r":"),  # Key separator
    ("EQUALS", r"="),  # Attribute assignment (e.g., choke=hihat)
    ("STRING", r'"[^"]*"'),  # Audio file path in quotes
    ("KEY", r"\b[A-Z0-9]\b"),  # Single-character trigger key (B, Z, X, etc.)
    ("IDENTIFIER", r"[A-Za-z_][A-Za-z0-9_]*"),  # Instrument names & attributes
    ("NEWLINE", r"\n"),  # Line breaks
    ("SKIP", r"[ \t]+"),  # Spaces and tabs
    ("COMMENT", r"#.*"),  # Single-line comments
    ("MISMATCH", r"."),  # Any unexpected character
]


def tokenize(code: str) -> list[Token]:
  tok_regex = "|".join(
      f"(?P<{name}>{pattern})" for name, pattern in TOKEN_SPECIFICATION
  )
  line_num = 1
  line_start = 0
  tokens = []

  for mo in re.finditer(tok_regex, code):
    kind = mo.lastgroup
    value = mo.group()
    column = mo.start() - line_start

    if kind == "NEWLINE":
      line_start = mo.end()
      line_num += 1
      continue
    elif kind in ("SKIP", "COMMENT"):
      continue
    elif kind == "MISMATCH":
      raise SyntaxError(
          f"Unexpected character {value!r} on line {line_num}, column {column}"
      )

    # Strip surrounding quotes from STRING tokens so the parser gets a clean path
    if kind == "STRING":
      value = value[1:-1]

    tokens.append(Token(kind, value, line_num, column))

  return tokens


# --- Test with your CONFIG_SCRIPT ---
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

if __name__ == "__main__":
  for token in tokenize(CONFIG_SCRIPT):
    print(token)
