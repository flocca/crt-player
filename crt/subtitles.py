"""Subtitle tracks and cues from YouTube data.

Pure functions pick the tracks a video offers from yt-dlp's info dict and
turn YouTube's json3 text into ready-made cues for the receiver page; the
blocking fetch_* functions ask YouTube (call them via asyncio.to_thread).
No player or screen knowledge lives here.
"""

import html
import json
import math
import re
import textwrap

import yt_dlp

SUB_WIDTH = 30      # characters per subtitle line
MAX_LINES = 2       # lines per cue
GAP_MS = 1200       # a longer pause in automatic speech closes the block
LINGER_MS = 2500    # a block followed by silence stays this long after its last word
DEFAULT_DURATION_MS = 3000  # a manual cue without dDurationMs

# Native names of the most common languages; others use YouTube's name.
NATIVE_NAMES = {
    "en": "English",
    "it": "Italiano",
    "de": "Deutsch",
    "es": "Español",
    "fr": "Français",
    "pt": "Português",
}

# Scripts the Bedstead font cannot draw: their tracks are never listed.
UNCOVERED_SCRIPTS = frozenset({
    "ar", "fa", "ur", "zh", "ja", "ko", "my", "th", "hi", "bn", "ta", "te", "ml",
    "kn", "gu", "mr", "pa", "ne", "si", "km", "lo", "ka", "hy", "am",
    "ps", "sd", "ug", "ckb", "dv", "ti", "or", "as", "bo", "yue", "sa",
})

# Options of every subtitle request to YouTube: a stuck request gives up
# instead of holding its background task (one in four timed out in the trial).
YDL_OPTS = {"quiet": True, "no_warnings": True, "skip_download": True, "socket_timeout": 10}

MANUAL_PREFIX = "man:"
AUTO_PREFIX = "auto:"
ORIG_SUFFIX = "-orig"
AUTO_LABEL = " (automatici)"
YOUTUBE_ORIGINAL_LABEL = " (Original)"


def _base(key: str) -> str:
    return key.split("-", 1)[0]


def _json3(formats) -> dict | None:
    """The track's json3 format, or None when it has none."""
    for fmt in formats or ():
        if isinstance(fmt, dict) and fmt.get("ext") == "json3" and fmt.get("url"):
            return fmt
    return None


def _spoken_key(info: dict) -> str | None:
    """The automatic_captions key of the original spoken language, if known."""
    auto = info.get("automatic_captions") or {}
    language = info.get("language")
    if language:
        for key in (f"{language}{ORIG_SUFFIX}", f"{_base(language)}{ORIG_SUFFIX}"):
            if key in auto:
                return key
        return None
    origs = [k for k in auto if k.endswith(ORIG_SUFFIX)]
    return origs[0] if len(origs) == 1 else None


def _name(key: str, fmt: dict) -> str:
    base = _base(key)
    native = NATIVE_NAMES.get(base)
    if native is None:
        return fmt.get("name") or key
    region = key[len(base) + 1:] if "-" in key else ""
    if not region:
        return native
    region = region.upper()
    return f"{native} ({'UK' if region == 'GB' else region})"


