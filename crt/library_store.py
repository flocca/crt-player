from __future__ import annotations

import json
import logging
import os
import tempfile
import uuid
from dataclasses import dataclass, field

from crt import config

log = logging.getLogger(__name__)

ACTIVE_STATUSES = {"downloading", "encoding", "casting", "playing", "ready"}


@dataclass
class QueueItem:
    url: str
    video_id: str = ""
    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    title: str = ""
    status: str = "queued"
    progress: float = 0.0
    error: str | None = None
    filename: str | None = None
    playback_position: float = 0.0
    downloaded_path: str | None = None
    playlist_item_id: str | None = None
    duration: float = 0.0  # seconds, 0 while unknown
    subtitle_tracks: list[dict] | None = None  # None unknown, [] none found
    subtitle_track: str | None = None  # chosen track id, None = subtitles off

    def to_dict(self) -> dict:
        return {
            "url": self.url,
            "video_id": self.video_id,
            "id": self.id,
            "title": self.title,
            "status": self.status,
            "progress": self.progress,
            "error": self.error,
            "filename": self.filename,
            "playback_position": self.playback_position,
            "downloaded_path": self.downloaded_path,
            "playlist_item_id": self.playlist_item_id,
            "duration": self.duration,
            "subtitle_tracks": self.subtitle_tracks,
            "subtitle_track": self.subtitle_track,
        }

    def cache_file_present(self) -> bool:
        """True if this item has an encoded filename that still exists on disk.

        The single source of truth for "is this item actually castable" — a
        filename set on the item is NOT enough, the backing MP4 in TEMP_DIR can
        be deleted out from under us (TTL cleanup, neighbor delete, crash). See
        issue #10: casting a stale filename 404s and the Chromecast stays IDLE.
        """
        return bool(self.filename) and os.path.isfile(
            os.path.join(config.TEMP_DIR, self.filename)
        )

    def preview_filename(self) -> str | None:
        """Name of the audio-less preview copy, None without an encoded file."""
        return config.preview_filename(self.filename) if self.filename else None

    def preview_present(self) -> bool:
        """True if the audio-less preview copy exists on disk."""
        name = self.preview_filename()
        return bool(name) and os.path.isfile(os.path.join(config.TEMP_DIR, name))

    def subtitle_path(self) -> str | None:
        """Path of the chosen track's raw text, None when off or without video_id."""
        if not self.subtitle_track or not self.video_id:
            return None
        return os.path.join(
            config.TEMP_DIR, config.subtitle_filename(self.video_id, self.subtitle_track)
        )

    def delete_files(self) -> None:
        """Delete this item's files: the encoded MP4, its preview copy, the
        original download and every subtitle text of the video. Used by the
        sync removal and by Elimina. Blocking: call it via asyncio.to_thread
        from async code."""
        paths = []
        if self.filename:
            paths += [os.path.join(config.TEMP_DIR, name)
                      for name in (self.filename, config.preview_filename(self.filename))]
        if self.downloaded_path:
            paths.append(self.downloaded_path)
        if self.video_id and os.path.isdir(config.TEMP_DIR):
            prefix = f"{self.video_id}{config.SUBTITLE_INFIX}"
            paths += [os.path.join(config.TEMP_DIR, name)
                      for name in os.listdir(config.TEMP_DIR) if name.startswith(prefix)]
        for path in paths:
            if os.path.isfile(path):
                try:
                    os.unlink(path)
                    log.debug("Deleted %s", path)
                except OSError as e:
                    log.warning("Failed to delete %s: %s", path, e)

    def requeue(self) -> None:
        """Reset this item to a fresh 'queued' state so the pipeline rebuilds it.

        The single re-queue contract used by every self-heal path (issue #10):
        prepare_for_play, load_state, PlayerCore, and SyncEngine. Keeps
        downloaded_path (so the encoder can reuse a complete raw download),
        playback_position (resume point survives a re-encode), duration and the
        subtitle tracks and choice.
        """
        self.status = "queued"
        self.filename = None
        self.progress = 0.0
        self.error = None

    @classmethod
    def from_dict(cls, d: dict) -> QueueItem:
        return cls(
            url=d["url"],
            video_id=d.get("video_id", ""),
            id=d.get("id", str(uuid.uuid4())),
            title=d.get("title", ""),
            status=d.get("status", "queued"),
            progress=d.get("progress", 0.0),
            error=d.get("error"),
            filename=d.get("filename"),
            playback_position=d.get("playback_position", 0.0),
            downloaded_path=d.get("downloaded_path"),
            playlist_item_id=d.get("playlist_item_id"),
            duration=d.get("duration", 0.0),
            subtitle_tracks=d.get("subtitle_tracks"),
            subtitle_track=d.get("subtitle_track"),
        )


