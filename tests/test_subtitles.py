import json
import pathlib

import pytest

from crt import subtitles


def _info(language=None, manual=(), auto=()):
    fmt = [{"ext": "json3", "url": "https://x/t", "name": None}]
    return {
        "language": language,
        "subtitles": {k: [dict(fmt[0], name=n)] for k, n in manual},
        "automatic_captions": {k: fmt for k in auto},
    }


def test_only_the_original_automatic_track_is_listed():
    info = _info("en", auto=["en-orig", "en", "it", "de"])
    assert subtitles.list_tracks(info) == [{"id": "auto:en-orig", "name": "English (automatici)"}]


def test_spoken_language_first_then_italian_english_and_the_rest_by_name():
    info = _info(
        "de",
        manual=[("fr", "French"), ("en-GB", "English (United Kingdom)"), ("it", "Italian"),
                ("de", "German"), ("es", "Spanish")],
        auto=["de-orig", "en"],
    )
    assert [t["name"] for t in subtitles.list_tracks(info)] == [
        "Deutsch", "Deutsch (automatici)", "Italiano", "English (UK)", "Español", "Français",
    ]


def test_live_chat_and_uncovered_scripts_are_left_out():
    info = _info("en", manual=[("live_chat", None), ("ar", "Arabic"), ("zh-TW", "Chinese (Taiwan)"),
                               ("my", "Burmese"), ("en", "English"), ("iw", "Hebrew")])
    assert [t["id"] for t in subtitles.list_tracks(info)] == ["man:en", "man:iw"]


def test_unknown_language_with_one_orig_key_uses_it():
    info = _info(None, auto=["fr-orig", "en"])
    assert subtitles.list_tracks(info)[0]["id"] == "auto:fr-orig"


def test_unknown_language_with_no_or_several_orig_keys_has_no_automatic_track():
    assert subtitles.list_tracks(_info(None, auto=["en", "it"])) == []
    two = _info(None, manual=[("en", "English")], auto=["en-orig", "it-orig"])
    assert [t["id"] for t in subtitles.list_tracks(two)] == ["man:en"]


def test_declared_language_picks_its_orig_key_among_several():
    info = _info("it", auto=["en-orig", "it-orig"])
    assert subtitles.list_tracks(info) == [{"id": "auto:it-orig", "name": "Italiano (automatici)"}]


def test_a_track_without_json3_is_left_out():
    info = _info("en", manual=[("en", "English")])
    info["subtitles"]["en"] = [{"ext": "vtt", "url": "https://x/t", "name": "English"}]
    assert subtitles.list_tracks(info) == []


def test_unknown_language_name_falls_back_to_youtubes_then_to_the_key():
    info = _info("en", manual=[("nl", "Dutch"), ("sv", None)])
    assert [t["name"] for t in subtitles.list_tracks(info)] == ["Dutch", "sv"]


def test_track_name_and_is_auto():
    tracks = [{"id": "man:it", "name": "Italiano"}]
    assert subtitles.track_name(tracks, "man:it") == "Italiano"
    assert subtitles.track_name(tracks, "man:xx") is None
    assert subtitles.track_name(None, "man:it") is None
    assert subtitles.is_auto("auto:en-orig") and not subtitles.is_auto("man:en")


FIX = pathlib.Path(__file__).parent / "fixtures" / "subtitles"
FIXTURES = [
    ("dS70nEztYws_auto_en-orig.json3", True),
    ("OEznawEZZXM_man_it.json3", False),
    ("OEznawEZZXM_man_en-GB.json3", False),
    ("g3_TqjSLyLk_man_en.json3", False),
]


@pytest.mark.parametrize("name,auto", FIXTURES)
def test_cues_from_real_files_keep_the_invariants(name, auto):
    cues = subtitles.cues_from_json3((FIX / name).read_bytes(), auto=auto)
    assert len(cues) > 50
    for cue in cues:
        assert cue["s"] < cue["e"]
        assert 1 <= len(cue["lines"]) <= 2
        for line in cue["lines"]:
            assert line and line == line.strip() and len(line) <= 30
            assert "[Music]" not in line and "\n" not in line and "\xa0" not in line
    for a, b in zip(cues, cues[1:]):
        assert a["e"] <= b["s"]


