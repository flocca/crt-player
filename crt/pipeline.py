from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from pathlib import Path
from typing import Callable

import yt_dlp

from crt import config, subtitles
from crt.library_store import QueueItem, LibraryStore

log = logging.getLogger(__name__)
HDR_TRANSFERS = {"arib-std-b67", "smpte2084"}


def _tracks_of(info: dict) -> list[dict]:
    """The subtitle tracks in yt-dlp's info; [] when they can't be read, so a
    subtitle problem never fails the preparation of the video."""
    try:
        return subtitles.list_tracks(info)
    except Exception:
        log.warning("Unreadable subtitle data for %s", info.get("id"), exc_info=True)
        return []


async def fetch_metadata(url: str) -> tuple[str, str, float, list[dict]]:
    """Return (title, video_id, duration, subtitle tracks) for the given URL.

    Duration is 0 if unknown. The tracks come from the same extract_info call,
    with no extra request to YouTube.
    """
    def _extract():
        opts = {"quiet": True, "no_warnings": True, "skip_download": True}
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
            return (
                info.get("title", "Unknown"),
                info.get("id", ""),
                float(info.get("duration") or 0.0),
                _tracks_of(info),
            )

    return await asyncio.to_thread(_extract)


async def fetch_title(url: str) -> tuple[str, str, float]:
    """Return (title, video_id, duration) for the given URL; duration 0 if unknown."""
    title, video_id, duration, _ = await fetch_metadata(url)
    return title, video_id, duration