def list_tracks(info: dict) -> list[dict]:
    """The tracks of a video, in the order the track list shows them.

    Every human-written track in a script Bedstead can draw, plus the automatic
    track of the spoken language. Machine translations and live_chat are left out.
    """
    language = info.get("language")
    spoken_key = _spoken_key(info)
    spoken = _base(language) if language else (_base(spoken_key) if spoken_key else None)

    entries = []  # (key, auto, name)
    for key, formats in (info.get("subtitles") or {}).items():
        fmt = _json3(formats)
        if key == "live_chat" or fmt is None or _base(key) in UNCOVERED_SCRIPTS:
            continue
        entries.append((key, False, _name(key, fmt)))
    if spoken_key and _base(spoken_key) not in UNCOVERED_SCRIPTS:
        fmt = _json3(info["automatic_captions"][spoken_key])
        if fmt is not None:
            base = _base(spoken_key)
            name = NATIVE_NAMES.get(base)
            if name is None:
                yt = fmt.get("name") or ""
                if yt.endswith(YOUTUBE_ORIGINAL_LABEL):
                    yt = yt[: -len(YOUTUBE_ORIGINAL_LABEL)]
                name = yt or base
            entries.append((spoken_key, True, name + AUTO_LABEL))

    def order(entry):
        key, auto, name = entry
        base = _base(key)
        if base == spoken:
            group = 0
        elif base == "it":
            group = 1
        elif base == "en":
            group = 2
        else:
            group = 3
        if group == 3:
            return (group, 0, name.casefold(), key)
        # Exact code, then regional variants, then the automatic track.
        rank = 2 if auto else (0 if key == base else 1)
        return (group, rank, name.casefold(), key)

    return [
        {"id": (AUTO_PREFIX if auto else MANUAL_PREFIX) + key, "name": name}
        for key, auto, name in sorted(entries, key=order)
    ]


def fetch_tracks(url: str) -> list[dict]:
    """The video's track list, asked to YouTube. Blocking; raises on network errors."""
    with yt_dlp.YoutubeDL(YDL_OPTS) as ydl:
        info = ydl.extract_info(url, download=False)
    return list_tracks(info)


class SubtitleError(Exception):
    """A subtitle text YouTube does not give: the track is gone, has no json3,
    is not one we list, or its text has no cues."""


def fetch_raw(url: str, track_id: str) -> bytes:
    """The raw json3 text of one listed track, asked to YouTube. Blocking.

    One yt-dlp session extracts the info and reads the text, because the signed
    text URL expires. Raises SubtitleError when the track is not there or its
    text yields no cues; network errors propagate as they are.
    """
    if track_id.startswith(MANUAL_PREFIX):
        key, section = track_id[len(MANUAL_PREFIX):], "subtitles"
    elif track_id.startswith(AUTO_PREFIX):
        key, section = track_id[len(AUTO_PREFIX):], "automatic_captions"
        # Only the spoken-language track: never a machine translation.
        if not key.endswith(ORIG_SUFFIX):
            raise SubtitleError(f"not an original automatic track: {track_id}")
    else:
        raise SubtitleError(f"unknown track id: {track_id}")
    if key == "live_chat":
        raise SubtitleError("live_chat is not a subtitle track")
    with yt_dlp.YoutubeDL(YDL_OPTS) as ydl:
        info = ydl.extract_info(url, download=False)
        fmt = _json3((info.get(section) or {}).get(key))
        if fmt is None:
            raise SubtitleError(f"track {track_id} has no json3 text")
        raw = ydl.urlopen(fmt["url"]).read()
    if not cues_from_json3(raw, auto=is_auto(track_id)):
        raise SubtitleError(f"track {track_id} has no cues")
    return raw


def track_name(tracks: list[dict] | None, track_id: str | None) -> str | None:
    """The display name of track_id in tracks, or None when it is not there."""
    for track in tracks or ():
        if track.get("id") == track_id:
            return track.get("name")
    return None


def is_auto(track_id: str) -> bool:
    return track_id.startswith(AUTO_PREFIX)


# Typography the page draws as its plain equivalent.
_SUBSTITUTIONS = {
    "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
    "\u2013": "-", "\u2014": "-", "\u2026": "...", "\xa0": " ",
    ">>": " ", "\u266a": "", "\u266b": "",
}
_TAG = re.compile(r"^\[[^\[\]]*\]$")  # one tag alone, e.g. [Music]


def _clean(text: str) -> str:
    text = html.unescape(text)
    for old, new in _SUBSTITUTIONS.items():
        text = text.replace(old, new)
    return " ".join(text.split())


def _chunks(word: str, width: int) -> list[str]:
    """A word cut in pieces of at most width characters."""
    return [word[i:i + width] for i in range(0, len(word), width)]


