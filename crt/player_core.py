"""PlayerCore — transport layer for the headless sync daemon.

Manages cursor navigation (next/prev/play), playback through the receiver
page (opened on the Chromecast via DashCast, driven over ReceiverChannel),
the teletext screen, and autoplay/loop on playback completion. Does not
download or encode — it consumes items that are already in status='ready'
with a filename set.

States: idle | playing | paused | calibrating. While paused, and while idle
with the page open (the stopped screen), the TV shows the teletext screen
(Screen): next/prev move the highlighted row, seek moves the command
selection and toggle runs the selected command on that row. Idle without a
screen is the closed page: a navigation key opens the stopped screen. After
NIGHT_AFTER_S without keys the screen goes into its night phase; the first
navigation key only wakes it.
"""
from __future__ import annotations

import asyncio
import logging
import os
import socket
import time
from dataclasses import dataclass
from typing import Callable

from googleapiclient.errors import HttpError

from crt import config, subtitles
from crt.chromecast_mgr import ChromecastManager
from crt.library_store import LibraryStore, QueueItem
from crt.receiver import ReceiverChannel
from crt.screen import (
    END_OF_QUEUE_NOTICE,
    NOT_READY_NOTICE,
    REMOVED_NOTICE,
    SUBTITLES_OFF_NOTICE,
    SUBTITLES_UNAVAILABLE_NOTICE,
    Screen,
)
from crt.youtube_client import YouTubeAuthError

log = logging.getLogger(__name__)

# Seconds to wait for the page to connect after launching DashCast (in the
# background: commands answer at once with reason "launching").
RECEIVER_CONNECT_TIMEOUT_S = 20.0
# Seconds a short notice stays on the screen's bottom line.
NOTICE_S = 2.0
# Stays until a key: the page cannot play the loaded file.
MEDIA_ERROR_NOTICE = "Errore nel video"
# Calibration asked before the startup render finished, or after it failed.
CALIBRATION_NOT_READY_NOTICE = "Calibrazione non pronta"
# A subtitle text download gives up after this long in all (the socket
# timeout inside it is 10 s; one request in four timed out in the trial).
SUBTITLE_FETCH_TIMEOUT_S = 30.0
# The lookup of a video's track list (OK on Sottotitoli with none stored)
# gives up after this long.
TRACK_LOOKUP_TIMEOUT_S = 30.0
# Seconds the calibration pattern stays without a key press.
CALIBRATION_TIMEOUT_S = 60.0
# Seconds after the page's last event-stream subscriber leaves before the
# page counts as lost (a short blip reconnects within this window).
RECEIVER_LOST_GRACE_S = 10.0
# Seconds before the end where a seek stops: at exactly `duration` the
# element resumes from 0 instead of ending.
SEEK_END_MARGIN_S = 0.5
# Seconds the arrival notice (end of queue, video removed) stays on the
# stopped screen's status line.
ARRIVAL_NOTICE_S = 5.0
# Seconds without keys before the screen goes into its night phase.
NIGHT_AFTER_S = 300.0


@dataclass
class ActionResult:
    """Outcome of a transport command, so callers (api.py → bridge / TUI) can
    distinguish "action performed" from "silent no-op" (issue #6).

    reason is one of: None (action performed), "no_items", "no_playable_item",
    "cursor_unchanged", "no_chromecast_session", "already_stopped" (stop
    while already stopped: nothing to do), "woke" (performed: the key only
    woke the screen from its night phase, its own action was not run), or
    "launching" (performed; the page is opening in the background and will
    pick it up). A closed-page key (toggle on an unready cursor or an empty
    playlist, next/prev, delete) that opens the page acks "launching" even
    when its own action did nothing; with the page already open it acks its
    own outcome.
    """

    did_action: bool
    reason: str | None = None
    # The video deleted at once by /control/delete/current while playing.
    deleted_video_id: str | None = None


# Convenience singletons for the common no-op outcomes.
_NO_ITEMS = ActionResult(False, "no_items")
_NO_PLAYABLE = ActionResult(False, "no_playable_item")
_CURSOR_UNCHANGED = ActionResult(False, "cursor_unchanged")
_NO_CC_SESSION = ActionResult(False, "no_chromecast_session")
_DID_ACTION = ActionResult(True)
_LAUNCHING = ActionResult(True, "launching")
_ALREADY_STOPPED = ActionResult(False, "already_stopped")
_WOKE = ActionResult(True, "woke")


def _get_local_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    finally:
        s.close()


def _write_atomically(path: str, data: bytes) -> None:
    """Write `data` to `path` through a temporary name, so a reader never
    sees half a file."""
    tmp = f"{path}.part"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def _announcement(tracks: list[dict] | None, track_id: str) -> str:
    """The notice on the video for a confirmed track: its name, or its id
    when the list no longer has it."""
    return f"Sottotitoli: {subtitles.track_name(tracks, track_id) or track_id}"