class LibraryStore:
    def __init__(self) -> None:
        self.items: list[QueueItem] = []
        self.history: list[QueueItem] = []
        self.cursor_video_id: str | None = None
        self.loop_mode: bool = config.LOOP_MODE_DEFAULT

    def push_to_history(self, item: QueueItem) -> None:
        self.history.append(item)

    def pop_from_history(self) -> QueueItem | None:
        if not self.history:
            return None
        return self.history.pop()

    def add(self, url: str, mode: str = "queue") -> QueueItem:
        item = QueueItem(url=url)
        if mode == "queue":
            self.items.append(item)
        elif mode == "next":
            insert_idx = self._after_active_index()
            self.items.insert(insert_idx, item)
        elif mode == "now":
            self.items.insert(0, item)
        return item

    def remove(self, item_id: str) -> bool:
        for i, item in enumerate(self.items):
            if item.id == item_id:
                self.items.pop(i)
                return True
        return False

    def move(self, item_id: str, direction: str) -> bool:
        for i, item in enumerate(self.items):
            if item.id == item_id:
                if direction == "up" and i > 0:
                    self.items[i], self.items[i - 1] = self.items[i - 1], self.items[i]
                    return True
                if direction == "down" and i < len(self.items) - 1:
                    self.items[i], self.items[i + 1] = self.items[i + 1], self.items[i]
                    return True
                return False
        return False

    def can_move(self, item_id: str, direction: str) -> bool:
        """Return True if item can be moved in that direction (border check only)."""
        for i, item in enumerate(self.items):
            if item.id == item_id:
                if direction == "up":
                    return i > 0
                if direction == "down":
                    return i < len(self.items) - 1
        return False

    def advance_cursor(self, loop: bool) -> "QueueItem | None":
        """Return the next item to play, or None if end of playlist (stop mode).

        Cursor = first item with status 'playing', or last item with status 'done'.
        Returns items[cursor_idx + 1], wrapping to items[0] if loop=True,
        or None if loop=False and the cursor is at the last position.
        If no cursor exists (fresh playlist), returns items[0] or None if empty.
        Does NOT mutate any item state.

        When multiple items are 'done', the cursor is the LAST done item in the list.
        Items that precede the cursor (even if 'queued') are skipped until manually selected.
        """
        cursor_idx: int | None = None
        last_done_idx: int | None = None

        for i, item in enumerate(self.items):
            if item.status == "playing":
                cursor_idx = i
                break
            if item.status == "done":
                last_done_idx = i

        if cursor_idx is None:
            cursor_idx = last_done_idx

        if cursor_idx is None:
            return self.items[0] if self.items else None

        next_idx = cursor_idx + 1
        if next_idx >= len(self.items):
            return self.items[0] if loop else None
        return self.items[next_idx]

    def prepare_for_play(self, item: QueueItem) -> None:
        """Transition item to the correct pre-play state based on cache.

        any status + filename set but file gone → queued (self-heal, issue #10)
        done/error + cached MP4 → ready (instant replay)
        done/error + no cache  → queued (pipeline will re-download)
        ready / queued / downloading / encoding (with file) → unchanged
        """
        # A stale filename whose encoded file no longer exists on disk must be
        # re-queued regardless of status (issue #10). A ready/playing item with
        # a deleted cache file would otherwise be cast as a dead URL forever —
        # the cast 404s, the Chromecast stays IDLE, and play() silently no-ops.
        if item.filename and not item.cache_file_present():
            item.requeue()
            return
        if item.status not in ("done", "error"):
            return
        if item.cache_file_present():
            item.status = "ready"
            item.error = None
        else:
            item.requeue()

    def move_to_front(self, item_id: str) -> bool:
        for i, item in enumerate(self.items):
            if item.id == item_id:
                self.items.pop(i)
                self.items.insert(0, item)
                return True
        return False

    def next_pending(self) -> QueueItem | None:
        for item in self.items:
            if item.status in ("queued", "ready"):
                return item
        return None

    def first_queued(self) -> QueueItem | None:
        """First item with status 'queued' (for the prepare loop)."""
        for item in self.items:
            if item.status == "queued":
                return item
        return None

    def first_queued_after_cursor(self) -> QueueItem | None:
        """First 'queued' item after the cursor position.

        Cursor = first playing item, or last done item. If no cursor,
        searches from the beginning (equivalent to first_queued()).
        Used by the prepare loop so prefetch targets only items ahead of
        the current playback position.
        """
        cursor_idx: int | None = None
        last_done_idx: int | None = None

        for i, item in enumerate(self.items):
            if item.status == "playing":
                cursor_idx = i
                break
            if item.status == "done":
                last_done_idx = i

        if cursor_idx is None:
            cursor_idx = last_done_idx

        start = (cursor_idx + 1) if cursor_idx is not None else 0
        for item in self.items[start:]:
            if item.status == "queued":
                return item
        return None

    def first_ready(self) -> QueueItem | None:
        """First item with status 'ready', for display purposes."""
        for item in self.items:
            if item.status == "ready":
                return item
        return None

    def active_item(self) -> QueueItem | None:
        for item in self.items:
            if item.status in ACTIVE_STATUSES:
                return item
        return None

    def cursor_item(self) -> QueueItem | None:
        if self.cursor_video_id is None:
            return None
        return next((i for i in self.items if i.video_id == self.cursor_video_id), None)

    def _after_active_index(self) -> int:
        for i, item in enumerate(self.items):
            if item.status in ACTIVE_STATUSES:
                return i + 1
        return 0

    def save_state(self, path: str, playback_position: float = 0.0) -> None:
        # Apply the live playback position (passed by the daemon from
        # chromecast.current_time) onto the cursor item so a restart resumes
        # from the pause point rather than 0 (issue #7b). A zero/negative
        # value is ignored so it never clobbers a stored position.
        if playback_position > 0 and self.cursor_video_id is not None:
            for item in self.items:
                if item.video_id == self.cursor_video_id:
                    item.playback_position = playback_position
                    break
        data = {
            "version": 3,
            "cursor_video_id": self.cursor_video_id,
            "loop_mode": self.loop_mode,
            "items": [item.to_dict() for item in self.items],
            "history": [item.to_dict() for item in self.history],
        }
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        except Exception:
            log.exception("Failed to save state to %s", path)
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def load_state(self, path: str) -> float:
        """Load queue state from disk. Returns 0.0 (playback position unused in v2)."""
        if not os.path.isfile(path):
            return 0.0
        try:
            with open(path) as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError):
            log.warning("Corrupt or unreadable state file %s, starting fresh", path)
            return 0.0

        version = data.get("version", 1)
        if version not in (2, 3):
            backup = path + ".v1.bak"
            log.warning(
                "Unknown state version v%s; backing up to %s and starting fresh",
                version, backup,
            )
            os.replace(path, backup)
            return 0.0

        self.cursor_video_id = data.get("cursor_video_id")
        self.loop_mode = data.get("loop_mode", False)

        for raw in data.get("items", []):
            item = QueueItem.from_dict(raw)
            if item.status == "downloading":
                item.status = "queued"
                item.progress = 0.0
                item.filename = None
                item.downloaded_path = None
            elif item.status == "encoding":
                # Clean up partial encoded output so the cache check won't reuse it
                if item.downloaded_path:
                    base = os.path.splitext(os.path.basename(item.downloaded_path))[0]
                    partial = os.path.join(config.TEMP_DIR, config.cached_encoded_filename(base))
                    if os.path.isfile(partial):
                        try:
                            os.unlink(partial)
                        except OSError:
                            pass
                    # Keep downloaded_path only if the source file still exists
                    if not os.path.isfile(item.downloaded_path):
                        item.downloaded_path = None
                item.status = "queued"
                item.progress = 0.0
                item.filename = None
            elif item.status == "casting":
                item.status = "queued"
                item.progress = 0.0
                item.filename = None
            elif item.status in ("playing", "paused"):
                # The player starts idle: a video saved while playing or paused
                # (deploy) is ready again, resume position kept.
                if item.cache_file_present():
                    item.status = "ready"
                    item.progress = 0.0
                else:
                    item.requeue()
            elif item.status == "ready":
                # A restored 'ready' item whose encoded file is gone must be
                # re-queued, not trusted (issue #10) — otherwise the cast path
                # would 404 forever after a restart.
                if not item.cache_file_present():
                    item.requeue()
            elif item.status == "done":
                if item.cache_file_present():
                    item.status = "ready"
                item.progress = 0.0
            self.items.append(item)

        for raw in data.get("history", []):
            self.history.append(QueueItem.from_dict(raw))

        log.info(
            "Loaded state v%s: %d items, %d history, cursor=%s, loop=%s",
            version, len(self.items), len(self.history), self.cursor_video_id, self.loop_mode,
        )
        return 0.0
