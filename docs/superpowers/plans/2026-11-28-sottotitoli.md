# Subtitles Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A `Sottotitoli` command on the paused teletext screen opens the list of subtitle tracks YouTube has for the highlighted video; the chosen track is drawn by the receiver page over the playing video and stays tied to that video.

**Architecture:** A new pure module `crt/subtitles.py` picks tracks from yt-dlp's info dict and turns YouTube's `json3` text into ready-made cues (at most 2 lines of 30 characters). The daemon stores the track list and the choice on `QueueItem`, downloads the raw `json3` lazily in a background task, serves cues at `GET /receiver/cues/{video_id}` and tells the page with a new `subtitles` message. The page draws the cues in an overlay driven by a 100 ms poll of `main.currentTime`. The track list is a second state of `Screen`.

**Tech Stack:** Python 3 asyncio, FastAPI, yt-dlp Python API, pytest / pytest-asyncio; receiver page in plain ES5-style JavaScript for Chrome 90.

**Spec:** `docs/superpowers/specs/2026-11-28-sottotitoli-design.md` (Italian). Read it whole before any task; this plan argues from it.

## Global Constraints

- UI strings are Italian and exact: `Sottotitoli`, `Nessuno`, `Cerco i sottotitoli…`, `Sottotitoli non disponibili`, `Sottotitoli disattivati`, `Sottotitoli: <track name>`, `SOTTOTITOLI`, `Su/Giù = scegli`, `OK = conferma`, `(automatici)`. Code identifiers in English; comments and logs in English (project `CLAUDE.md`, "Language").
- Commit messages in Italian, conventional prefix (`feat:`, `test:`, `docs:`), as in `git log`.
- Subtitle cues: at most 2 lines, at most 30 characters per line, sorted by start, never overlapping.
- Page: Chrome 90, ES5 style like the rest of `crt/receiver_page/index.html` (no `:has()`, container queries, `structuredClone`, top-level `await`). Nothing over the video is animated. Text goes in with `textContent` only.
- Everything drawn over the video sits in a 75%-wide box with `transform: scaleX(1.3333)`, inside the calibration margins (`applyMargins`).
- `PlayerCore` transport commands never suspend (`_finishes_without_suspending` in `tests/test_player_core.py`): every YouTube call runs in a background task.
- A subtitle failure never changes an item's `status` and never fails a video download. No `writesubtitles` options in `download_video`.
- State file stays at version 3. New `QueueItem` fields load with `.get` defaults.
- No new `/control/*` endpoint. Nothing changes in `flipper_app/` or the bridge.
- Machine-translated tracks (automatic captions whose key does not end in `-orig`) and `live_chat` are never listed or fetched.
- Tests: `python -m pytest tests/ -v` inside `.venv` (recreate it with `python -m venv .venv && .venv/bin/pip install -r requirements.txt -e .` if missing). Test files that mutate `config` need the autouse `_restore_config` fixture pattern (project `CLAUDE.md`, "Testing").

## Review Focus

1. A subtitle text download that finishes after the user chose another track, switched video, or deleted the video: nothing is written for the stale choice, no message goes to the page for a video that is not loaded, no exception. Test in Task 6.
2. A `json3` body that is empty, not JSON, or has no `events`: `cues_from_json3` returns `[]` (Task 2); the download treats an empty result as a failure and the route answers 404, never 500 (Tasks 5 and 6).
3. A single word longer than 30 characters (a URL read aloud, a long compound): it is hard-split so no line exceeds 30 characters. Test in Task 2.
4. Human-written cues that overlap in time (two speakers): output cues are still sorted and non-overlapping, each cut at the next one's start. Test in Task 2.
5. The sync removes the video whose track list is open: the list closes with the row, and the next OK acts on the playlist screen without raising. Tests in Tasks 7 and 8.

## File Structure

| File | Responsibility |
|---|---|
| `crt/subtitles.py` (new) | Track selection and naming, `json3` → cues, blocking YouTube fetches. No player or screen knowledge. |
| `crt/config.py` | Subtitle file naming helpers. |
| `crt/library_store.py` | `QueueItem.subtitle_tracks`, `QueueItem.subtitle_track`, file deletion. |
| `crt/daemon.py` | Cleanup keeps subtitle files; startup backfill task. |
| `crt/pipeline.py` | Stores the track list at prepare time; backfill for cached videos. |
| `crt/api.py` | `GET /receiver/cues/{video_id}`. |
| `crt/player_core.py` | `subtitles` message, lazy text download, track list flow, notices. |
| `crt/screen.py` | `subtitles` command, track list state and view. |
| `crt/receiver_page/index.html` | Subtitle overlay; track list rendering. |
| `tests/fixtures/subtitles/*.json3` (new) | Real YouTube texts captured in the trial. |
| `tests/test_subtitles.py` (new) | Tests of `crt/subtitles.py`. |

---

### Task 1: Track selection (`crt/subtitles.py`)

**Files:**
- Create: `crt/subtitles.py`, `tests/test_subtitles.py`
- Create: `tests/fixtures/subtitles/` (three files from the local branch `spike/subtitles-overlay`)

**Interfaces:**
- Produces: `list_tracks(info: dict) -> list[dict]`, each track `{"id": str, "name": str}`; `track_name(tracks: list[dict] | None, track_id: str | None) -> str | None`; `is_auto(track_id: str) -> bool`.
- Track ids: `"man:<yt-dlp subtitles key>"` (e.g. `man:en-GB`) and `"auto:<automatic_captions key>"` (always ends in `-orig`, e.g. `auto:en-orig`).

- [ ] **Step 1: Bring in the fixtures**

```bash
mkdir -p tests/fixtures/subtitles
for f in dS70nEztYws_auto_en-orig OEznawEZZXM_man_it OEznawEZZXM_man_en-GB g3_TqjSLyLk_man_en; do
  git show spike/subtitles-overlay:spike/fixtures/$f.json3 > tests/fixtures/subtitles/$f.json3
done
```

