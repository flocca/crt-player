"""Subtitle tracks and cues from YouTube data.

Pure functions: picks the tracks a video offers from yt-dlp's info dict.
No player or screen knowledge lives here.
"""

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
})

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


def track_name(tracks: list[dict] | None, track_id: str | None) -> str | None:
    """The display name of track_id in tracks, or None when it is not there."""
    for track in tracks or ():
        if track.get("id") == track_id:
            return track.get("name")
    return None


def is_auto(track_id: str) -> bool:
    return track_id.startswith(AUTO_PREFIX)
