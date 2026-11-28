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
