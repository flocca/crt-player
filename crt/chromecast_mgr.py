from __future__ import annotations

import asyncio
import logging
from threading import Lock
from typing import Callable

import pychromecast
from pychromecast.config import APP_DASHCAST
from pychromecast.controllers.dashcast import DashCastController

from crt import config

log = logging.getLogger(__name__)


class ChromecastManager:
    """Discovery, connection and app lifecycle of the Chromecast.

    Playback itself happens in our receiver page (crt/receiver_page), which
    the daemon opens through DashCast and drives over ReceiverChannel; this
    class only launches and quits that app.
    """

    def __init__(self) -> None:
        self.cast: pychromecast.Chromecast | None = None
        self.browser: pychromecast.CastBrowser | None = None
        self._browser_lock = Lock()
        self._shutdown = False
        self.connected: bool = False
        self.device_name: str = ""
        self.volume: float = 1.0
        self._on_connection_change: Callable | None = None
        self._connected_event = asyncio.Event()
        self._dashcast: DashCastController | None = None

    def set_connection_callback(self, callback: Callable) -> None:
        self._on_connection_change = callback

    @staticmethod
    def _stop_browser(browser: pychromecast.CastBrowser, context: str) -> bool:
        try:
            browser.stop_discovery()
            return True
        except Exception:
            log.exception("Chromecast stop_discovery failed (%s)", context)

        # PyChromecast 14 cancels the listener first. Never cancel it twice.
        # Finish the independent cleanup steps even if Zeroconf.close fails.
        try:
            browser.zc.close()
        except Exception:
            log.exception("Chromecast Zeroconf.close failed (%s)", context)
        try:
            browser.host_browser.stop.set()
            browser.host_browser.join()
        except Exception:
            log.exception("Chromecast host browser stop/join failed (%s)", context)
        return False

    async def discover(self, attempt: int = 1) -> bool:
        found = await asyncio.to_thread(self._discover_sync, attempt)
        # asyncio.Event must wake existing waiters on their own loop.
        if found:
            self._connected_event.set()
        else:
            self._connected_event.clear()
        self._notify_connection()
        return found

    def _discover_sync(self, attempt: int = 1) -> bool:
        with self._browser_lock:
            previous, self.browser = self.browser, None
        if previous is not None and not self._stop_browser(previous, f"attempt {attempt}"):
            self.connected = False
            return False
        if self._shutdown:
            return False
        chromecasts, browser = pychromecast.get_listed_chromecasts(
            friendly_names=[config.CHROMECAST_NAME]
        )
        # Cancelling to_thread doesn't stop an in-flight scan. Either shutdown
        # takes this browser or the worker itself closes a late result.
        with self._browser_lock:
            closing = self._shutdown
            if not closing:
                self.browser = browser
        if closing:
            self._stop_browser(browser, "shutdown")
            return False
        if not chromecasts:
            self.connected = False
            log.warning(
                "Chromecast '%s' not found; retrying in 10s",
                config.CHROMECAST_NAME,
            )
            return False
        cast = chromecasts[0]
        cast.wait()
        dashcast = DashCastController()
        cast.register_handler(dashcast)
        with self._browser_lock:
            if self._shutdown:
                return False
            self.cast = cast
            self._dashcast = dashcast
            self.device_name = cast.name
            self.connected = True
        log.info(
            "Connected to Chromecast '%s' at %s (model=%s)",
            self.device_name, getattr(self.cast, "uri", "?"), self.cast.model_name,
        )
        return True

    async def discover_loop(self) -> None:
        attempt = 1
        while not self.connected and not self._shutdown:
            log.info(
                "Searching for Chromecast '%s' (attempt %d)...",
                config.CHROMECAST_NAME, attempt,
            )
            if await self.discover(attempt) or self._shutdown:
                return
            await asyncio.sleep(10)
            attempt += 1

    def _notify_connection(self) -> None:
        if self._on_connection_change:
            self._on_connection_change()

    async def wait_for_connection(self) -> None:
        await self._connected_event.wait()

    def _safe_cmd(self, fn: object) -> None:
        try:
            fn()
        except Exception as e:
            log.warning("Chromecast command failed: %s", e)

    # ─── Receiver page through DashCast ────────────────────────────

    def launch_receiver(self, url: str) -> None:
        """Open DashCast on our page. Blocking (pychromecast I/O): call it via
        asyncio.to_thread. force=True makes the receiver navigate to the page
        instead of iframing it in DashCast's HTTPS shell (mixed content blocks
        an HTTP page there). Every call restarts the app and shows its logo."""
        if self.cast is None or self._dashcast is None:
            raise RuntimeError("Chromecast not connected")
        log.info("launch_receiver: url=%s pre_app_id=%s", url, self.cast.app_id)
        self._dashcast.load_url(url, force=True)

    @property
    def receiver_app_active(self) -> bool:
        return self.cast is not None and self.cast.app_id == APP_DASHCAST

    def quit_app(self) -> None:
        if self.cast is not None:
            log.info("chromecast: quit_app (app_id=%s)", self.cast.app_id)
            self._safe_cmd(self.cast.quit_app)

    def adjust_volume(self, delta: int) -> None:
        if not self.cast:
            return
        new_vol = max(0.0, min(1.0, self.volume + delta / 100.0))
        self._safe_cmd(lambda: self.cast.set_volume(new_vol))
        self.volume = new_vol

    def shutdown(self) -> None:
        with self._browser_lock:
            self._shutdown = True
            browser, self.browser = self.browser, None
        if browser is not None:
            self._stop_browser(browser, "shutdown")
