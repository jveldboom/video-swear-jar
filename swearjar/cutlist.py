"""Write cut lists from subtitle cues, and read them back after editing."""

import json
import math
import re
from pathlib import Path
from typing import NamedTuple

from .errors import SwearJarError

TIME = r"(\d{1,2}):([0-5]\d):([0-5]\d(?:[.,]\d{1,3})?)"
# [mute] only counts directly after the times; later text is a note.
ENTRY = re.compile(rf"{TIME}[ \t]*-[ \t]*{TIME}(?:[ \t]*(\[mute\]))?(?:\s.*)?", re.IGNORECASE)

WORDS_FILE = Path(__file__).with_name("swear-words.json")


def swear_pattern(words_file=WORDS_FILE):
    words = json.loads(Path(words_file).read_text())
    return re.compile(rf"\b(?:{'|'.join(words)})\b", re.IGNORECASE)


def has_swear_word(text, pattern):
    # Bracketed text describes sounds or names speakers; nobody says it.
    return bool(pattern.search(re.sub(r"\[[^\]]*\]", " ", text)))


def entries(cues, pattern):
    """Return (start, end, text) in whole seconds, merging entries that overlap."""
    result = []
    for cue in sorted(cues):
        if not has_swear_word(cue.text, pattern):
            continue
        start, end = math.floor(cue.start), math.ceil(cue.end)
        if result and start <= result[-1][1]:
            previous = result[-1]
            result[-1] = (previous[0], max(previous[1], end), f"{previous[2]} / {cue.text}")
        else:
            result.append((start, end, cue.text))
    return result


def timestamp(seconds):
    return f"{seconds // 3600:02}:{seconds % 3600 // 60:02}:{seconds % 60:02}"


def render(items):
    return "".join(f"{timestamp(start)} - {timestamp(end)}\t{text}\n" for start, end, text in items)


class Entry(NamedTuple):
    start: float
    end: float
    mute: bool = False


def _seconds(hours, minutes, seconds):
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds.replace(",", "."))


def parse(content):
    """Return the entries of a cut list, failing on any line that can't be read."""
    result = []
    for number, line in enumerate(content.splitlines(), 1):
        line = line.rstrip()
        if not line or line.lstrip().startswith("#"):
            continue
        match = ENTRY.fullmatch(line)
        # Skipping a line would leave its content in the video, so never guess.
        if not match:
            raise SwearJarError(f"line {number} of the cut list is not 'HH:MM:SS - HH:MM:SS': {line!r}")
        start, end = _seconds(*match.groups()[0:3]), _seconds(*match.groups()[3:6])
        if end <= start:
            raise SwearJarError(f"line {number} of the cut list ends before it starts: {line!r}")
        result.append(Entry(start, end, bool(match.group(7))))
    return result


def merge(ranges):
    """Join (start, end) ranges that overlap or touch."""
    result = []
    for start, end in sorted(ranges):
        if result and start <= result[-1][1]:
            result[-1] = (result[-1][0], max(result[-1][1], end))
        else:
            result.append((start, end))
    return result