def test_lynch_opens_with_whole_static_blocks():
    cues = subtitles.cues_from_json3((FIX / "dS70nEztYws_auto_en-orig.json3").read_bytes(), auto=True)
    assert cues[0]["s"] == 1199
    assert " ".join(cues[0]["lines"]).startswith("There's something magical")
    # A silence ends the block LINGER_MS after its last word at the latest.
    assert all(c["e"] - c["s"] <= 12000 for c in cues)


def _manual(*events):
    return json.dumps({"events": [
        {"tStartMs": s, "dDurationMs": d, "segs": [{"utf8": text}]} for s, d, text in events
    ]}).encode()


def test_a_long_manual_cue_is_split_into_balanced_blocks_in_sequence():
    text = ("in cui dichiara che il suo modello supera i principali test cosmologici "
            "e sarebbe una storia davvero sensazionale se fosse vera")
    cues = subtitles.cues_from_json3(_manual((15200, 8080, text)), auto=False)
    assert len(cues) == 3
    assert cues[0]["s"] == 15200 and cues[-1]["e"] == 15200 + 8080
    assert " ".join(" ".join(c["lines"]) for c in cues) == text
    sizes = [len(" ".join(c["lines"])) for c in cues]
    assert min(sizes) >= 0.3 * max(sizes)  # no stray word left alone on screen


def test_a_word_longer_than_the_width_is_hard_split():
    cues = subtitles.cues_from_json3(_manual((0, 4000, "x" * 70)), auto=False)
    assert all(len(line) <= 30 for c in cues for line in c["lines"])
    assert "".join("".join(c["lines"]) for c in cues) == "x" * 70


def test_overlapping_manual_cues_are_cut_at_the_next_start():
    cues = subtitles.cues_from_json3(_manual((0, 5000, "Primo"), (3000, 4000, "Secondo")), auto=False)
    assert [(c["s"], c["e"]) for c in cues] == [(0, 3000), (3000, 7000)]


def test_tags_markers_and_typography_are_cleaned():
    raw = _manual((0, 2000, "[Music]"), (2000, 2000, ">> “Ciao” — disse… l’amico\xa0mio"))
    cues = subtitles.cues_from_json3(raw, auto=False)
    assert [c["lines"] for c in cues] == [['"Ciao" - disse... l\'amico mio']]


def test_text_between_two_tags_is_kept():
    cues = subtitles.cues_from_json3(_manual((0, 3000, "[Musica] Ciao a tutti [Risate]")), auto=False)
    assert [c["lines"] for c in cues] == [["[Musica] Ciao a tutti [Risate]"]]


def test_a_spaced_tag_in_an_automatic_seg_is_dropped():
    raw = json.dumps({"events": [{"tStartMs": 0, "segs": [{"utf8": "[ Music ]"}]},
                                 {"tStartMs": 500, "segs": [{"utf8": "ciao"}]}]}).encode()
    assert [c["lines"] for c in subtitles.cues_from_json3(raw, auto=True)] == [["ciao"]]


def test_html_entities_are_decoded():
    cues = subtitles.cues_from_json3(_manual((0, 2000, "Tom &amp; Jerry")), auto=False)
    assert cues[0]["lines"] == ["Tom & Jerry"]


@pytest.mark.parametrize("raw", [b"", b"not json", b"{}", b'{"events": []}', b'{"events": [{"tStartMs": 0}]}'])
def test_empty_or_broken_text_gives_no_cues(raw):
    assert subtitles.cues_from_json3(raw, auto=False) == []
    assert subtitles.cues_from_json3(raw, auto=True) == []


def test_auto_block_ends_on_a_pause_and_lingers_at_most_2500_ms():
    def word(t, w):
        return {"tStartMs": t, "segs": [{"utf8": w}]}
    raw = json.dumps({"events": [word(0, "uno"), word(400, " due"), word(9000, "tre")]}).encode()
    cues = subtitles.cues_from_json3(raw, auto=True)
    assert [(c["s"], c["e"], c["lines"]) for c in cues] == [(0, 2900, ["uno due"]), (9000, 11500, ["tre"])]