def _unlink_quietly(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


class PlayerCore:
    # Path of the calibration clip once prepare_calibration rendered it.
    _calibration_clip: str | None = None

    def __init__(
        self,
        library: LibraryStore,
        chromecast: ChromecastManager,
        receiver: ReceiverChannel,
        youtube_client=None,
        on_cache_miss: Callable[[], None] | None = None,
        on_sync_request: Callable[[], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        fetch_subtitles: Callable[[str, str], bytes] = subtitles.fetch_raw,
        fetch_tracks: Callable[[str], list[dict]] = subtitles.fetch_tracks,
    ) -> None:
        self.library = library
        self.chromecast = chromecast
        self.receiver = receiver
        self.youtube = youtube_client
        # Wired by the daemon to sync_engine.kick (screen command "Sync").
        self.on_sync_request = on_sync_request
        # Wired by the daemon: () -> (last sync time ISO or None, sync in
        # error), shown on the screen's bottom line.
        self.sync_info: Callable[[], tuple[str | None, bool]] | None = None
        # Wired by the daemon to pipeline.cancel_prepare_for: a deleted video
        # must not keep its download/encode running (issue #17).
        self.on_delete: Callable[[str], None] | None = None
        self._clock = clock
        # The teletext screen while paused or stopped (kept, hidden, under
        # calibration). None while playing and when the page is closed.
        self.screen: Screen | None = None
        self._flash_handle: asyncio.TimerHandle | None = None
        self._arrival_handle: asyncio.TimerHandle | None = None
        # Notice clears waiting for the page to connect, by handle name
        # ("flash", "arrival"): a notice counts its seconds on the TV.
        self._pending_clears: dict[str, tuple[float, Callable[[], None]]] = {}
        self._night_handle: asyncio.TimerHandle | None = None
        self._quit_task: asyncio.Task | None = None
        # DashCast launches and quits run one at a time, in the order asked.
        # Each close (Spegni, idle close) bumps the epoch: a launch asked
        # before it gives up instead of reopening the page.
        self._app_lock = asyncio.Lock()
        self._app_epoch = 0
        self._launch_epoch = 0
        # Background part of each deletion (cache unlinks, YouTube delete),
        # kept referenced until done so it is not garbage-collected.
        self._delete_tasks: set[asyncio.Task] = set()
        # Subtitle text downloads under way, at most one per
        # (video_id, track_id); blocking (url, track_id) -> raw json3.
        self._fetch_subtitles = fetch_subtitles
        self._subtitle_tasks: dict[tuple[str, str], asyncio.Task] = {}
        # Downloads whose result announces the track on the video (a choice
        # confirmed while its text was missing).
        self._subtitle_announce: set[tuple[str, str]] = set()
        # Track list lookups under way, at most one per video_id; blocking
        # url -> tracks.
        self._fetch_tracks = fetch_tracks
        self._track_lookups: dict[str, asyncio.Task] = {}
        # Invoked when an item's encoded file is found missing on disk and the
        # item is re-queued (issue #10). Wired to pipeline.wake_prepare so the
        # prepare loop re-downloads/re-encodes it immediately.
        self._on_cache_miss = on_cache_miss
        # When the player last became idle/paused, or the last key on the
        # screen (None while playing or calibrating, and after the idle
        # close): drives watch_idle.
        self._inactive_since: float | None = clock()
        self._state: str = "idle"
        self._calibration_timer: asyncio.TimerHandle | None = None
        self._calibration_return: str = "idle"
        self._calibration_url: str | None = None
        self._lost_task: asyncio.Task | None = None
        # The video the page has loaded (None after blank or when the page is
        # gone). The cursor can move before the page changes video (sync
        # removal, a pick during a relaunch), so position and stop decisions
        # follow this, not the cursor.
        self._loaded_video_id: str | None = None
        self._launch_task: asyncio.Task | None = None
        # The page reported a media error on the loaded video: resuming it
        # reloads the file instead of sending `play` to a broken element.
        self._load_failed = False
        self._last_screen_view: dict | None = None
        receiver.set_callbacks(
            self._on_receiver_connect, self._on_receiver_disconnect,
            on_media_error=self._on_media_error,
        )

    @property
    def state(self) -> str:
        return self._state

    @state.setter
    def state(self, value: str) -> None:
        if value in ("idle", "paused"):
            if value != self._state:
                self._inactive_since = self._clock()
        else:
            self._inactive_since = None
        self._state = value

    @property
    def screen_state(self) -> str:
        """"paused" or "stopped" while the screen is on the TV, else "none"."""
        if self.screen is None:
            return "none"
        if self.state == "paused":
            return "paused"
        if self.state == "idle":
            return "stopped"
        return "none"

    @property
    def selected_video_id(self) -> str | None:
        """The video highlighted on the TV screen, None when it is not shown."""
        if self.screen_state == "none":
            return None
        return self.screen.selected_video_id

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _requeue_missing_cache(self, item: QueueItem) -> None:
        """Demote an item whose encoded file vanished from disk so the prepare
        loop re-downloads/re-encodes it, then wake the pipeline (issue #10).

        Casting a stale filename 404s and leaves the Chromecast IDLE forever;
        re-queueing is the only way out.
        """
        log.warning(
            "Cache file for %s missing on disk (status=%s) — re-queueing for encode",
            item.video_id, item.status,
        )
        item.requeue()
        if self._on_cache_miss is not None:
            self._on_cache_miss()

    def _index_of(self, video_id: str) -> int | None:
        for i, item in enumerate(self.library.items):
            if item.video_id == video_id:
                return i
        return None

    def _cursor_index(self) -> int | None:
        if self.library.cursor_video_id is None:
            return None
        return self._index_of(self.library.cursor_video_id)

    def _media_url(self, filename: str) -> str:
        return f"http://{_get_local_ip()}:{config.SERVER_PORT}/media/{filename}"

    def _snapshot_position(self, item: QueueItem) -> None:
        """Copy the page's live position onto the item (resume point). Only
        the video the page has loaded owns that position."""
        if item.video_id != self._loaded_video_id:
            return
        live = self.receiver.live_position
        item.playback_position = live or item.playback_position or 0.0

    def _loaded_item(self) -> QueueItem | None:
        if self._loaded_video_id is None:
            return None
        return next(
            (i for i in self.library.items if i.video_id == self._loaded_video_id), None,
        )

    def _preview_url(self, item: QueueItem) -> str | None:
        """URL of the item's audio-less copy, None until it exists."""
        if not item.preview_present():
            return None
        return self._media_url(item.preview_filename())

    def _screen_view(self) -> dict:
        ids = {i.video_id for i in self.library.items}
        selected = self.screen.selected_video_id
        if selected is not None and selected not in ids:
            # A library change took the highlighted row away (sync, delete):
            # the view moves the highlight and the status line says why.
            # Not a key: night, idle close and night timer are left alone.
            self._set_arrival(self.screen, REMOVED_NOTICE)
        sync_at, sync_error = self.sync_info() if self.sync_info is not None else (None, False)
        return self.screen.view(
            self.library.items,
            self.library.cursor_video_id,
            loop=self.library.loop_mode,
            sync_at=sync_at,
            sync_error=sync_error,
            preview_url=self._preview_url,
        )

    def _screen_shown(self) -> bool:
        """The screen is on the TV (not hidden under the calibration)."""
        return self.screen is not None and self.state in ("paused", "idle")

    def _send_screen(self, view: dict | None = None) -> None:
        """Send the screen's view to the page, or hide it when there is no
        screen."""
        if view is None and self.screen is not None:
            view = self._screen_view()
        self._last_screen_view = view
        self.receiver.send({"type": "screen", "view": view})

    def _hide_screen(self) -> None:
        """Take the screen off the TV (the model may stay, as under the
        calibration)."""
        self._last_screen_view = None
        self.receiver.send({"type": "screen", "view": None})

    def refresh_screen(self) -> None:
        """Redraw the screen if the library changed under it (encode
        progress, a finished download, a sync). Wired by the daemon to the
        pipeline's updates and the end of each sync; must run on the loop."""
        if not self._screen_shown():
            return
        view = self._screen_view()
        if view != self._last_screen_view:
            self._send_screen(view)

    def _show_stopped(
        self,
        *,
        highlight: str | None,
        arrival: str | None = None,
        open_page: bool = False,
        library_change: bool = False,
    ) -> None:
        """Unload the page's video and show the stopped screen on `highlight`,
        with `arrival` on its status line for ARRIVAL_NOTICE_S.

        `open_page`: a key with the page closed, launch it when it is not
        open (it gets the screen when it subscribes). Without it a page that
        is not open is never launched: another app may hold the TV; a
        reconnect within the grace shows the screen, past it _drop_page
        clears it.

        `library_change`: no key was pressed (the sync removed the video):
        a night phase carries over, the idle close and the night timer keep
        counting from the last key."""
        old = self.screen if self._screen_shown() else None
        inactive_since = self._inactive_since
        self._cancel_calibration_timer()
        self._loaded_video_id = None
        self.state = "idle"
        self.receiver.send({"type": "blank"})
        screen = Screen(highlight, None)
        self.screen = screen
        self._cancel_clear("arrival")
        if arrival is not None:
            self._set_arrival(screen, arrival)
        if library_change and old is not None:
            screen.night = old.night
            self._inactive_since = inactive_since
        else:
            self._touch()
        self._send_screen()
        if open_page and not self._page_ready():
            self._start_launch()

    def _cancel_clear(self, name: str) -> None:
        self._pending_clears.pop(name, None)
        handle = getattr(self, f"_{name}_handle")
        if handle is not None:
            handle.cancel()
            setattr(self, f"_{name}_handle", None)

    def _clear_later(self, name: str, delay: float, clear: Callable[[], None]) -> None:
        """Run `clear` `delay` seconds after the notice reaches the TV: from
        now when the page is open, else from when it connects (a launch
        takes longer than a short notice lasts)."""
        self._cancel_clear(name)

        def _run() -> None:
            setattr(self, f"_{name}_handle", None)
            clear()

        if self._page_ready():
            setattr(self, f"_{name}_handle", asyncio.get_running_loop().call_later(delay, _run))
        else:
            self._pending_clears[name] = (delay, _run)

    def _start_pending_clears(self) -> None:
        if not self._pending_clears:
            return
        loop = asyncio.get_running_loop()
        for name, (delay, run) in self._pending_clears.items():
            setattr(self, f"_{name}_handle", loop.call_later(delay, run))
        self._pending_clears.clear()

    def _set_arrival(self, screen: Screen, text: str) -> None:
        """`text` on the screen's status line for ARRIVAL_NOTICE_S."""
        screen.arrival = text

        def _clear() -> None:
            if self.screen is screen and screen.arrival == text:
                screen.arrival = None
                if self._screen_shown():
                    self._send_screen()

        self._clear_later("arrival", ARRIVAL_NOTICE_S, _clear)

    def _touch(self) -> None:
        """A key on the screen: the idle close counts from now, and the
        night phase starts NIGHT_AFTER_S from now. Library redraws never
        call this."""
        self._cancel_night_timer()
        if self.state in ("idle", "paused"):
            self._inactive_since = self._clock()
        if self._screen_shown():
            self._night_handle = asyncio.get_running_loop().call_later(
                NIGHT_AFTER_S, self._enter_night,
            )

    def _cancel_night_timer(self) -> None:
        if self._night_handle is not None:
            self._night_handle.cancel()
            self._night_handle = None

    def _enter_night(self) -> None:
        self._night_handle = None
        if not self._screen_shown() or self.screen.night:
            return
        self.screen.night = True
        self._send_screen()
        log.info("Screen asleep (night phase)")

    def _wake_if_night(self) -> bool:
        """Wake the screen from its night phase. True if it was asleep."""
        if self.screen is None or not self.screen.night:
            return False
        self.screen.night = False
        self._touch()
        if self._screen_shown():
            self._send_screen()
        return True

    def _explicit_command(self) -> None:
        """A command chosen off the TV (Flipper Commands menu, TUI): it wakes
        the screen and acts, and drops a pending delete confirmation."""
        if self.screen is None:
            return
        # The track list closes, the choice unchanged (before the wake, which
        # would draw it once more).
        self._close_tracks()
        woke = self._wake_if_night()
        if self.screen.confirm_video_id is not None:
            self._cancel_confirm()
        if not woke:
            self._touch()

    def _open_closed_page(self) -> None:
        """A navigation key while the page is closed: the stopped screen on
        the cursor, opening the page."""
        self._show_stopped(highlight=self.library.cursor_video_id, open_page=True)

    def _opened_result(self) -> ActionResult:
        return _DID_ACTION if self._page_ready() else _LAUNCHING

    def _closed_result(self, fallback: ActionResult) -> ActionResult:
        """Ack for a closed-page key whose own action did nothing: when the
        page is being opened the key still performed something (launching),
        otherwise `fallback`."""
        return fallback if self._page_ready() else _LAUNCHING

    def live_position(self) -> float:
        """Where playback is now, for /status and the periodic save."""
        if (
            self.state in ("playing", "paused")
            and self._loaded_video_id is not None
            and self._loaded_video_id == self.library.cursor_video_id
        ):
            return self.receiver.live_position or 0.0
        return 0.0

    def _page_ready(self) -> bool:
        # A page whose app is being quit is not open: the next key launches
        # again, after the quit.
        quitting = self._quit_task is not None and not self._quit_task.done()
        return not quitting and self.receiver.connected and self.chromecast.receiver_app_active

    def _start_launch(self) -> None:
        """Open our page on the Chromecast in the background, once.

        Launching DashCast restarts the app (logo on screen), so it only
        happens when the page is not connected or another app is in front.
        Commands keep changing the player's state meanwhile; the new page
        gets that state when it subscribes (_on_receiver_connect)."""
        pending = self._launch_task is not None and not self._launch_task.done()
        if pending and self._launch_epoch == self._app_epoch:
            return
        # A launch left over from before a close gives up on its own.
        self._launch_epoch = self._app_epoch
        self._launch_task = asyncio.get_running_loop().create_task(
            self._launch(self._app_epoch),
        )

    async def _launch(self, epoch: int) -> None:
        # Restored "ready" items can be played before discovery completes.
        await self.chromecast.wait_for_connection()
        url = f"http://{_get_local_ip()}:{config.SERVER_PORT}/receiver"
        async with self._app_lock:  # after a quit still running
            if self._app_epoch != epoch:
                return  # closed after this launch was asked
            seen = self.receiver.subscriptions
            try:
                await asyncio.to_thread(self.chromecast.launch_receiver, url)
            except Exception as e:
                log.error("Launching the receiver page failed: %s", e)
                self._drop_page("launch failed")
                return
        # Wait for a NEW connection: a stale subscriber left over from a page
        # that another app replaced must not count.
        connected = await self.receiver.wait_new_subscriber(seen, RECEIVER_CONNECT_TIMEOUT_S)
        if not connected and self._app_epoch == epoch:
            log.error(
                "Receiver page did not connect within %.0fs of launching %s",
                RECEIVER_CONNECT_TIMEOUT_S, url,
            )
            self._drop_page("page never connected")

    def _find_playable_index(self, *, start_idx: int, direction: int, wrap: bool) -> int | None:
        """Scan items starting at start_idx in `direction` (+1 forward, -1 backward),
        returning the index of the first item whose encoded file exists on disk.

        If `wrap` is True, continues from the opposite end after crossing the
        boundary, stopping when it would revisit start_idx. Returns None if no
        playable item exists in the scanned range.

        A stale filename (set on the item but the MP4 is gone from disk) is NOT
        a cache hit (issue #10) — such an item is demoted to queued so the
        prepare loop re-encodes it, and the scan continues past it.

        Used by next/prev/toggle/on_playback_finished to skip items that are
        still encoding or queued — the remote should land only on cast-ready items.
        """
        n = len(self.library.items)
        if n == 0 or start_idx < 0 or start_idx >= n:
            return None
        idx = start_idx
        for _ in range(n):
            item = self.library.items[idx]
            if item.cache_file_present():
                return idx
            if item.filename:
                self._requeue_missing_cache(item)
            idx += direction
            if idx < 0 or idx >= n:
                if not wrap:
                    return None
                idx %= n
        return None

    # ------------------------------------------------------------------
    # Transport commands
    # ------------------------------------------------------------------

    async def next(self) -> ActionResult:
        """Advance cursor to the next playable item (with loop wrap if enabled) then cast.

        Skips items still encoding/queued — the remote should never land on
        an item that can't be cast. Returns an ActionResult describing the
        outcome (issue #6). While the screen is shown it moves the highlighted
        row instead; with the page closed it opens the stopped screen.
        """
        if self.state == "calibrating":
            await self._end_calibration()
            return _DID_ACTION
        if self._wake_if_night():
            return _WOKE
        self._touch()
        if self._screen_shown():
            return self._move_row(+1)
        if self.state == "idle":
            self._open_closed_page()
            self._move_row(+1)
            return self._opened_result()
        if not self.library.items:
            return _NO_ITEMS
        n = len(self.library.items)
        idx = self._cursor_index()
        if idx is None:
            start = 0
        else:
            start = idx + 1
            if start >= n:
                if not self.library.loop_mode:
                    return _NO_PLAYABLE
                start = 0
        new_idx = self._find_playable_index(
            start_idx=start, direction=1, wrap=self.library.loop_mode,
        )
        if new_idx is None:
            return _NO_PLAYABLE
        return self._cast(self.library.items[new_idx])

    async def prev(self) -> ActionResult:
        """Move cursor back to the previous playable item then cast.

        Skips items still encoding/queued. No wrap. Recovers from a stale /
        phantom cursor (a video_id no longer in the library) by scanning
        backward from the last item — symmetric to next()/toggle() (issue #5).
        While the screen is shown it moves the highlighted row instead; with
        the page closed it opens the stopped screen.
        """
        if self.state == "calibrating":
            await self._end_calibration()
            return _DID_ACTION
        if self._wake_if_night():
            return _WOKE
        self._touch()
        if self._screen_shown():
            return self._move_row(-1)
        if self.state == "idle":
            self._open_closed_page()
            self._move_row(-1)
            return self._opened_result()
        if not self.library.items:
            return _NO_ITEMS
        idx = self._cursor_index()
        if idx is None:
            # Phantom cursor — jump to the last item and scan backward.
            start = len(self.library.items) - 1
        elif idx == 0:
            return _CURSOR_UNCHANGED
        else:
            start = idx - 1
        new_idx = self._find_playable_index(
            start_idx=start, direction=-1, wrap=False,
        )
        if new_idx is None:
            return _NO_PLAYABLE
        return self._cast(self.library.items[new_idx])

    async def play(self, video_id: str) -> ActionResult:
        """Jump cursor to a specific video_id and cast.

        Raises KeyError if video_id is not in the library. An unready video
        casts nothing; with the screen shown it flashes "Non ancora pronto".
        """
        idx = self._index_of(video_id)
        if idx is None:
            raise KeyError(f"video_id not in library: {video_id}")
        self._explicit_command()
        result = self._cast(self.library.items[idx])
        if not result.did_action and self._screen_shown():
            # As the screen's own Riproduci on an unready row.
            self._flash(NOT_READY_NOTICE)
        return result

    def _cancel_confirm(self) -> bool:
        """A key other than OK while a delete waits for confirmation only
        cancels it. Returns True if there was one."""
        if self.screen.confirm_video_id is None:
            return False
        self.screen.confirm_video_id = None
        self._send_screen()
        return True

    def _move_row(self, delta: int) -> ActionResult:
        if self.screen.tracks_video_id is not None:
            # Up/Down inside the track list; nothing to move while searching.
            if not self.screen.move_track(delta):
                return _NO_PLAYABLE
            self._send_screen()
            return _DID_ACTION
        if self._cancel_confirm():
            return _DID_ACTION
        self.screen.fix_selection(self.library.items, self.library.cursor_video_id)
        self.screen.move(self.library.items, delta)
        self._send_screen()
        return _DID_ACTION

    def _move_command(self, delta: int) -> ActionResult:
        if self._close_tracks():
            # Left/Right close the track list without changing the choice.
            return _DID_ACTION
        if self._cancel_confirm():
            return _DID_ACTION
        self.screen.move_command(self.library.items, delta)
        self._send_screen()
        return _DID_ACTION

    async def toggle(self) -> ActionResult:
        """playing→pause (the screen opens), screen shown→run its selected
        command, closed page→play the cursor video.

        With the page closed, a ready cursor video plays from its position;
        an unready one opens the stopped screen on it with "Non ancora
        pronto". It never skips ahead to the next ready video.
        """
        if self.state == "calibrating":
            await self._end_calibration()
            return _DID_ACTION
        if self._wake_if_night():
            return _WOKE
        self._touch()
        if self.state == "playing":
            self._pause()
            return _DID_ACTION
        if self._screen_shown():
            return await self._screen_select()
        if self.state == "paused":
            return await self._resume()
        items = self.library.items
        if not items:
            self._open_closed_page()
            return self._closed_result(_NO_ITEMS)
        # The cursor, or the first video when it is not in the playlist (the
        # row the stopped screen would highlight).
        item = self.library.cursor_item() or items[0]
        if item.cache_file_present():
            return self._cast(item)
        if item.filename:
            self._requeue_missing_cache(item)
        self._show_stopped(highlight=item.video_id, open_page=True)
        self._flash(NOT_READY_NOTICE)
        return self._closed_result(_NO_PLAYABLE)

    def _pause(self, open_menu: bool = True) -> None:
        """Pause the page, save the position on the loaded video, open the
        screen on it."""
        item = self._loaded_item()
        if item is not None:
            self._snapshot_position(item)
            item.status = "paused"
        self.receiver.send({"type": "pause"})
        self.state = "paused"
        if open_menu:
            loaded = item.video_id if item is not None else None
            self.screen = Screen(loaded or self.library.cursor_video_id, loaded)
            self._touch()
            self._send_screen()
        log.info(
            "Paused %s at %.1fs",
            item.video_id if item else None,
            item.playback_position if item else 0.0,
        )

    async def _screen_select(self) -> ActionResult:
        """OK while the screen is shown: run the selected command on the
        highlighted row, or confirm a pending delete."""
        screen = self.screen
        if screen.tracks_video_id is not None:
            return await self._confirm_track()
        items = self.library.items
        pending = screen.confirm_video_id
        # Drops the confirmation if the sync removed that video meanwhile.
        screen.fix_selection(items, self.library.cursor_video_id)
        if pending is not None:
            confirmed = screen.confirm_video_id
            screen.confirm_video_id = None
            if confirmed is None:
                log.warning("Delete of %s dropped: it left the playlist", pending)
                self._send_screen()
                return _NO_PLAYABLE
            await self._delete_video(confirmed)
            return _DID_ACTION
        # Any key clears a notice that waits for one (media error).
        if screen.flash_kind == "error":
            screen.flash = None
            screen.flash_kind = "info"

        command = screen.selected_command(items)
        if command == "resume":
            item = next((i for i in items if i.video_id == screen.selected_video_id), None)
            if item is None:
                return _NO_ITEMS
            if item.video_id == screen.loaded_video_id:
                return await self._resume()
            if not item.cache_file_present():
                if item.filename:
                    self._requeue_missing_cache(item)
                self._flash(NOT_READY_NOTICE)
                return _NO_PLAYABLE
            return self._cast(item)
        if command == "subtitles":
            return self._open_tracks()
        if command == "delete":
            screen.confirm_video_id = screen.selected_video_id
            self._send_screen()
            return _DID_ACTION
        if command == "stop":
            return await self.stop()
        if command == "calibrate":
            await self.calibrate()
            return _DID_ACTION
        if command == "loop":
            return self.toggle_loop()
        if command == "sync":
            return self.request_sync()
        if command == "power":
            return self.power_off()
        log.warning("Unknown screen command %s", command)
        return _NO_PLAYABLE

    # Subtitle track list ------------------------------------------------

    def _close_tracks(self) -> bool:
        """Close the track list, if open, and redraw the screen at once: the
        TV must never keep a list the model has closed. True if it was open."""
        if self.screen is None or self.screen.tracks_video_id is None:
            return False
        self.screen.close_tracks()
        if self._screen_shown():
            self._send_screen()
        return True

    def _open_tracks(self) -> ActionResult:
        """OK on Sottotitoli: open the track list of the highlighted video,
        empty and searching when its tracks are not known yet (or none were
        found when it was prepared: a video gets automatic captions later)."""
        screen = self.screen
        item = next(
            (i for i in self.library.items if i.video_id == screen.selected_video_id), None,
        )
        if item is None:
            return _NO_ITEMS
        if not item.cache_file_present():
            if item.filename:
                self._requeue_missing_cache(item)
            self._flash(NOT_READY_NOTICE)
            return _NO_PLAYABLE
        if item.subtitle_tracks:
            screen.open_tracks(item.video_id, item.subtitle_tracks, item.subtitle_track)
            self._send_screen()
            return _DID_ACTION
        screen.open_tracks(item.video_id, None, None)
        self._send_screen()
        self._start_track_lookup(item)
        return _DID_ACTION

    async def _confirm_track(self) -> ActionResult:
        """OK inside the track list: store the highlighted choice on the
        list's video and play it as Riprendi/Riproduci would. Nothing while
        searching: an OK never picks a track not seen yet."""
        screen = self.screen
        if screen.tracks_searching:
            return _NO_PLAYABLE
        item = next(
            (i for i in self.library.items if i.video_id == screen.tracks_video_id), None,
        )
        if item is None:
            screen.close_tracks()
            self._send_screen()
            return _NO_ITEMS
        choice = screen.selected_track()
        tracks = screen.tracks
        previous = item.subtitle_track
        item.subtitle_track = choice
        screen.close_tracks()  # every path below redraws or hides the screen
        if choice is not None:
            notice = _announcement(tracks, choice)
        elif previous is not None:
            notice = SUBTITLES_OFF_NOTICE
        else:
            notice = None
        log.info("Subtitles of %s: %s (was %s)", item.video_id, choice, previous)
        if item.video_id == screen.loaded_video_id:
            return await self._resume(announce=True, notice=notice)
        if not item.cache_file_present():
            if item.filename:
                self._requeue_missing_cache(item)
            self._flash(NOT_READY_NOTICE)
            return _NO_PLAYABLE
        return self._cast(item, announce=True, notice=notice)

    def _start_track_lookup(self, item: QueueItem) -> None:
        """Ask YouTube for the item's track list in the background, unless a
        lookup for that video is under way. Never awaits."""
        video_id = item.video_id
        if video_id in self._track_lookups:
            return
        task = asyncio.get_running_loop().create_task(
            self._lookup_tracks(item), name=f"tracks_{video_id}",
        )
        self._track_lookups[video_id] = task
        task.add_done_callback(lambda _t, v=video_id: self._track_lookups.pop(v, None))

    async def _lookup_tracks(self, item: QueueItem) -> None:
        """Store the looked-up tracks on the item (a failure keeps what it
        had), then fill the list if it is still open on that video and
        searching; with no tracks, close it with a notice."""
        video_id = item.video_id
        try:
            tracks = await asyncio.wait_for(
                asyncio.to_thread(self._fetch_tracks, item.url), TRACK_LOOKUP_TIMEOUT_S,
            )
        except Exception as e:
            log.warning("Subtitle tracks of %s not available: %r", video_id, e)
            tracks = None
        else:
            item.subtitle_tracks = tracks
            log.info("Subtitle tracks of %s: %d", video_id, len(tracks))
        screen = self.screen
        if screen is None or screen.tracks_video_id != video_id or not screen.tracks_searching:
            return
        if tracks:
            screen.set_tracks(tracks, item.subtitle_track)
            if self._screen_shown():
                self._send_screen()
        else:
            screen.close_tracks()
            self._flash(SUBTITLES_UNAVAILABLE_NOTICE)

    def toggle_loop(self) -> ActionResult:
        self._explicit_command()
        self.library.loop_mode = not self.library.loop_mode
        self._flash("Loop attivo" if self.library.loop_mode else "Loop disattivato")
        return _DID_ACTION

    def request_sync(self) -> ActionResult:
        self._explicit_command()
        if self.on_sync_request is None:
            self._flash("Sync non disponibile")
            return _DID_ACTION
        self.on_sync_request()
        self._flash("Sync avviato")
        return _DID_ACTION

    def power_off(self) -> ActionResult:
        """Save the position and close DashCast now, as the idle close does
        after CRT_RECEIVER_IDLE_CLOSE_S: the TV goes back to the Chromecast's
        backdrop. The app quits in a thread; this never waits for it."""
        item = self._loaded_item()
        if item is not None and item.status in ("playing", "paused"):
            self._snapshot_position(item)
            item.status = "ready"
        log.info("Power off: closing the receiver app")
        self._close_app()
        return _DID_ACTION

    def _close_app(self) -> None:
        """Empty the page and quit DashCast in the background (Spegni, idle
        close). A launch asked before this gives up; one asked after waits
        for the quit (_app_lock)."""
        self._cancel_night_timer()
        self._blank_page()
        self.screen = None
        self._loaded_video_id = None
        self.state = "idle"
        self._inactive_since = None
        self._app_epoch += 1
        self._quit_task = asyncio.get_running_loop().create_task(self._quit_app())

    async def _quit_app(self) -> None:
        async with self._app_lock:
            await asyncio.to_thread(self.chromecast.quit_app)

    def _blank_page(self) -> None:
        """Empty the page before quitting DashCast: quit_app swallows its
        timeouts, and a page left open must not keep an awake screen (no
        night, no idle close) that the daemon no longer tracks."""
        self.receiver.send({"type": "blank"})
        self._hide_screen()

    def _flash(self, text: str, kind: str = "info") -> None:
        """Show `text` on the screen's bottom line: NOTICE_S seconds for an
        "info" notice, until a key for an "error" one. A newer notice cancels
        the pending clear of the older one. The model keeps it even when the
        screen is hidden (calibration) and sends it only when shown."""
        if self.screen is None:
            return
        self._cancel_clear("flash")
        screen = self.screen
        screen.flash = text
        screen.flash_kind = kind
        if self._screen_shown():
            self._send_screen()
        if kind == "error":
            return

        def _clear() -> None:
            # The screen may have closed or been replaced in the meantime.
            if self.screen is screen and screen.flash == text:
                screen.flash = None
                if self._screen_shown():
                    self._send_screen()

        self._clear_later("flash", NOTICE_S, _clear)

    async def _resume(self, *, announce: bool = False, notice: str | None = None) -> ActionResult:
        """Resume the paused video. If the page is gone (another app took the
        Chromecast, or it is reconnecting), or it could not play the file,
        load the video again at the saved position instead of sending `play`
        to nobody or to a broken element.

        `announce`: a subtitle choice was just confirmed; its subtitles
        message follows, carrying `notice` (see _send_subtitles)."""
        item = self._loaded_item() or self.library.cursor_item()
        if not self._page_ready() or self._load_failed:
            if item is None:
                return _NO_PLAYABLE
            log.info("Resume by reloading %s", item.video_id)
            return self._cast(item, announce=announce, notice=notice)
        self.receiver.send({"type": "screen", "view": None})
        self.receiver.send({"type": "play"})
        if item is not None:
            item.status = "playing"
            if announce and item.filename:
                self._send_subtitles(item, notice, announce=True)
        self._cancel_night_timer()
        self.screen = None
        self.state = "playing"
        return _DID_ACTION

    async def stop(self) -> ActionResult:
        """Stop playback and show the stopped screen on the video just
        stopped. Cursor stays on the current item; its status reverts to
        'ready' so a subsequent toggle/play re-casts it from where it left
        off. Already stopped (or the page closed): nothing to do.

        The live position is snapshotted onto the item first (issue #13):
        without it, resume relied solely on the 30s periodic save, which can be
        stale by up to a full interval. The page stays open so the next play
        starts without the DashCast logo.
        """
        self._explicit_command()
        if self.state == "idle":
            return _ALREADY_STOPPED
        item = self._loaded_item() or self.library.cursor_item()
        if item is not None and item.status in ("playing", "paused"):
            self._snapshot_position(item)
            item.status = "ready"
        self._show_stopped(highlight=self._loaded_video_id or self.library.cursor_video_id)
        return _DID_ACTION

    async def stop_and_remove(self, video_id: str) -> None:
        """If video_id is the currently playing/paused item, stop it.

        The caller is responsible for actually removing the item from the
        library after this returns.
        """
        # The sync thread may already have moved the cursor off the removed
        # video (this runs later, on the loop): the page still shows it.
        on_screen = video_id in (self._loaded_video_id, self.library.cursor_video_id)
        if on_screen and self.state in ("playing", "paused", "calibrating"):
            self._show_stopped(
                highlight=self.library.cursor_video_id,
                arrival=REMOVED_NOTICE,
                library_change=True,
            )

    async def seek_relative(self, seconds: int) -> ActionResult:
        """Seek the page by `seconds` from the live position, clamped to
        [0, duration] (no upper clamp while the duration is unknown). While
        the screen is shown it moves the command selection instead (back =
        left, forward = right): there is no seek in pause. With the page
        closed it opens the stopped screen with the selection moved."""
        if self.state == "calibrating":
            await self._end_calibration()
            return _DID_ACTION
        if self._wake_if_night():
            return _WOKE
        self._touch()
        if self._screen_shown():
            return self._move_command(-1 if seconds < 0 else +1)
        if self.state == "idle":
            self._open_closed_page()
            self._move_command(-1 if seconds < 0 else +1)
            return self._opened_result()
        if self.state not in ("playing", "paused"):
            return _NO_CC_SESSION
        item = self._loaded_item()
        current = self.receiver.live_position
        if current is None:
            current = item.playback_position if item is not None else 0.0
        new = max(0.0, current + seconds)
        if self.receiver.duration > 0:
            new = min(new, max(self.receiver.duration - SEEK_END_MARGIN_S, 0.0))
        self.receiver.send({"type": "seek", "position": new})
        if self.state == "paused" and item is not None:
            # Paused without the screen (never in practice): the new position
            # is the resume point.
            item.playback_position = new
        return _DID_ACTION

    async def delete_request(self) -> ActionResult:
        """/control/delete/current. Playing: delete the video on air at once.
        Screen shown: ask confirmation on the highlighted row, or cancel the
        pending one (a second press or a bridge retry never confirms). Closed
        page: open the stopped screen on the cursor already asking. An
        explicit command: it wakes the night phase and acts."""
        if self.state == "calibrating":
            await self._end_calibration()
        if self.state == "playing":
            return ActionResult(True, deleted_video_id=await self.delete_current())
        items = self.library.items
        if self._screen_shown():
            self._close_tracks()
            woke = self._wake_if_night()
            if self._cancel_confirm():
                return _DID_ACTION
            if not woke:
                self._touch()
            self.screen.fix_selection(items, self.library.cursor_video_id)
            video_id = self.screen.selected_video_id
            if video_id is None:
                return _NO_ITEMS
            self.screen.confirm_video_id = video_id
            self._send_screen()
            return _DID_ACTION
        if not items:
            return _NO_ITEMS
        item = self.library.cursor_item() or items[0]
        self._show_stopped(highlight=item.video_id, open_page=True)
        self.screen.confirm_video_id = item.video_id
        self._send_screen()
        return self._opened_result()

    async def delete_current(self) -> str | None:
        """Delete the video on the page at once (/control/delete/current while
        playing), stopping it first; with nothing loaded, the cursor video.
        Returns the deleted video_id (None if there was none). Never suspends:
        the cache unlinks and the YouTube delete finish in the background."""
        if self.state in ("playing", "paused", "calibrating"):
            # Not the cursor: the sync can have removed the video on air and
            # moved the cursor before its stop_and_remove runs.
            item = self._loaded_item()
            if item is None:
                log.info("delete_current: the video on air already left the library, skipping")
                return None
            await self.stop()
        else:
            item = self.library.cursor_item()
            if item is None:
                log.info("delete_current: no cursor item, skipping")
                return None
        self._remove(item)
        return item.video_id

    async def _delete_video(self, video_id: str) -> None:
        """Delete `video_id` after the screen's confirmation. The loaded video
        is stopped first; any other video leaves the pause alone. Never
        suspends: a bridge retry of a slow OK would run on the new screen."""
        item = next((i for i in self.library.items if i.video_id == video_id), None)
        if item is None:
            return
        if video_id == self._loaded_video_id and self.state in ("playing", "paused", "calibrating"):
            await self.stop()
        self._remove(item)

    def _remove(self, item: QueueItem) -> None:
        """Remove `item` from the library now and redraw the screen; its cache
        files and its YouTube playlist entry go in a background task. The
        cursor moves to its successor, as when the sync removes it
        (SyncEngine._remove_item)."""
        idx = self._index_of(item.video_id)
        cursor_was_here = self.library.cursor_video_id == item.video_id
        if self.on_delete is not None:
            try:
                self.on_delete(item.video_id)
            except Exception:
                log.exception("on_delete callback failed for %s", item.video_id)
        self.library.remove(item.id)
        if cursor_was_here and idx is not None:
            if not self.library.items:
                self.library.cursor_video_id = None
            else:
                new_idx = min(idx, len(self.library.items) - 1)
                self.library.cursor_video_id = self.library.items[new_idx].video_id
        if self._screen_shown():
            self._send_screen()
        task = asyncio.get_running_loop().create_task(self._finish_delete(item))
        self._delete_tasks.add(task)
        task.add_done_callback(self._delete_tasks.discard)

    async def finish_deletes(self, timeout_s: float) -> None:
        """Wait, up to `timeout_s`, for the deletions still in the background
        (daemon shutdown): an Elimina already acknowledged must reach YouTube,
        or the next sync brings the video back."""
        if not self._delete_tasks:
            return
        log.info("Waiting for %d deletion(s) before shutdown", len(self._delete_tasks))
        _, pending = await asyncio.wait(set(self._delete_tasks), timeout=timeout_s)
        if pending:
            log.warning("%d deletion(s) not finished at shutdown", len(pending))

    async def _finish_delete(self, item: QueueItem) -> None:
        """Background part of a deletion: cache files, then the YouTube
        playlist entry. Failures are only logged."""
        try:
            await asyncio.to_thread(item.delete_files)
        except Exception:
            log.exception("Removing the cache files of %s failed", item.video_id)
        try:
            await self._remove_remote(item)
        except Exception:
            log.exception("YouTube remote delete failed for %s", item.video_id)

    async def _remove_remote(self, item: QueueItem) -> None:
        """Remove `item` from the YouTube playlist (failures only logged)."""
        if item.playlist_item_id and self.youtube is not None:
            try:
                await asyncio.to_thread(self.youtube.delete_playlist_item, item.playlist_item_id)
            except (YouTubeAuthError, HttpError, OSError) as e:
                log.error("YouTube remote delete failed for %s: %s", item.video_id, e)
        elif self.youtube is None:
            log.warning("delete: no youtube_client, remote delete skipped")
        else:
            log.warning(
                "delete: playlist_item_id missing for %s; remote delete skipped",
                item.video_id,
            )

    async def on_playback_finished(self) -> None:
        """Called when the Chromecast reports natural end of the current item.

        Marks the current item as done, advances the cursor to the next
        playable item (skipping encoding/queued items), and casts it.
        Transitions to idle if no playable item is reachable.
        """
        if self._loaded_video_id is not None:
            idx = self._index_of(self._loaded_video_id)
        else:
            idx = self._cursor_index()
        if idx is None:
            return
        self.library.items[idx].status = "done"
        self.library.items[idx].playback_position = 0.0

        n = len(self.library.items)
        start = idx + 1
        if start >= n:
            if not self.library.loop_mode:
                self._end_of_playlist()
                return
            start = 0
        new_idx = self._find_playable_index(
            start_idx=start, direction=1, wrap=self.library.loop_mode,
        )
        if new_idx is None:
            self._end_of_playlist()
            return
        # The found item validated as cache-present, but if its file vanished in
        # the find→cast window (TOCTOU) _cast re-queues and casts nothing
        # — go idle rather than leave a phantom "playing" state.
        if not self._cast(self.library.items[new_idx]).did_action:
            self._end_of_playlist()

    def _end_of_playlist(self) -> None:
        """Nothing left to play: the stopped screen on the first video not
        yet watched (the last one if all are), with "Fine della coda"."""
        items = self.library.items
        first = next((i for i in items if i.status != "done"), None)
        if first is None and items:
            first = items[-1]
        self._show_stopped(
            highlight=first.video_id if first is not None else None,
            arrival=END_OF_QUEUE_NOTICE,
        )

    # ------------------------------------------------------------------
    # Cast helpers
    # ------------------------------------------------------------------

    def _cast(
        self, item: QueueItem, *, announce: bool = False, notice: str | None = None,
    ) -> ActionResult:
        """Load `item` on the page and make it the cursor.

        Never waits: if the page is not open, the state is set anyway and the
        page is launched in the background (reason "launching"); it loads the
        video when it connects. The cursor moves only when a video is loaded,
        so a failed pick leaves the screen and the pause on the video on screen.
        Returns _NO_PLAYABLE when the encoded file is missing (issue #6).
        `announce` and `notice` go to the load's subtitles message.
        """
        if not item.cache_file_present():
            if item.filename:
                # Stale filename — encoded file gone from disk (issue #10).
                # Re-queue so the pipeline rebuilds it instead of casting a
                # dead URL that 404s.
                self._requeue_missing_cache(item)
            else:
                log.info(
                    "Item %s has no cache file (status=%s); waiting",
                    item.video_id,
                    item.status,
                )
            return _NO_PLAYABLE

        # Save where the outgoing video is (next/prev while playing, a pick
        # from the screen).
        outgoing = self._loaded_item()
        if outgoing is not None and outgoing.status in ("playing", "paused"):
            self._snapshot_position(outgoing)

        if self.state == "calibrating":
            self._cancel_calibration_timer()
            self.receiver.send({"type": "calibration", "url": None})

        # Any item currently labelled playing/casting/paused but that's no longer
        # the cursor is stale — revert to "ready" so a future cursor move back
        # doesn't trip the "already playing" guard.
        for other in self.library.items:
            if other is not item and other.status in ("playing", "casting", "paused"):
                other.status = "ready"

        # Clear a stale "ended" from the previous item so the natural-end
        # watcher doesn't fire immediately for the new one.
        self.receiver.reset_ended()
        self.receiver.send({"type": "screen", "view": None})
        self._loaded_video_id = item.video_id
        self._send_load(item, autoplay=True, announce=announce, notice=notice)
        self.library.cursor_video_id = item.video_id
        self._load_failed = False
        self._cancel_night_timer()
        self.screen = None
        item.status = "playing"
        self.state = "playing"
        if not self._page_ready():
            # Nobody plays this load until the new page connects.
            self.receiver.freeze()
            self._start_launch()
            log.info("Playing %s once the page opens (from %.1fs)", item.video_id, item.playback_position)
            return _LAUNCHING
        log.info("Playing %s (resume from %.1fs)", item.video_id, item.playback_position)
        return _DID_ACTION

    def _send_load(
        self, item: QueueItem, *, autoplay: bool, announce: bool = False, notice: str | None = None,
    ) -> None:
        """Load `item` on the page from its saved position, then tell the page
        its subtitles: every load is followed by its subtitles message."""
        self.receiver.send({
            "type": "load",
            "url": self._media_url(item.filename),
            "position": item.playback_position,
            "autoplay": autoplay,
        })
        self._send_subtitles(item, notice, announce=announce)

    def _send_subtitles(
        self, item: QueueItem, notice: str | None = None, *, announce: bool = False,
    ) -> None:
        """Tell the page where the cues of `item`'s chosen track are, or that
        it has none (off, or the text not downloaded yet: then the download
        starts in the background and a later message brings the URL).

        `notice` is shown on the video. While the text is missing it is
        dropped: with `announce` the download's result carries the
        announcement instead (or "Sottotitoli non disponibili")."""
        url = None
        path = item.subtitle_path()
        if path is not None:
            if os.path.isfile(path):
                url = f"/receiver/cues/{item.video_id}?t={item.subtitle_track}"
            else:
                notice = None
                self._ensure_subtitles(item, announce=announce)
        self.receiver.send({
            "type": "subtitles",
            "src": self._media_url(item.filename),
            "url": url,
            "notice": notice,
        })

    def _ensure_subtitles(self, item: QueueItem, *, announce: bool = False) -> None:
        """Start the download of the chosen track's text in the background,
        unless one for the same video and track is under way. Never awaits."""
        track_id = item.subtitle_track
        if not track_id or not item.video_id:
            return
        key = (item.video_id, track_id)
        if announce:
            # Also when a download is already under way: its result announces.
            self._subtitle_announce.add(key)
        if key in self._subtitle_tasks:
            return
        task = asyncio.get_running_loop().create_task(
            self._download_subtitles(item, track_id),
            name=f"subtitles_{item.video_id}",
        )
        self._subtitle_tasks[key] = task
        task.add_done_callback(lambda _t, key=key: self._download_done(key))

    def _download_done(self, key: tuple[str, str]) -> None:
        self._subtitle_tasks.pop(key, None)
        self._subtitle_announce.discard(key)

    def _subtitles_still_wanted(self, item: QueueItem, track_id: str) -> bool:
        """The download's result is for what the page shows now: the item is
        in the library, still on that track, loaded and playing or paused."""
        return (
            any(i is item for i in self.library.items)
            and item.subtitle_track == track_id
            and item.video_id == self._loaded_video_id
            and self.state in ("playing", "paused")
            and bool(item.filename)
        )

    async def _download_subtitles(self, item: QueueItem, track_id: str) -> None:
        """Background download of one track's raw text into the cache. A
        failure is only a notice on the video: the choice and the item's
        status stay as they are, and the next load of the video retries."""
        video_id = item.video_id
        path = os.path.join(config.TEMP_DIR, config.subtitle_filename(video_id, track_id))
        try:
            raw = await asyncio.wait_for(
                asyncio.to_thread(self._fetch_subtitles, item.url, track_id),
                SUBTITLE_FETCH_TIMEOUT_S,
            )
            await asyncio.to_thread(_write_atomically, path, raw)
        except Exception as e:
            log.warning("Subtitles %s of %s not available: %r", track_id, video_id, e)
            if self._subtitles_still_wanted(item, track_id):
                self.receiver.send({
                    "type": "subtitles",
                    "src": self._media_url(item.filename),
                    "url": None,
                    "notice": SUBTITLES_UNAVAILABLE_NOTICE,
                })
            return
        if not any(i is item for i in self.library.items):
            # Deleted (or removed by the sync) while downloading: its files
            # are already gone, so is this one.
            log.info("Subtitles of %s arrived after it left the library: dropped", video_id)
            try:
                await asyncio.to_thread(_unlink_quietly, path)
            except Exception:
                log.exception("Removing %s failed", path)
            return
        log.info("Subtitles %s of %s downloaded", track_id, video_id)
        if self._subtitles_still_wanted(item, track_id):
            notice = None
            if (video_id, track_id) in self._subtitle_announce:
                notice = _announcement(item.subtitle_tracks, track_id)
            self._send_subtitles(item, notice=notice)

    async def watch_natural_end(self) -> None:
        """Background loop: when the page reports the natural end of the
        loaded video, advance the cursor and autoplay. Only acts while
        playing (a late `ended` during pause or calibration is ignored; one
        for a previous video is already filtered by ReceiverChannel).

        Daemon spawns this as a long-running task. Does not return until
        cancelled via task.cancel()."""
        while True:
            src = await self.receiver.wait_ended()
            self.receiver.reset_ended()
            if src != self.receiver.expected_src:
                # A newer load came in between the report and this wake-up.
                log.info("Ignoring natural end of %s: %s loaded since", src, self.receiver.expected_src)
                continue
            if self.state != "playing":
                log.info("Ignoring natural end while %s", self.state)
                continue
            try:
                await self.on_playback_finished()
            except Exception:
                log.exception("on_playback_finished failed")

    # ------------------------------------------------------------------
    # Calibration (a page state, not a playlist item)
    # ------------------------------------------------------------------

    async def prepare_calibration(self) -> None:
        """Render the calibration clip once; the daemon runs this in the
        background at startup (the margins it draws do not change while the
        daemon runs). Until it is done, or if ffmpeg fails, calibrate() only
        says the pattern is not ready."""
        from crt import calibration

        out_path = os.path.join(config.TEMP_DIR, "calibration_pattern.mp4")
        try:
            await calibration.generate_calibration_clip(out_path)
        except Exception:
            log.exception("Rendering the calibration pattern failed")
            return
        self._calibration_clip = out_path
        log.info("Calibration pattern ready: %s", out_path)

    async def calibrate(self) -> None:
        """Show the calibration pattern inside the page.

        Never waits: the clip is rendered at startup (prepare_calibration).
        A video that is playing is paused first with its position saved. The
        pattern stays until any key (toggle/next/prev/seek) or for
        CALIBRATION_TIMEOUT_S, then the player goes back to the screen exactly
        as it was, paused or stopped (the stopped screen on the cursor when
        the page was closed). The screen model is kept, hidden, under the
        pattern. Its end never marks a video done and its time never touches
        a resume position.
        """
        if self.state == "calibrating":
            return
        self._explicit_command()
        if self._calibration_clip is None:
            log.warning("Calibration requested but the pattern is not ready")
            self._flash(CALIBRATION_NOT_READY_NOTICE)
            return
        if self.state == "playing":
            self._pause(open_menu=False)
        self._calibration_return = "paused" if self.state == "paused" else "idle"
        self._calibration_url = self._media_url(os.path.basename(self._calibration_clip))
        self._cancel_night_timer()
        self._hide_screen()
        self.receiver.send({"type": "calibration", "url": self._calibration_url})
        self.state = "calibrating"
        self._cancel_calibration_timer()
        self._calibration_timer = asyncio.get_running_loop().call_later(
            CALIBRATION_TIMEOUT_S,
            lambda: asyncio.ensure_future(self._end_calibration()),
        )
        if not self._page_ready():
            self._start_launch()
        log.info("Calibration pattern shown (returns to %s)", self._calibration_return)

    def _cancel_calibration_timer(self) -> None:
        if self._calibration_timer is not None:
            self._calibration_timer.cancel()
            self._calibration_timer = None

    async def _end_calibration(self) -> None:
        self._cancel_calibration_timer()
        if self.state != "calibrating":
            return
        self.receiver.send({"type": "calibration", "url": None})
        item = self._loaded_item()
        if self._calibration_return == "paused" and item is not None:
            self.state = "paused"
            if self.screen is None:
                self.screen = Screen(item.video_id, item.video_id)
            self._touch()
            if self._load_failed:
                self._flash(MEDIA_ERROR_NOTICE, "error")
            else:
                self._send_screen()
        elif self._calibration_return == "idle" and self.screen is not None:
            self.state = "idle"
            self._touch()
            self._send_screen()
        else:
            self._show_stopped(highlight=self.library.cursor_video_id)
        log.info("Calibration ended (now %s)", self.state)

    # ------------------------------------------------------------------
    # Page connection: blips, loss, idle close
    # ------------------------------------------------------------------

    def _on_receiver_connect(self) -> None:
        """A page subscribed (first connection, a reconnect after a blip, a
        page just launched, or a replacement while the old connection is
        still listed). Every new page starts empty, so it gets the player's
        whole state: the loaded video at its position, paused with the screen
        or playing, the calibration pattern, or the stopped screen (with its
        night phase and pending confirmation, as they are)."""
        if self._lost_task is not None:
            self._lost_task.cancel()
            self._lost_task = None
        # Short notices shown before the page was up start counting now.
        self._start_pending_clears()
        item = self._loaded_item()
        if self.state == "calibrating":
            if self._calibration_return == "paused" and item is not None and item.filename:
                # The video under the pattern, so ending calibration lands
                # on a paused frame that OK can resume.
                self._send_load(item, autoplay=False)
            self.receiver.send({"type": "calibration", "url": self._calibration_url})
            return
        if self.state in ("playing", "paused") and item is not None and item.filename:
            self._snapshot_position(item)
            self._send_load(item, autoplay=self.state == "playing")
            if self.state == "paused" and self.screen is not None:
                self._send_screen()
            else:
                self._hide_screen()
            log.info("Receiver page connected: restored %s while %s", item.video_id, self.state)
            return
        # Idle: the stopped screen (kept from before, or on the cursor when
        # the page opens on its own, e.g. a page left open by a restart).
        self.receiver.send({"type": "blank"})
        if self.screen is None:
            self.screen = Screen(self.library.cursor_video_id, None)
            self._touch()
        self._send_screen()

    def _on_receiver_disconnect(self) -> None:
        if self._lost_task is not None:
            self._lost_task.cancel()
        self._lost_task = asyncio.get_running_loop().create_task(self._lost_after_grace())

    async def _lost_after_grace(self) -> None:
        await asyncio.sleep(RECEIVER_LOST_GRACE_S)
        if self._launch_task is not None and not self._launch_task.done():
            # A launch is under way: judge the page once it is over. A page
            # that connects meanwhile cancels this task.
            await asyncio.wait({self._launch_task})
        self._lost_task = None
        if self.receiver.connected:
            return
        self._drop_page(f"page lost for {RECEIVER_LOST_GRACE_S:.0f}s")

    def _drop_page(self, why: str) -> None:
        """No page to play on (lost past the grace, or a launch that failed):
        go idle with the position saved, so the next play resumes there.
        The screen goes with the page: the next key finds the page closed."""
        self._cancel_night_timer()
        if self.state not in ("playing", "paused", "calibrating"):
            self.screen = None
            return
        item = self._loaded_item()
        if item is not None and item.status in ("playing", "paused"):
            self._snapshot_position(item)
            item.status = "ready"
        self._cancel_calibration_timer()
        self.screen = None
        self._loaded_video_id = None
        self.state = "idle"
        log.warning(
            "Receiver page unavailable (%s): player idle (%s saved at %.1fs)",
            why,
            item.video_id if item else None,
            item.playback_position if item else 0.0,
        )

    def _on_media_error(self) -> None:
        """The page cannot play the loaded file (corrupt, or gone): pause on
        it with the screen and a notice that stays until a key, so the user
        can pick another video, stop, or retry with OK (which reloads it).
        Under the calibration pattern the failure is only recorded; the
        screen shows it on return."""
        self._load_failed = True
        if self.state == "playing":
            self._pause()
        if self.state == "paused" and self.screen is not None:
            self._flash(MEDIA_ERROR_NOTICE, "error")

    async def watch_idle(self, close_after_s: float, poll_s: float = 30.0) -> None:
        """Background loop: after `close_after_s` without playback (idle or
        paused) and without keys on the screen, save the position and close
        the DashCast app. The next play reopens it (logo) and resumes from
        the saved position."""
        while True:
            await asyncio.sleep(poll_s)
            try:
                await self._close_if_idle(close_after_s)
            except Exception:
                log.exception("idle close check failed")

    async def _close_if_idle(self, close_after_s: float) -> None:
        if self.state not in ("idle", "paused") or self._inactive_since is None:
            return
        if self._clock() - self._inactive_since < close_after_s:
            return
        if not (self.receiver.connected or self.chromecast.receiver_app_active):
            return
        if self.state == "paused":
            item = self._loaded_item()
            if item is not None:
                self._snapshot_position(item)
                item.status = "ready"
        log.info("No playback for %.0fs: closing the receiver app", close_after_s)
        self._close_app()
        await self._quit_task