async def download_video(
    url: str, temp_dir: str, on_progress: Callable[[float], None]
) -> tuple[str, float]:
    result_path: str = ""
    duration: float = 0.0

    def _download():
        nonlocal result_path, duration

        def progress_hook(d):
            if d["status"] == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                if total > 0:
                    pct = d.get("downloaded_bytes", 0) / total * 100
                    on_progress(pct)
            elif d["status"] == "finished":
                on_progress(100.0)

        opts = {
            "format": f"bestvideo[height<={config.MAX_VIDEO_HEIGHT}]+bestaudio/best[height<={config.MAX_VIDEO_HEIGHT}]",
            "outtmpl": os.path.join(temp_dir, "%(id)s.%(ext)s"),
            "progress_hooks": [progress_hook],
            "quiet": True,
            "no_warnings": True,
            "merge_output_format": "mp4",
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            duration = info.get("duration", 0.0) or 0.0
            result_path = ydl.prepare_filename(info)
            # yt-dlp may merge to mp4
            base, _ = os.path.splitext(result_path)
            mp4_path = base + ".mp4"
            if os.path.exists(mp4_path):
                result_path = mp4_path

    await asyncio.to_thread(_download)
    return result_path, duration


def _build_video_filter(crop_detect: str | None = None) -> str:
    w, h = 768, 576
    out_w = w * 16 // 12  # 1024
    prefix = f"{crop_detect}," if crop_detect else ""

    top = config.MARGIN_TOP
    bottom = config.MARGIN_BOTTOM
    left = config.MARGIN_LEFT
    right = config.MARGIN_RIGHT
    has_margins = any((top, bottom, left, right))

    if not has_margins:
        # Back-compat fast path: keep filter byte-identical to the pre-margin
        # version so cached encoded files stay valid.
        if config.SCALE_MODE == "crop":
            return (
                f"{prefix}scale={w}:{h}:force_original_aspect_ratio=increase,"
                f"crop={w}:{h},scale={out_w}:{h},setsar=1:1"
            )
        return (
            f"{prefix}scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:({w}-iw)/2:({h}-ih)/2,"
            f"scale={out_w}:{h},setsar=1:1"
        )

    inner_w = w - left - right
    inner_h = h - top - bottom
    if config.SCALE_MODE == "crop":
        return (
            f"{prefix}scale={inner_w}:{inner_h}:force_original_aspect_ratio=increase,"
            f"crop={inner_w}:{inner_h},"
            f"pad={w}:{h}:{left}:{top}:color=black,"
            f"scale={out_w}:{h},setsar=1:1"
        )
    return (
        f"{prefix}scale={inner_w}:{inner_h}:force_original_aspect_ratio=decrease,"
        f"pad={inner_w}:{inner_h}:({inner_w}-iw)/2:({inner_h}-ih)/2,"
        f"pad={w}:{h}:{left}:{top}:color=black,"
        f"scale={out_w}:{h},setsar=1:1"
    )


async def _get_duration(path: str) -> float:
    """Return duration in seconds using ffprobe."""
    cmd = [
        "ffprobe", "-v", "quiet",
        "-show_entries", "format=duration",
        "-of", "csv=p=0",
        path,
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
    )
    stdout, _ = await proc.communicate()
    try:
        return float(stdout.decode().strip())
    except (ValueError, AttributeError):
        return 0.0


async def _probe_video(path: str) -> dict:
    proc = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=codec_name,pix_fmt,color_transfer",
        "-of", "json", path,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    stdout, _ = await proc.communicate()
    if proc.returncode != 0:
        return {}
    streams = json.loads(stdout).get("streams", [])
    return streams[0] if streams else {}


async def _cached_video_incompatible(path: str) -> bool:
    stream = await _probe_video(path)
    return bool(stream) and (
        stream.get("codec_name") != "h264"
        or stream.get("pix_fmt") not in {"yuv420p", "yuvj420p"}
        or stream.get("color_transfer") in HDR_TRANSFERS
    )


async def _hdr_to_sdr_filter() -> str:
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-hide_banner", "-h", "filter=scale",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    stdout, _ = await proc.communicate()
    if b"out_transfer" in stdout and b"out_primaries" in stdout:
        return "scale=out_primaries=bt709:out_transfer=bt709:out_color_matrix=bt709:out_range=tv"

    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-hide_banner", "-filters",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    stdout, _ = await proc.communicate()
    filters = stdout.split()
    if b"zscale" not in filters or b"tonemap" not in filters:
        raise RuntimeError("Per convertire i video HDR serve FFmpeg con tone mapping in scale o con zscale e tonemap")
    return (
        "zscale=transfer=linear:npl=100,format=gbrpf32le,tonemap=mobius,"
        "zscale=primaries=bt709:transfer=bt709:matrix=bt709:range=limited"
    )


async def make_preview(encoded_path: str) -> str | None:
    """Remux the encoded file without audio, for muted previews.

    Writes to a temp name and renames, so a half-written copy is never taken
    as present. Returns the final path, or None on failure (never raises).
    """
    final = os.path.join(
        os.path.dirname(encoded_path),
        config.preview_filename(os.path.basename(encoded_path)),
    )
    # Unique per call: backfill_previews and _prepare_one can remux the same
    # video at once, and a shared temp file would mix the two outputs.
    tmp = f"{os.path.splitext(final)[0]}.{uuid.uuid4().hex[:12]}.part.mp4"
    cmd = [
        "ffmpeg", "-v", "error", "-y", "-i", encoded_path,
        "-map", "0:v", "-c", "copy", "-an", "-movflags", "+faststart", tmp,
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
        )
        await proc.wait()
        if proc.returncode == 0 and not os.path.isfile(encoded_path):
            # Deleted while ffmpeg read it (Elimina, sync): its files are gone,
            # the copy must not come back after them.
            log.info("Preview of %s dropped: the video was deleted", encoded_path)
        elif proc.returncode == 0:
            os.replace(tmp, final)
            return final
        else:
            log.warning("Preview remux failed for %s (ffmpeg exit %s)", encoded_path, proc.returncode)
    except Exception as e:
        log.warning("Preview remux failed for %s: %s", encoded_path, e)
    try:
        os.unlink(tmp)
    except OSError:
        pass
    return None


async def _detect_crop(input_path: str) -> str | None:
    """Run a quick cropdetect pass and return the most common crop value."""
    if not config.AUTO_CROP:
        return None
    cmd = [
        "ffmpeg", "-i", input_path,
        "-vf", "cropdetect=24:16:0",
        "-frames:v", "120",
        "-f", "null", "-",
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
    )
    _, stderr = await proc.communicate()
    crops: dict[str, int] = {}
    for line in stderr.decode(errors="replace").splitlines():
        if "crop=" in line:
            crop_val = line.rpartition("crop=")[2].strip()
            crops[crop_val] = crops.get(crop_val, 0) + 1
    if not crops:
        return None
    best = max(crops, key=crops.get)
    # Only apply if it actually trims something (not full-frame crop)
    parts = best.split(":")
    if len(parts) == 4:
        cw, ch = int(parts[0]), int(parts[1])
        # Skip if crop removes less than 16px on any side
        if cw < 32 or ch < 32:
            return None
        return f"crop={best}"
    return None


async def encode_video(
    input_path: str,
    output_path: str,
    duration_secs: float,
    on_progress: Callable[[float], None],
    worker: PipelineWorker | None = None,
) -> str:
    crop_filter = await _detect_crop(input_path)
    if crop_filter:
        log.info("Detected source black bars, applying: %s", crop_filter)
    video_filter = _build_video_filter(crop_filter)
    stream = await _probe_video(input_path)
    if not stream:
        raise RuntimeError(f"Impossibile leggere la traccia video di {input_path}")
    if stream.get("color_transfer") in HDR_TRANSFERS:
        video_filter += "," + await _hdr_to_sdr_filter()
        log.info("Conversione HDR in SDR BT.709: %s", input_path)
    if worker and worker._prepare_cancel.is_set():
        return output_path

    # -threads vale per il file che segue: prima di -i la decodifica, dopo x264.
    threads = ["-threads", str(config.ENCODE_THREADS)] if config.ENCODE_THREADS else []
    filter_threads = ["-filter_threads", str(config.ENCODE_THREADS)] if threads else []
    cmd = [
        "ffmpeg", "-y", *filter_threads, *threads, "-i", input_path,
        "-vf", video_filter,
        "-c:v", "libx264", "-pix_fmt", "yuv420p", *threads,
        "-r", "25",
        "-progress", "pipe:1",
        "-loglevel", "error",
        output_path,
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE
    )
    if worker:
        worker._current_proc = proc
        if worker._prepare_cancel.is_set() and proc.returncode is None:
            proc.terminate()
    while True:
        line = await proc.stdout.readline()
        if not line:
            break
        decoded = line.decode().strip()
        if decoded.startswith("out_time_us="):
            try:
                us = int(decoded.split("=")[1])
                if duration_secs > 0:
                    pct = min(100.0, (us / 1_000_000) / duration_secs * 100)
                    on_progress(pct)
            except ValueError:
                pass
    await proc.wait()
    if worker:
        worker._current_proc = None
    cancelled = worker is not None and worker._prepare_cancel.is_set()
    if proc.returncode != 0 and not cancelled:
        raise RuntimeError(f"ffmpeg failed with exit code {proc.returncode}")
    if proc.returncode == 0:
        on_progress(100.0)
    return output_path


class PipelineWorker:
    """Downloads and encodes queued items. Playback is PlayerCore's job."""

    def __init__(self, queue: LibraryStore) -> None:
        self.queue = queue
        self._prepare_cancel = asyncio.Event()
        self._prepare_wake = asyncio.Event()
        self._current_proc: asyncio.subprocess.Process | None = None
        self._preparing: QueueItem | None = None  # item inside _prepare_one
        self._on_update: Callable | None = None
        self.loop_mode: bool = config.LOOP_MODE_DEFAULT

    def set_update_callback(self, callback: Callable) -> None:
        self._on_update = callback

    def notify(self) -> None:
        if self._on_update:
            self._on_update()

    def cancel_prepare(self) -> None:
        self._prepare_cancel.set()
        if self._current_proc and self._current_proc.returncode is None:
            self._current_proc.terminate()

    def cancel_prepare_for(self, video_id: str) -> None:
        """Cancel the preparation in progress if it is for video_id.

        Called when a video leaves the library (issue #17): otherwise the
        worker keeps the removed item and ffmpeg runs to the end, holding up
        the queue for a video nobody can play any more.
        """
        if self._preparing is not None and self._preparing.video_id == video_id:
            log.info("Cancelling preparation of %s: removed from the library", video_id)
            self.cancel_prepare()

    def cancel_current(self) -> None:
        self.cancel_prepare()

    def wake(self) -> None:
        self._prepare_wake.set()

    def wake_prepare(self) -> None:
        """Wake the prepare loop (new item queued, cache miss)."""
        self._prepare_wake.set()

    async def run_prepare(self) -> None:
        while True:
            self._prepare_cancel.clear()
            item = self.queue.first_queued_after_cursor()
            # Fallback: after a loop-wrap, the next candidate may be before the
            # cursor (e.g. items[0] after all items are done). first_queued()
            # finds it while first_queued_after_cursor() would not.
            if item is None:
                item = self.queue.first_queued()
            if item is None:
                self._prepare_wake.clear()
                await self._prepare_wake.wait()
                continue
            await self._prepare_one(item)

    async def _ensure_preview(self, item: QueueItem) -> None:
        """Make the audio-less copy if missing; a failure never touches the status."""
        if item.preview_present():
            return
        await make_preview(os.path.join(config.TEMP_DIR, item.filename))
        self.notify()

    async def backfill_previews(self) -> None:
        """One-shot: make the preview copy of ready items encoded before it existed."""
        for item in list(self.queue.items):
            if self._preparing is not None and self._preparing.video_id == item.video_id:
                continue  # _prepare_one makes its copy
            if item.cache_file_present() and not item.preview_present():
                await self._ensure_preview(item)

    async def requeue_incompatible_cache(self) -> None:
        """Check restored MP4s before the player starts serving them."""
        for item in self.queue.items:
            if item.cache_file_present() and await _cached_video_incompatible(
                os.path.join(config.TEMP_DIR, item.filename)
            ):
                log.info("Ricodifica del video in cache con formato incompatibile: %s", item.filename)
                item.requeue()

    async def _probe_duration(self, item: QueueItem) -> None:
        """Read the duration from the encoded file, the one the TV plays.

        yt-dlp's metadata can be a second off (411 s for a 410.5 s file), and
        the row would then disagree with the same video probed elsewhere.
        A failed probe keeps the metadata.
        """
        duration = await _get_duration(os.path.join(config.TEMP_DIR, item.filename))
        if duration > 0:
            item.duration = duration
            self.notify()

    async def backfill_durations(self) -> None:
        """One-shot: read with ffprobe the duration of items cached before the field existed."""
        for item in list(self.queue.items):
            if item.duration <= 0 and item.cache_file_present():
                await self._probe_duration(item)

    @staticmethod
    def _store_tracks(item: QueueItem, tracks: list[dict]) -> None:
        """An empty answer never replaces a known list: YouTube may have
        answered without the tracks this time."""
        if tracks or item.subtitle_tracks is None:
            item.subtitle_tracks = tracks

    async def backfill_subtitle_tracks(self, pause_s: float = 20.0) -> None:
        """One-shot: ask YouTube the track list of items cached before it was stored.

        One video at a time with a pause in between, so the startup doesn't
        hammer YouTube; a failure only leaves that item unknown.
        """
        first = True
        for item in list(self.queue.items):
            if item.subtitle_tracks is not None or not item.cache_file_present():
                continue
            if not first:
                await asyncio.sleep(pause_s)
                # The pipeline may have filled it, or the sync removed it, meanwhile.
                if item.subtitle_tracks is not None or item not in self.queue.items:
                    continue
            first = False
            try:
                tracks = await asyncio.to_thread(subtitles.fetch_tracks, item.url)
            except Exception as e:
                log.warning("Subtitle tracks of %s not fetched: %s", item.video_id, e)
                continue
            self._store_tracks(item, tracks)
            self.notify()

    async def _prepare_one(self, item: QueueItem) -> None:
        self._preparing = item
        try:
            item.title, video_id, duration, tracks = await fetch_metadata(item.url)
            if video_id:
                item.video_id = video_id
            self._store_tracks(item, tracks)
            # Metadata only fills an unknown duration: _probe_duration reads
            # the encoded file once it exists.
            if duration > 0 and item.duration <= 0:
                item.duration = duration
            self.notify()

            # Check for cached encoded file
            cached_encoded = os.path.join(config.TEMP_DIR, config.cached_encoded_filename(video_id))
            if (
                video_id and os.path.isfile(cached_encoded)
                and not await _cached_video_incompatible(cached_encoded)
            ):
                if self._prepare_cancel.is_set():
                    return
                log.info("Using cached encoded file: %s", cached_encoded)
                item.filename = os.path.basename(cached_encoded)
                item.status = "ready"
                self.notify()
                await self._probe_duration(item)
                await self._ensure_preview(item)
                return

            # Skip download if file already exists from a previous interrupted session
            if item.downloaded_path and os.path.isfile(item.downloaded_path):
                log.info("Resuming encode from existing download: %s", item.downloaded_path)
                downloaded_path = item.downloaded_path
                duration = await _get_duration(downloaded_path)
                if duration > 0 and item.duration <= 0:
                    item.duration = duration
            else:
                # Download
                item.status = "downloading"
                item.progress = 0.0
                self.notify()
                log.info("Downloading: %s (%s)", item.title, item.url)
                t0 = time.monotonic()

                def dl_progress(pct: float) -> None:
                    item.progress = pct
                    self.notify()

                downloaded_path, duration = await download_video(
                    item.url, config.TEMP_DIR, dl_progress
                )
                item.downloaded_path = downloaded_path
                if duration > 0 and item.duration <= 0:
                    item.duration = duration

                if self._prepare_cancel.is_set():
                    item.status = "queued"
                    item.progress = 0.0
                    self.notify()
                    return

                size_mb = os.path.getsize(downloaded_path) / (1024 * 1024)
                log.info(
                    "Downloaded: %s in %.1fs (%.1f MB, video duration %.0fs)",
                    item.title, time.monotonic() - t0, size_mb, duration,
                )

            # Encode
            item.status = "encoding"
            item.progress = 0.0
            self.notify()
            log.info("Encoding: %s (video duration %.0fs)", item.title, duration)
            t0 = time.monotonic()

            base = os.path.splitext(os.path.basename(downloaded_path))[0]
            encoded_path = os.path.join(config.TEMP_DIR, config.cached_encoded_filename(base))

            def enc_progress(pct: float) -> None:
                item.progress = pct
                self.notify()

            pending_path = Path(encoded_path).with_suffix(f".{uuid.uuid4().hex[:12]}.part.mp4")
            try:
                await encode_video(downloaded_path, str(pending_path), duration, enc_progress, worker=self)
                if self._prepare_cancel.is_set():
                    item.requeue()
                    self.notify()
                    return

                preview = config.preview_filename(os.path.basename(encoded_path))
                Path(config.TEMP_DIR, preview).unlink(missing_ok=True)
                os.replace(pending_path, encoded_path)
            finally:
                pending_path.unlink(missing_ok=True)

            item.filename = os.path.basename(encoded_path)
            item.status = "ready"
            self.notify()
            log.info("Ready: %s (encoded in %.1fs)", item.title, time.monotonic() - t0)
            await self._probe_duration(item)
            await self._ensure_preview(item)

        except Exception as e:
            log.exception("Pipeline prepare error for %s", item.url)
            item.status = "error"
            item.error = str(e)
            self.notify()
        finally:
            self._preparing = None