The branch is local to this repository (not on origin). If `git show` fails, stop and report: do not regenerate the files from YouTube.

- [ ] **Step 2: Write the failing tests** in `tests/test_subtitles.py`

```python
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
```

- [ ] **Step 3: Run them and see them fail**

Run: `python -m pytest tests/test_subtitles.py -v`
Expected: FAIL, `ModuleNotFoundError: No module named 'crt.subtitles'`

- [ ] **Step 4: Implement `list_tracks`, `track_name`, `is_auto` in `crt/subtitles.py`**

Rules the tests do not fully pin:
- Base language of a key: the part before the first `-` (`en-GB` → `en`, `zh-TW` → `zh`, `en-orig` → `en`).
- Spoken language: `info["language"]` when set; otherwise the base of the only `-orig` key in `automatic_captions`; otherwise unknown. The automatic track is `f"{spoken}-orig"` when that key exists.
- Native names: `{"en": "English", "it": "Italiano", "de": "Deutsch", "es": "Español", "fr": "Français", "pt": "Português"}`. A regional key appends the region in parentheses, upper-cased, with `GB` shown as `UK` (`pt-BR` → `Português (BR)`). Other languages: the `name` of the track's first format, else the key.
- Left out (the Bedstead font has no glyphs for them): base in `{"ar", "fa", "ur", "zh", "ja", "ko", "my", "th", "hi", "bn", "ta", "te", "ml", "kn", "gu", "mr", "pa", "ne", "si", "km", "lo", "ka", "hy", "am"}`.
- Order: tracks of the spoken language (manual, exact code before regional ones, then the automatic one), then base `it`, then base `en`, then the rest sorted by name.

- [ ] **Step 5: Run the tests and see them pass**

Run: `python -m pytest tests/test_subtitles.py -v`
Expected: PASS

- [ ] **Step 6: Commit**

```bash
git add crt/subtitles.py tests/test_subtitles.py tests/fixtures/subtitles
git commit -m "feat: scelta delle tracce dei sottotitoli dai dati di yt-dlp"
```

---

### Task 2: `json3` → cues (`crt/subtitles.py`)

**Files:**
- Modify: `crt/subtitles.py`, `tests/test_subtitles.py`

**Interfaces:**
- Produces: `cues_from_json3(raw: bytes, *, auto: bool, width: int = SUB_WIDTH) -> list[dict]`, each cue `{"s": int, "e": int, "lines": list[str]}` (milliseconds). Constants `SUB_WIDTH = 30`, `MAX_LINES = 2`, `GAP_MS = 1200`, `LINGER_MS = 2500`.

- [ ] **Step 1: Write the failing tests** (append to `tests/test_subtitles.py`)

```python
import json
import pathlib

import pytest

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
```

- [ ] **Step 2: Run them and see them fail**

Run: `python -m pytest tests/test_subtitles.py -v`
Expected: the new tests FAIL with `AttributeError: module 'crt.subtitles' has no attribute 'cues_from_json3'`

- [ ] **Step 3: Implement `cues_from_json3`**

The format, as captured (see the fixtures): `events[]` with `tStartMs`, optional `dDurationMs`, optional `segs[]`; each seg has `utf8` and, in automatic tracks, `tOffsetMs` relative to the event. Automatic tracks also carry events whose only seg is `"\n"` (ignore them) and a first event with no `segs`.

Cleaning, both kinds: `html.unescape`; `‘ ’` → `'`; `“ ”` → `"`; `– —` → `-`; `…` → `...`; `\xa0` → space; remove `>>`; collapse whitespace. Drop a word (automatic) or a cue (manual) that is only a bracketed tag (`^\[.*\]$`).

Automatic (`auto=True`), the algorithm tried on the TV:

```python
# words = [(start_ms, text)] in order, cleaned, tags dropped
# Fill a line greedily up to `width`; a third line starts a new block.
# A gap of more than GAP_MS between two words closes the block before the second.
# A word ending in . ? ! that leaves the second line at least width // 2 long closes the block after it.
# Block start = its first word's time.
# Block end = min(next block's start, last word's time + LINGER_MS).
```

Manual (`auto=False`): join the cue's segs, clean, then wrap to `width` (`textwrap.wrap` with `break_long_words=True`). `n = ceil(lines / MAX_LINES)` blocks. Balance: re-wrap at the smallest width that still gives at most `n * MAX_LINES` lines, so the last block is not a stray word. Split the cue's `[tStartMs, tStartMs + dDurationMs]` among the blocks in proportion to their character counts (a missing `dDurationMs` counts as 3000). After all cues: cut each cue's end at the next cue's start and drop cues left with `e <= s`.

Any exception while parsing returns `[]`.

- [ ] **Step 4: Run the tests and see them pass**

Run: `python -m pytest tests/test_subtitles.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add crt/subtitles.py tests/test_subtitles.py
git commit -m "feat: battute dei sottotitoli dal json3 di YouTube, due righe da 30 caratteri"
```

---

### Task 3: Item fields and files

**Files:**
- Modify: `crt/config.py` (after `preview_filename`), `crt/library_store.py` (`QueueItem`, `to_dict`, `from_dict`, `delete_files`), `crt/daemon.py` (`cleanup_temp_files`)
- Test: `tests/test_config.py`, `tests/test_library_store.py`, `tests/test_state_persistence.py`, `tests/test_daemon.py`