def test_fetch_tracks_lists_from_extract_info(monkeypatch):
    info = {
        "language": "en",
        "subtitles": {"en": [{"ext": "json3", "url": "u", "name": "English"}]},
        "automatic_captions": {"en-orig": [{"ext": "json3", "url": "u"}], "it": [{"ext": "json3", "url": "u"}]},
    }
    seen = {}

    class FakeYDL:
        def __init__(self, opts):
            seen["opts"] = opts

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, url, download=False):
            seen["call"] = (url, download)
            return info

    monkeypatch.setattr(subtitles.yt_dlp, "YoutubeDL", FakeYDL)

    assert subtitles.fetch_tracks("https://youtube.com/watch?v=x") == subtitles.list_tracks(info)
    assert seen["call"] == ("https://youtube.com/watch?v=x", False)
    assert seen["opts"]["socket_timeout"] == 10
    assert seen["opts"]["skip_download"] is True


# ─── fetch_raw ───────────────────────────────────────────────────

def _fake_ydl(monkeypatch, info, body=b""):
    seen = {"urlopen": [], "instances": []}

    class FakeResponse:
        def read(self):
            return body

    class FakeYDL:
        def __init__(self, opts):
            seen["opts"] = opts
            seen["instances"].append(self)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, url, download=False):
            seen["extract"] = (url, download)
            return info

        def urlopen(self, url):
            seen["urlopen"].append((self, url))
            return FakeResponse()

    monkeypatch.setattr(subtitles.yt_dlp, "YoutubeDL", FakeYDL)
    return seen


_IT_INFO = {
    "language": "en",
    "subtitles": {"it": [{"ext": "vtt", "url": "v"}, {"ext": "json3", "url": "j"}]},
    "automatic_captions": {"en-orig": [{"ext": "json3", "url": "a"}], "it": [{"ext": "json3", "url": "t"}]},
}


def test_fetch_raw_reads_the_json3_of_the_chosen_track(monkeypatch):
    body = (FIX / "OEznawEZZXM_man_it.json3").read_bytes()
    seen = _fake_ydl(monkeypatch, _IT_INFO, body)

    assert subtitles.fetch_raw("https://youtube.com/watch?v=x", "man:it") == body
    assert seen["extract"] == ("https://youtube.com/watch?v=x", False)
    # One session: the signed URL is read by the instance that extracted it.
    assert seen["urlopen"] == [(seen["instances"][0], "j")]
    assert len(seen["instances"]) == 1
    assert seen["opts"]["socket_timeout"] == 10


def test_fetch_raw_reads_the_original_automatic_track(monkeypatch):
    body = (FIX / "dS70nEztYws_auto_en-orig.json3").read_bytes()
    seen = _fake_ydl(monkeypatch, _IT_INFO, body)

    assert subtitles.fetch_raw("u", "auto:en-orig") == body
    assert [u for _, u in seen["urlopen"]] == ["a"]


def test_fetch_raw_raises_for_a_track_that_is_gone(monkeypatch):
    seen = _fake_ydl(monkeypatch, _IT_INFO, (FIX / "OEznawEZZXM_man_it.json3").read_bytes())
    with pytest.raises(subtitles.SubtitleError):
        subtitles.fetch_raw("u", "man:de")
    assert seen["urlopen"] == []


def test_fetch_raw_raises_for_a_track_without_json3(monkeypatch):
    info = {"subtitles": {"it": [{"ext": "vtt", "url": "v"}]}, "automatic_captions": {}}
    seen = _fake_ydl(monkeypatch, info, b"x")
    with pytest.raises(subtitles.SubtitleError):
        subtitles.fetch_raw("u", "man:it")
    assert seen["urlopen"] == []


@pytest.mark.parametrize("body", [b"", b"not json", b'{"events": []}'])
def test_fetch_raw_raises_for_an_empty_body(monkeypatch, body):
    _fake_ydl(monkeypatch, _IT_INFO, body)
    with pytest.raises(subtitles.SubtitleError):
        subtitles.fetch_raw("u", "man:it")


@pytest.mark.parametrize("track_id", ["auto:it", "it", "auto:live_chat", "man:live_chat"])
def test_fetch_raw_never_reads_a_machine_translation(monkeypatch, track_id):
    info = dict(_IT_INFO, subtitles={"live_chat": [{"ext": "json3", "url": "c"}]})
    seen = _fake_ydl(monkeypatch, info, (FIX / "OEznawEZZXM_man_it.json3").read_bytes())
    with pytest.raises(subtitles.SubtitleError):
        subtitles.fetch_raw("u", track_id)
    assert seen["urlopen"] == []