def _auto_cues(events: list, width: int) -> list[dict]:
    words = []  # (start_ms, word)
    for event in events:
        start = event.get("tStartMs")
        if start is None:
            continue
        for seg in event.get("segs") or ():
            t = int(start) + int(seg.get("tOffsetMs", 0))
            text = _clean(seg.get("utf8", ""))
            if _TAG.match(text):
                continue
            for word in text.split():
                if not _TAG.match(word):
                    words.extend((t, piece) for piece in _chunks(word, width))
    words.sort(key=lambda w: w[0])

    blocks = []  # [start_ms, last_word_ms, lines]
    lines, cur, start, last = [], "", None, None

    def close():
        nonlocal lines, cur, start
        if cur:
            lines.append(cur)
        if lines:
            blocks.append([start, last, lines])
        lines, cur, start = [], "", None

    for t, word in words:
        if start is not None and t - last > GAP_MS:
            close()
        if start is None:
            start = t
        if not cur:
            cur = word
        elif len(cur) + 1 + len(word) <= width:
            cur += " " + word
        else:
            lines.append(cur)
            cur = word
            if len(lines) == MAX_LINES:  # a third line starts a new block
                blocks.append([start, last, lines])
                lines, start = [], t
        last = t
        # A sentence that ends on a well-filled second line closes the block.
        if len(lines) == MAX_LINES - 1 and cur[-1] in ".?!" and len(cur) >= width // 2:
            close()
    close()

    cues = []
    for i, (s, last_word, block_lines) in enumerate(blocks):
        e = last_word + LINGER_MS
        if i + 1 < len(blocks):
            e = min(e, blocks[i + 1][0])
        cues.append({"s": s, "e": e, "lines": block_lines})
    return cues


def _wrap(text: str, width: int) -> list[str]:
    return textwrap.wrap(text, width, break_long_words=True)


def _split_manual(text: str, width: int) -> list[list[str]]:
    """A manual cue's text as blocks of at most MAX_LINES lines, balanced."""
    lines = _wrap(text, width)
    n = math.ceil(len(lines) / MAX_LINES)
    if n > 1:
        # The narrowest width that still fits n blocks spreads the text evenly,
        # so the last block is not a stray word. Never narrower than the longest
        # word: that would cut words that fit whole.
        longest = max(len(w) for w in text.split())
        for w in range(min(width, longest), width + 1):
            narrow = _wrap(text, w)
            if len(narrow) <= n * MAX_LINES:
                lines = narrow
                break
    # Lines spread over the n blocks as evenly as possible.
    blocks, i = [], 0
    for k in range(n):
        size = math.ceil((len(lines) - i) / (n - k))
        blocks.append(lines[i:i + size])
        i += size
    return blocks


def _manual_cues(events: list, width: int) -> list[dict]:
    cues = []
    for event in events:
        start = event.get("tStartMs")
        if start is None:
            continue
        text = _clean("".join(seg.get("utf8", "") for seg in event.get("segs") or ()))
        if not text or _TAG.match(text):
            continue
        start = int(start)
        duration = int(event.get("dDurationMs", DEFAULT_DURATION_MS))
        blocks = _split_manual(text, width)
        sizes = [len(" ".join(b)) for b in blocks]
        total, done, s = sum(sizes), 0, start
        for block, size in zip(blocks, sizes):
            done += size
            e = start + round(duration * done / total)
            cues.append({"s": s, "e": e, "lines": block})
            s = e
    return cues


def cues_from_json3(raw: bytes, *, auto: bool, width: int = SUB_WIDTH) -> list[dict]:
    """YouTube's json3 text as cues {"s", "e" (ms), "lines"} for the page.

    At most MAX_LINES lines of at most width characters each, sorted by start and
    never overlapping. An empty or broken text gives [].
    """
    try:
        events = json.loads(raw).get("events") or []
        cues = _auto_cues(events, width) if auto else _manual_cues(events, width)
    except Exception:
        return []
    cues.sort(key=lambda c: c["s"])
    for cue, after in zip(cues, cues[1:]):
        cue["e"] = min(cue["e"], after["s"])
    return [c for c in cues if c["e"] > c["s"]]