**Interfaces:**
- Produces:
  - `config.subtitle_filename(video_id: str, track_id: str) -> str` → `f"{video_id}_subs_{track_id.replace(':', '-')}.json3"`
  - `config.SUBTITLE_INFIX = "_subs_"`
  - `QueueItem.subtitle_tracks: list[dict] | None = None` (`None` unknown, `[]` none found)
  - `QueueItem.subtitle_track: str | None = None` (chosen track id; `None` = off)
  - `QueueItem.subtitle_path() -> str | None` (path in `TEMP_DIR` of the chosen track's raw file, `None` when off or no `video_id`)

- [ ] **Step 1: Write the failing tests**

`tests/test_config.py`:
```python
def test_subtitle_filename_carries_video_and_track():
    assert config.subtitle_filename("dS70nEztYws", "auto:en-orig") == "dS70nEztYws_subs_auto-en-orig.json3"
```

`tests/test_state_persistence.py` (use that file's existing save/load helpers and temp paths):
```python
def test_subtitle_fields_round_trip(tmp_path):
    # item with subtitle_tracks=[{"id": "man:it", "name": "Italiano"}], subtitle_track="man:it"
    # save_state → load_state → both fields equal
def test_state_file_without_subtitle_fields_loads_with_defaults(tmp_path):
    # a v3 file whose items lack both keys → subtitle_tracks is None, subtitle_track is None
```

`tests/test_library_store.py` (TEMP_DIR patched to `tmp_path` as the file's other file tests do):
```python
def test_requeue_keeps_the_subtitle_choice():
    # item.subtitle_track = "man:it"; item.requeue(); still "man:it", tracks kept
def test_delete_files_removes_every_subtitle_file_of_the_video(tmp_path):
    # write a_subs_man-it.json3, a_subs_auto-en-orig.json3, ab_subs_man-it.json3
    # QueueItem(video_id="a").delete_files() → the first two gone, the third still there
def test_subtitle_path():
    # off → None; subtitle_track="man:it", video_id="a" → TEMP_DIR/a_subs_man-it.json3
```

`tests/test_daemon.py` (beside the existing `cleanup_temp_files` tests):
```python
def test_cleanup_keeps_old_subtitle_files_of_library_videos(tmp_path):
    # old a_subs_man-it.json3 with "a" in the library → kept
    # old zz_subs_man-it.json3 with no such video → removed
```

- [ ] **Step 2: Run them and see them fail**

Run: `python -m pytest tests/test_config.py tests/test_library_store.py tests/test_state_persistence.py tests/test_daemon.py -v`
Expected: the new tests FAIL (missing attribute / helper)

- [ ] **Step 3: Implement**

- `delete_files` matches by prefix `f"{video_id}{SUBTITLE_INFIX}"` over `os.listdir(TEMP_DIR)`, independent of `filename`; skip when `video_id` is empty.
- `cleanup_temp_files` skips any file whose name starts with `f"{item.video_id}{SUBTITLE_INFIX}"` for an item in the library.
- `requeue` is left as it is (it already keeps unknown fields); the test pins it.

- [ ] **Step 4: Run the whole suite**

Run: `python -m pytest tests/ -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add crt/config.py crt/library_store.py crt/daemon.py tests/test_config.py tests/test_library_store.py tests/test_state_persistence.py tests/test_daemon.py
git commit -m "feat: tracce e scelta dei sottotitoli sul video, con i loro file in cache"
```

---

### Task 4: Track list at prepare time and startup backfill

**Files:**
- Modify: `crt/subtitles.py`, `crt/pipeline.py` (`fetch_title`, `_prepare_one`, new `backfill_subtitle_tracks`), `crt/daemon.py` (task list near `duration_backfill`)
- Test: `tests/test_subtitles.py`, `tests/test_pipeline.py`

**Interfaces:**
- Consumes: `subtitles.list_tracks` (Task 1), `QueueItem.subtitle_tracks` (Task 3).
- Produces:
  - `subtitles.YDL_OPTS = {"quiet": True, "no_warnings": True, "skip_download": True, "socket_timeout": 10}`
  - `subtitles.fetch_tracks(url: str) -> list[dict]` (blocking; raises on network errors)
  - `pipeline.fetch_metadata(url: str) -> tuple[str, str, float, list[dict]]` (title, video_id, duration, tracks)
  - `PipelineWorker.backfill_subtitle_tracks(pause_s: float = 20.0) -> None`
  - `fetch_title` keeps its 3-tuple and becomes a wrapper over `fetch_metadata`.

- [ ] **Step 1: Write the failing tests**

`tests/test_pipeline.py`:
```python
async def test_fetch_metadata_returns_the_track_list():
    # patch yt_dlp.YoutubeDL as test_fetch_title does; info has
    # subtitles={"en": [{"ext": "json3", "url": "u", "name": "English"}]}, language="en"
    # → fourth element == [{"id": "man:en", "name": "English"}]

async def test_prepare_one_stores_the_track_list(monkeypatch, tmp_path):
    # monkeypatch pl.fetch_metadata to return ("T", "abc", 10.0, [{"id": "man:en", "name": "English"}])
    # on a cache-hit item → item.subtitle_tracks == that list

async def test_prepare_one_keeps_a_known_track_list_when_youtube_gives_none(monkeypatch, tmp_path):
    # item.subtitle_tracks already [{"id": "man:en", ...}]; fetch_metadata returns [] → unchanged

async def test_backfill_fills_only_ready_items_with_unknown_tracks(monkeypatch):
    # items: a (ready, None), b (ready, [] already known), c (queued, None), d (ready, None, fetch raises)
    # monkeypatch subtitles.fetch_tracks; await worker.backfill_subtitle_tracks(pause_s=0)
    # → a filled; b untouched and not asked; c not asked; d stays None; no exception
```

Update the existing tests that monkeypatch `pl.fetch_title` for `_prepare_one` (`tests/test_pipeline.py:283` and the others found by `grep -n "fetch_title" tests/`) to patch `pl.fetch_metadata` with a 4-tuple; `test_fetch_title*` keep testing the wrapper.

`tests/test_subtitles.py`:
```python
def test_fetch_tracks_lists_from_extract_info(monkeypatch):
    # fake yt_dlp.YoutubeDL context manager whose extract_info(url, download=False) returns an info dict
    # → fetch_tracks(url) == list_tracks(info); the options passed include socket_timeout 10
```

- [ ] **Step 2: Run them and see them fail**

Run: `python -m pytest tests/test_pipeline.py tests/test_subtitles.py -v`
Expected: the new tests FAIL

- [ ] **Step 3: Implement**

- `_prepare_one` calls `fetch_metadata`; it sets `item.subtitle_tracks = tracks` when `tracks` is non-empty or the item's list is still `None`.
- `backfill_subtitle_tracks`: for each item with `subtitle_tracks is None` and `cache_file_present()`, `await asyncio.to_thread(subtitles.fetch_tracks, item.url)`; log and continue on any exception; `await asyncio.sleep(pause_s)` between videos; call `self.notify()` after each fill.
- `crt/daemon.py`: add `asyncio.create_task(pipeline.backfill_subtitle_tracks(), name="subtitle_tracks_backfill")` after `duration_backfill`, with a one-line comment like its neighbours.

- [ ] **Step 4: Run the whole suite**

Run: `python -m pytest tests/ -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add crt/subtitles.py crt/pipeline.py crt/daemon.py tests/test_pipeline.py tests/test_subtitles.py
git commit -m "feat: l'elenco delle tracce si salva alla preparazione e si recupera all'avvio"
```

---

### Task 5: Text download and cues route

**Files:**
- Modify: `crt/subtitles.py`, `crt/api.py` (beside the other `/receiver/*` routes)
- Test: `tests/test_subtitles.py`, `tests/test_api.py`

**Interfaces:**
- Consumes: `cues_from_json3`, `is_auto` (Tasks 1-2), `QueueItem.subtitle_path()` (Task 3).
- Produces:
  - `class subtitles.SubtitleError(Exception)`
  - `subtitles.fetch_raw(url: str, track_id: str) -> bytes` (blocking): one `YoutubeDL(YDL_OPTS)` session does `extract_info(url, download=False)`, finds the `json3` format of that track (`info["subtitles"][key]` for `man:`, `info["automatic_captions"][key]` for `auto:`) and reads it with `ydl.urlopen(fmt["url"]).read()`. Raises `SubtitleError` when the track or its `json3` format is missing, or when `cues_from_json3` of the body is empty.
  - `GET /receiver/cues/{video_id}` → `200` JSON list of cues, header `Cache-Control: no-store`; `404` when no library item has that `video_id`, its `subtitle_track` is `None`, its file is absent, or the file yields no cues. Plain `def` (blocking file read runs in the threadpool). The item is resolved through the library; the id is never joined into a path.

- [ ] **Step 1: Write the failing tests**

`tests/test_subtitles.py`:
```python
def test_fetch_raw_reads_the_json3_of_the_chosen_track(monkeypatch):
    # fake YoutubeDL: extract_info returns subtitles {"it": [{"ext": "vtt", "url": "v"}, {"ext": "json3", "url": "j"}]}
    # urlopen("j").read() returns the bytes of fixtures/OEznawEZZXM_man_it.json3
    # → fetch_raw(url, "man:it") == those bytes; urlopen was called on the same YoutubeDL instance

def test_fetch_raw_raises_for_a_track_that_is_gone(monkeypatch):
    # info without "de" → pytest.raises(SubtitleError) for "man:de"

def test_fetch_raw_raises_for_an_empty_body(monkeypatch):
    # urlopen(...).read() returns b"" → pytest.raises(SubtitleError)

def test_fetch_raw_never_reads_a_machine_translation(monkeypatch):
    # "auto:it" (no -orig) → pytest.raises(SubtitleError) without calling urlopen
```

`tests/test_api.py` (with that file's app/client fixtures and a tmp `TEMP_DIR`):
```python
def test_cues_route_serves_the_chosen_track(...):
    # item a, subtitle_track="man:it", file a_subs_man-it.json3 = the Italian fixture
    # GET /receiver/cues/a → 200, list, first cue has "s", "e", "lines"; Cache-Control == "no-store"
def test_cues_route_404s(...):
    # unknown video; item with subtitle_track None; chosen track without file; file with b"not json"
    # each → 404
```

- [ ] **Step 2: Run them and see them fail**

Run: `python -m pytest tests/test_subtitles.py tests/test_api.py -v`
Expected: the new tests FAIL

- [ ] **Step 3: Implement `SubtitleError`, `fetch_raw` and the route**

- [ ] **Step 4: Run the tests and see them pass**

Run: `python -m pytest tests/test_subtitles.py tests/test_api.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add crt/subtitles.py crt/api.py tests/test_subtitles.py tests/test_api.py
git commit -m "feat: scaricamento del testo dei sottotitoli e rotta delle battute per la pagina"
```

---

### Task 6: `subtitles` message and the overlay in the page

**Files:**
- Modify: `crt/player_core.py` (`__init__`, `_cast`, `_on_receiver_connect`, new helpers), `crt/daemon.py` (nothing unless a callback needs wiring), `crt/receiver_page/index.html`
- Test: `tests/test_player_core.py`, `tests/test_receiver_page.py`

**Interfaces:**
- Consumes: `subtitles.fetch_raw`, `subtitles.SubtitleError`, `subtitles.track_name` (Tasks 1, 5); `config.subtitle_filename`, `QueueItem.subtitle_path()` (Task 3); route `/receiver/cues/{video_id}` (Task 5).
- Produces:
  - `PlayerCore.__init__(..., fetch_subtitles: Callable[[str, str], bytes] = subtitles.fetch_raw)`
  - Message `{"type": "subtitles", "src": <media URL of the video>, "url": <"/receiver/cues/{video_id}?t={track_id}" or None>, "notice": <str or None>}`
  - `PlayerCore._send_load(item: QueueItem, *, autoplay: bool) -> None`: sends `load`, then `_send_subtitles(item)`. It replaces the three `load` literals (`_cast`, and the two in `_on_receiver_connect`).
  - `PlayerCore._send_subtitles(item: QueueItem, notice: str | None = None) -> None`: `url` is set only when `item.subtitle_track` is set and its file exists; when the track is set and the file is missing it sends `url: None` and calls `_ensure_subtitles(item)`.
  - `PlayerCore._ensure_subtitles(item: QueueItem, *, announce: bool = False) -> None`: starts at most one background download per `(video_id, track_id)`; never awaits.
  - Constant `SUBTITLES_UNAVAILABLE_NOTICE = "Sottotitoli non disponibili"` (in `crt/screen.py`, imported like `NOT_READY_NOTICE`).

Download task behaviour: `raw = await asyncio.to_thread(self._fetch_subtitles, item.url, track_id)` under `asyncio.wait_for(..., 30)`; write to a temp name in `TEMP_DIR` then `os.replace` onto `config.subtitle_filename(...)` (both in `asyncio.to_thread`). Afterwards, only if the item is still in the library and `item.subtitle_track == track_id` and `item.video_id == self._loaded_video_id` and the state is `playing` or `paused`: send `_send_subtitles(item, notice=...)` with notice `f"Sottotitoli: {name}"` when `announce` else `None`. If the item left the library, delete the file just written. On `SubtitleError`, timeout or any other exception: log a warning, keep `item.subtitle_track` and `item.status`, and, under the same "still loaded" condition, send `{"type": "subtitles", "src": ..., "url": None, "notice": SUBTITLES_UNAVAILABLE_NOTICE}`.

- [ ] **Step 1: Write the failing daemon tests** in `tests/test_player_core.py` (use `_make_player`, `drain`, `loads`, `_write_cache_file`, `_paused_on`; add a helper `subs(msgs)` like `loads`)

```python
async def test_cast_sends_subtitles_off_after_load():
    # item without a choice → after pc.play("a"): the message after the load is
    # {"type": "subtitles", "src": <same url as the load>, "url": None, "notice": None}

async def test_cast_sends_the_cues_url_when_the_text_is_cached():
    # item.subtitle_track = "man:it", file a_subs_man-it.json3 written
    # → subtitles url == "/receiver/cues/a?t=man:it"

async def test_cast_downloads_a_missing_text_in_the_background_then_tells_the_page():
    # fetch_subtitles fake blocks on a threading.Event; r = _finishes_without_suspending(pc.play("a"))
    # first subtitles message has url None; release; await the task
    # → file written with the fake's bytes; a second subtitles message with the cues url, notice None

async def test_two_casts_start_one_download():
    # fake counts calls; cast, stop, cast again while the first download is blocked → 1 call

async def test_failed_download_keeps_choice_and_status_and_shows_the_notice():
    # fake raises SubtitleError → item.subtitle_track unchanged, item.status == "playing",
    # last subtitles message == {..., "url": None, "notice": "Sottotitoli non disponibili"}

async def test_download_that_ends_after_the_video_changed_sends_nothing():   # Review Focus 1
    # start on "a" (blocked), pc.next() to "b", release → no subtitles message with a's src after b's load

async def test_download_that_ends_after_the_track_changed_is_not_announced():   # Review Focus 1
    # blocked on "man:it"; set item.subtitle_track = "man:en"; release → no cues url for man:it is sent

async def test_download_that_ends_after_the_video_was_deleted_leaves_no_file():   # Review Focus 1
    # blocked; delete the item from the library; release → no a_subs_* file in TEMP_DIR, no exception

async def test_reconnect_sends_load_then_subtitles():
    # playing "a" with cached text; a new subscriber connects → it receives load then subtitles with the url

async def test_reconnect_while_paused_sends_subtitles_before_the_screen():
    # paused on "a" with cached text → load, subtitles, screen
```

- [ ] **Step 2: Run them and see them fail**

Run: `python -m pytest tests/test_player_core.py -v -k "subtitles or download"`
Expected: FAIL

- [ ] **Step 3: Implement the daemon side** (`_send_load`, `_send_subtitles`, `_ensure_subtitles`, constructor argument)

- [ ] **Step 4: Run the whole suite**

Run: `python -m pytest tests/ -v`
Expected: PASS. Existing tests that list the exact messages after a `load` may need the new `subtitles` message added to their expectations: update the expectation, do not drop the message.

- [ ] **Step 5: Write the failing page tests** in `tests/test_receiver_page.py`

```python
def test_page_handles_the_subtitles_message():
    src = PAGE.read_text()
    assert re.search(r"case ['\"]subtitles['\"]", src)


def test_subtitle_overlay_keeps_the_measures_chosen_on_the_tv():
    src = PAGE.read_text()
    assert "SUB_COLS = 32" in src                 # 25% larger than the 40-column grid
    assert "rgba(0, 0, 0, .5)" in src             # black box at 50%
    assert 'id="subs"' in src and "#subs .stretch" in src


def test_subtitle_text_is_never_injected_as_html():
    src = PAGE.read_text()
    assert "innerHTML" not in src
```

Also add `"subtitles"` to the tuple in `test_page_handles_every_message_type`.

- [ ] **Step 6: Implement the overlay in `crt/receiver_page/index.html`**

Layout, as approved on the TV:
- `<div id="subs"><div class="box"><div class="stretch" id="substretch"><div id="subtext"></div></div></div></div>` right after `<video id="main">`, `z-index: 1`, `pointer-events: none`, never `display: none` (its box is measured). `applyMargins` gives `#subs` the same padding as `#screen`.
- `#subtext`: absolute, `left: 0; right: 0; bottom: 0`, centred, Bedstead, `white-space: pre`, colour `#f0f0f0`. Each line is a `div` holding one `span` with `display: inline-block; background: rgba(0, 0, 0, .5); padding: 0 1ch`.
- Font: `SUB_COLS = 32`. Size it like `fitGrid` does for the grid (probe of `COLS` letters at 100px against the stretch box width, capped by the row height), then multiply font size and line height by `COLS / SUB_COLS`; letter spacing 0.

Behaviour:
- State `subs = { src, url, cues, notice, noticeUntil }`. On `subtitles{src, url, notice}`: store; fetch `url` when it differs from the one held (`fetch(url).then(r => r.ok ? r.json() : null)`, dropping a reply that no longer matches `subs.url`); `url: null` clears the cues. A `notice` is shown for 2000 ms from its arrival.
- A 100 ms `setInterval`, running only while there are cues or a live notice (start and stop it as `setSnow` does with its timer).
- Each tick draws nothing unless: `view === null`, `subs.src === currentSrc()`, `main.readyState >= 2`, `!main.seeking`, `pending === null`, `mainStale === null`, `priming === null`, and `#cal` is hidden.
- When drawing: the cue with `s <= currentTime * 1000 < e` (binary search); if there is none and the notice is live, the notice as a one-line cue. Touch the DOM only when what is shown changes.
- `load` and `blank` need no change: a cue set for another `src` is simply not drawn.

Reference for the measures and the tick: `git show spike/subtitles-overlay:crt/receiver_page/index.html` (throwaway code; do not copy its spike-only controls, its telemetry or its use of the `error` report).

- [ ] **Step 7: Run the whole suite**

Run: `python -m pytest tests/ -v`
Expected: PASS

- [ ] **Step 8: Commit**

```bash
git add crt/player_core.py crt/screen.py crt/receiver_page/index.html tests/test_player_core.py tests/test_receiver_page.py
git commit -m "feat: la pagina disegna i sottotitoli scelti sopra il video"
```

---

### Task 7: Track list in `Screen`

**Files:**
- Modify: `crt/screen.py`
- Test: `tests/test_screen.py`

**Interfaces:**
- Produces:
  - `LABELS["subtitles"] = "Sottotitoli"`; `Screen.commands()` → `["resume", "subtitles", "delete"] (+ "stop") + player commands` when there are items.
  - Constants: `TRACKS_NONE = "Nessuno"`, `TRACKS_SEARCHING = "Cerco i sottotitoli…"`, `TRACKS_HELP = "OK = conferma"`, `SUBTITLES_UNAVAILABLE_NOTICE = "Sottotitoli non disponibili"` (already added in Task 6), `SUBTITLES_OFF_NOTICE = "Sottotitoli disattivati"`.
  - `Screen.tracks_video_id: str | None` (the list is open when not `None`), `Screen.tracks: list[dict] | None` (`None` while searching).
  - `Screen.open_tracks(video_id: str, tracks: list[dict] | None, current: str | None) -> None`
  - `Screen.set_tracks(tracks: list[dict], current: str | None) -> None`
  - `Screen.close_tracks() -> None`
  - `Screen.move_track(delta: int) -> bool` (False while searching)
  - `Screen.selected_track() -> str | None` (`None` for `Nessuno`)
  - `Screen.tracks_searching: bool` (property)
  - `view()["tracks"]`: `None` when closed, else `{"title": str, "count": int, "page": int, "pages": int, "searching": bool, "rows": [{"text": str, "selected": bool}]}`. With the list open: `view["commands"] == []` and `view["help"] == TRACKS_HELP`.

- [ ] **Step 1: Write the failing tests** in `tests/test_screen.py` (with its `items` and `view` helpers)

```python
TRACKS = [{"id": "man:en-GB", "name": "English (UK)"}, {"id": "auto:en-orig", "name": "English (automatici)"},
          {"id": "man:it", "name": "Italiano"}]


def test_subtitles_is_the_second_command_and_always_there():
    # paused: ["resume", "subtitles", "delete", "stop", "calibrate", "loop", "sync", "power"]
    # stopped: ["resume", "subtitles", "delete", "calibrate", "loop", "sync", "power"]
    # no items: only the player commands

def test_first_view_of_the_command_row_still_fits_the_selected_command():
    # select each command in turn; for every index, _fits(labels, view["command_first"], index) is True

def test_open_tracks_highlights_the_first_track_when_subtitles_are_off():
    # open_tracks("a", TRACKS, None) → selected_track() == "man:en-GB"

def test_open_tracks_highlights_the_current_choice():
    # open_tracks("a", TRACKS, "man:it") → selected_track() == "man:it"

def test_open_tracks_with_a_choice_no_longer_listed_highlights_the_first_track():
    # current "man:de" → "man:en-GB"

def test_move_track_wraps_over_nessuno_and_the_tracks():
    # from first track: -1 → None (Nessuno); -1 again → "man:it"; +1 → None

def test_tracks_view():
    # view["tracks"] == {"title": <item title>, "count": 3, "page": 1, "pages": 1, "searching": False,
    #   "rows": [{"text": "Nessuno", "selected": False}, {"text": "English (UK)", "selected": True}, ...]}
    # view["commands"] == [] and view["help"] == "OK = conferma"

def test_more_than_ten_entries_go_to_a_second_page():
    # 12 tracks → 13 entries, pages == 2; selecting entry 11 gives page == 2 with 3 rows

def test_searching_list_is_empty_and_ignores_moves():
    # open_tracks("a", None, None) → tracks_searching, view["tracks"]["rows"] == [], ["searching"] True
    # move_track(+1) is False; selected_track() is None

def test_set_tracks_fills_a_searching_list():
    # open_tracks("a", None, None); set_tracks(TRACKS, None) → not searching, first track selected

def test_close_tracks_keeps_the_subtitles_command_selected():
    # command_index on "subtitles"; open, close → selected_command(...) == "subtitles", view["tracks"] is None

def test_list_closes_when_its_video_leaves_the_playlist():   # Review Focus 5
    # open on "a"; fix_selection(items without "a", cursor) → tracks_video_id is None

def test_moving_the_row_or_the_command_is_not_reachable_with_the_list_open():
    # move() and move_command() called with the list open close it first (defensive: PlayerCore routes keys)
```

- [ ] **Step 2: Run them and see them fail**

Run: `python -m pytest tests/test_screen.py -v`
Expected: the new tests FAIL

- [ ] **Step 3: Implement**

- Selection index: 0 is `Nessuno`, `i + 1` is `tracks[i]`. Pages of `ROWS_PER_PAGE` entries, the page of the selected one.
- `count` is the number of tracks, without `Nessuno`.
- `title` is the title of the item `tracks_video_id`.
- Background, flash, night, `state`, `rows` and the other view fields stay as today.

- [ ] **Step 4: Run the tests and see them pass**

Run: `python -m pytest tests/test_screen.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add crt/screen.py tests/test_screen.py
git commit -m "feat: comando Sottotitoli ed elenco delle tracce nella schermata"
```

---

### Task 8: Keys, lookup and notices in `PlayerCore`; the list in the page; docs

**Files:**
- Modify: `crt/player_core.py` (`__init__`, `_screen_select`, `_move_row`, `_move_command`, `_explicit_command`, new helpers), `crt/receiver_page/index.html` (`COMMAND_COLOURS`, `lines`, `bottomLine`, header subpage), `CLAUDE.md`
- Test: `tests/test_player_core.py`, `tests/test_receiver_page.py`

**Interfaces:**
- Consumes: `Screen` track list API (Task 7); `_send_subtitles`, `_ensure_subtitles` (Task 6); `subtitles.fetch_tracks`, `subtitles.track_name` (Tasks 1, 4).
- Produces: `PlayerCore.__init__(..., fetch_tracks: Callable[[str], list[dict]] = subtitles.fetch_tracks)`.

Behaviour (spec sections "Come si scelgono", "Tasti nell'elenco", "Mentre cerca", "Avvisi"):

| Key, list closed | Effect |
|---|---|
| OK on `Sottotitoli`, row not ready (`not item.cache_file_present()`) | As `Riprendi` on an unready row: requeue a stale filename, flash `Non ancora pronto`, `_NO_PLAYABLE`. |
| OK on `Sottotitoli`, `item.subtitle_tracks` non-empty | `screen.open_tracks(video_id, tracks, item.subtitle_track)`, redraw, `_DID_ACTION`. |
| OK on `Sottotitoli`, tracks `None` or `[]` | `screen.open_tracks(video_id, None, None)`, redraw, start the lookup task, `_DID_ACTION`. |

| Key, list open | Effect |
|---|---|
| `next` / `prev` | `screen.move_track(±1)`, redraw, `_DID_ACTION`; while searching `_NO_PLAYABLE`, nothing sent. |
| `seek/*` | `screen.close_tracks()`, redraw, `_DID_ACTION`. No change to the choice. |
| OK while searching | `_NO_PLAYABLE`, nothing sent. |
| OK on an entry | Confirm (below). |
| Explicit commands (`_explicit_command` callers, `stop`, `delete_request`, `play`) | Close the list first, choice unchanged, then act as on the playlist. |

Night phase and `_touch()` are unchanged: `_wake_if_night` already runs before these paths.

Confirm: `choice = screen.selected_track()`; the item is the one of `screen.tracks_video_id` (gone from the library → close the list, redraw, `_NO_ITEMS`). `previous = item.subtitle_track`; `item.subtitle_track = choice`; close the list. Notice: `f"Sottotitoli: {name}"` when `choice` is set; `SUBTITLES_OFF_NOTICE` when `choice is None and previous is not None`; none otherwise. Then play as `Riprendi`/`Riproduci` does: the loaded video resumes (`_resume()`), another row is cast (`_cast(item)`; not ready → flash `Non ancora pronto`, the choice stays). Exactly one `subtitles` message for that video carries the notice: when the text is cached it goes with the cues url; when it must be downloaded, the first message has `url: None` and no notice, and the download is started with `announce=True` so its result carries `Sottotitoli: <name>` (or `Sottotitoli non disponibili`).

Lookup task: `tracks = await asyncio.to_thread(self._fetch_tracks, item.url)` under `asyncio.wait_for(..., 30)`, one per video at a time. On success store `item.subtitle_tracks = tracks`. Then, only if the same `Screen` still has the list open on that video and is searching: non-empty → `screen.set_tracks(tracks, item.subtitle_track)` and redraw; empty or failed → `screen.close_tracks()` and `_flash(SUBTITLES_UNAVAILABLE_NOTICE)`. A failed lookup leaves `item.subtitle_tracks` as it was.

- [ ] **Step 1: Write the failing daemon tests** in `tests/test_player_core.py`

```python
async def test_ok_on_sottotitoli_opens_the_list_of_the_highlighted_video():
    # paused on "a" with tracks; seek forward once (→ "subtitles"); toggle
    # → last screen view has tracks with rows ["Nessuno", ...]; state still "paused"

async def test_ok_on_sottotitoli_for_an_unready_row_flashes_not_ready():
    # → view flash == "Non ancora pronto", tracks None, did_action False

async def test_confirm_on_the_paused_video_resumes_with_cached_text_and_announces():
    # text file present → messages: screen None, play, subtitles{url "/receiver/cues/a?t=man:en-GB",
    #   notice "Sottotitoli: English (UK)"}; item.subtitle_track == "man:en-GB"; state "playing"

async def test_confirm_starts_the_download_and_the_result_announces():
    # no file; fetch_subtitles fake → toggle returns without suspending; then a subtitles message
    #   with the url and notice "Sottotitoli: English (UK)"

async def test_confirm_nessuno_turns_them_off_and_says_so():
    # previous "man:it" → subtitle_track None; subtitles{url None, notice "Sottotitoli disattivati"}

async def test_confirm_nessuno_when_already_off_says_nothing():
    # → subtitles{url None, notice None}

async def test_confirm_on_another_row_plays_that_video_with_its_subtitles():
    # paused on "a", list opened on "b" → load of b follows; a's position saved; b.subtitle_track set

async def test_left_and_right_close_the_list_without_changing_the_choice():
async def test_up_and_down_move_inside_the_list_not_the_playlist():
    # selected_video_id unchanged

async def test_unknown_tracks_open_a_searching_list_and_fill_it():
    # item.subtitle_tracks None; fetch_tracks fake blocked → view tracks searching;
    # toggle, next, prev → did_action False, nothing sent; release
    # → item.subtitle_tracks stored; view shows the rows with the first track selected

async def test_empty_stored_list_looks_again():
    # item.subtitle_tracks == [] → fetch_tracks is called

async def test_lookup_with_no_tracks_or_an_error_goes_back_with_the_notice():
    # fake returns [] (then: raises) → view tracks None, flash "Sottotitoli non disponibili"

async def test_lookup_that_ends_after_the_list_was_closed_only_stores_the_result():
    # blocked; seek/back closes; release → item.subtitle_tracks stored; no list reopened, no flash

async def test_explicit_commands_close_the_list_and_act():
    # with the list open: toggle_loop() → list closed, choice unchanged, loop toggled
    # delete_request() → list closed and the delete confirmation shown on the highlighted row

async def test_sync_removal_of_the_lists_video_closes_the_list():   # Review Focus 5
    # list open on "b"; remove "b" from the library; pc.refresh_screen() → view tracks None;
    # a following toggle does not raise

async def test_open_list_commands_do_not_suspend():
    # _finishes_without_suspending for toggle (open), toggle (confirm), next, seek_relative
```

- [ ] **Step 2: Run them and see them fail**

Run: `python -m pytest tests/test_player_core.py -v -k "sottotitoli or list or lookup or confirm or nessuno"`
Expected: FAIL

- [ ] **Step 3: Implement the `PlayerCore` side**

- [ ] **Step 4: Run the whole suite**

Run: `python -m pytest tests/ -v`
Expected: PASS

- [ ] **Step 5: Write the failing page tests** in `tests/test_receiver_page.py`

```python
def test_page_draws_the_track_list():
    src = PAGE.read_text()
    assert "SOTTOTITOLI" in src and "Su/Giù = scegli" in src
    assert re.search(r"subtitles:\s*C\.white", src)   # command colour, shared with Spegni
    assert "v.tracks" in src
```

- [ ] **Step 6: Implement the list in the page** (`lines(v)` when `v.tracks` is set)

```
row 1   header as today, subpage n/m from v.tracks.page / v.tracks.pages
row 2   blue mosaic as today
row 3   "SOTTOTITOLI" cyan, right-aligned "7 tracce" ("1 traccia"; nothing while searching)
row 4   v.tracks.title, white, cut with "…" at 40 columns
rows 5-14   two spaces + row text; the selected one black on yellow; while searching row 5 is
            "Cerco i sottotitoli…" in cyan (the daemon sends no text for it: the page has the string)
row 15-17   empty (no command row)
row 18  the flash when there is one, as today; otherwise "Su/Giù = scegli" on the left and v.help on the right, green
```

`COMMAND_COLOURS.subtitles = C.white`.

- [ ] **Step 7: Update `CLAUDE.md`** (English, the file is for agents)

- "Receiver page and teletext screen": the command row is now `Riprendi/Sottotitoli/Elimina/Stop`; one paragraph on the track list state of `Screen`, the keys inside it, the `subtitles{src, url, notice}` message sent after every `load` and on every new subscription, the overlay (`#subs`, 32 columns, 2 lines of 30 characters, 50% black box, 100 ms poll) and the two notices on the video.
- "Encoding cache": `{video_id}_subs_{track}.json3` files, removed by `QueueItem.delete_files`, kept by `cleanup_temp_files`; the track list comes from `fetch_metadata` and from `backfill_subtitle_tracks` at start; the text is downloaded lazily by `PlayerCore._ensure_subtitles`.
- "Testing": add `test_subtitles.py` to the list of daemon-side test files.
- "Gotchas": one entry: machine-translated tracks are never fetched (YouTube rate-limits them); a subtitle failure never changes an item's status.
- Add the spec link beside the teletext one.

- [ ] **Step 8: Run the whole suite**

Run: `python -m pytest tests/ -v`
Expected: PASS

- [ ] **Step 9: Commit**

```bash
git add crt/player_core.py crt/receiver_page/index.html CLAUDE.md tests/test_player_core.py tests/test_receiver_page.py
git commit -m "feat: i sottotitoli si scelgono dall'elenco nella schermata di pausa"
```

---

## Check on the TV (with Giacomo, after the last stage)

Not a worker task: the page's drawing and timing can only be judged on the real TV. From the spec's "Verifica":

1. Lynch interview: pause, right, OK, OK. The video resumes, `Sottotitoli: English (automatici)` shows, then the subtitles in time with the voice.
2. -15 s and +30 s: the right cue at once.
3. Pause and resume; another row's preview and back.
4. Stop, then that video again: subtitles still on. The same after a daemon restart.
5. "Universe Is Twice as Old": a list with several tracks, pick Italian, then `Nessuno`.
6. An Italian video never touched: no subtitles.
7. `Elimina` on a video with subtitles: no `_subs_` file of it left in the cache.

## Stages

Each stage is mergeable on its own: after stages 1-3 nothing changes on the TV unless a video already has a choice stored.

| Stage | Title | Plan sections | After |
|---|---|---|---|
| 1 | Tracce e battute dei sottotitoli (modulo puro) | Task 1, Task 2 | none |
| 2 | Dati dei sottotitoli sul video: campi, file, elenco delle tracce | Task 3, Task 4 | 1 |
| 3 | La pagina disegna i sottotitoli scelti | Task 5, Task 6 | 2 |
| 4 | Scelta dei sottotitoli dalla schermata di pausa | Task 7, Task 8 | 3 |
