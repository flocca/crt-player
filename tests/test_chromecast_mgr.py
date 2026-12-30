import asyncio
from unittest.mock import AsyncMock, MagicMock

import pychromecast
import pytest
from pychromecast.controllers.dashcast import DashCastController

from crt import config

from crt.chromecast_mgr import ChromecastManager

# ─── DashCast receiver page ───


def _dashcast_manager():
    mgr = ChromecastManager.__new__(ChromecastManager)
    mgr.cast = MagicMock()
    mgr._dashcast = MagicMock()
    return mgr


def test_launch_receiver_loads_url_with_force():
    mgr = _dashcast_manager()
    mgr.launch_receiver("http://10.0.0.5:8765/receiver")
    mgr._dashcast.load_url.assert_called_once_with("http://10.0.0.5:8765/receiver", force=True)


def test_launch_receiver_without_cast_raises():
    mgr = ChromecastManager()
    with pytest.raises(RuntimeError):
        mgr.launch_receiver("http://x/receiver")


def test_discover_registers_dashcast_controller(monkeypatch):
    cast = MagicMock()
    monkeypatch.setattr(pychromecast, "get_listed_chromecasts", lambda friendly_names: ([cast], MagicMock()))
    mgr = ChromecastManager()
    assert mgr._discover_sync() is True
    handlers = [c.args[0] for c in cast.register_handler.call_args_list]
    assert any(isinstance(h, DashCastController) for h in handlers)


def test_receiver_app_active_tracks_app_id():
    from pychromecast.config import APP_DASHCAST

    mgr = _dashcast_manager()
    mgr.cast.app_id = APP_DASHCAST
    assert mgr.receiver_app_active is True
    mgr.cast.app_id = "CC1AD845"
    assert mgr.receiver_app_active is False
    mgr.cast = None
    assert mgr.receiver_app_active is False


def test_quit_app_calls_cast_quit_app_and_swallows_errors():
    mgr = _dashcast_manager()
    mgr.cast.quit_app.side_effect = RuntimeError("timeout")
    mgr.quit_app()  # must not raise
    mgr.cast.quit_app.assert_called_once()
    ChromecastManager().quit_app()  # no cast: no-op


def _broken_browser():
    browser = MagicMock()

    def partial_stop():
        browser.listener.cancel()
        raise OSError("partial cleanup")

    browser.stop_discovery.side_effect = partial_stop
    return browser


@pytest.mark.asyncio
async def test_discovery_recovers_after_partial_stop(monkeypatch, caplog):
    mgr = ChromecastManager()
    stale, current, cast = _broken_browser(), MagicMock(), MagicMock()
    scan = MagicMock(side_effect=[([], stale), ([cast], current)])
    monkeypatch.setattr(pychromecast, "get_listed_chromecasts", scan)
    waiter = asyncio.create_task(mgr.wait_for_connection())
    await asyncio.sleep(0)
    retries = []

    async def retry(delay):
        retries.append(delay)
        assert len(retries) <= 2
        assert scan.call_count == 1
        assert not mgr.connected and not mgr._connected_event.is_set()
        assert not waiter.done()
        if len(retries) == 2:
            assert mgr.browser is None
            stale.zc.close.assert_called_once()
            stale.host_browser.stop.set.assert_called_once()
            stale.host_browser.join.assert_called_once()

    monkeypatch.setattr(asyncio, "sleep", retry)
    try:
        await mgr.discover_loop()
        await asyncio.wait_for(waiter, 1)
    finally:
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)
        mgr.shutdown()

    assert retries == [10, 10]
    assert scan.call_count == 2
    scan.assert_called_with(friendly_names=[config.CHROMECAST_NAME])
    assert mgr.connected and mgr.cast is cast
    cast.wait.assert_called_once()
    cast.register_handler.assert_called_once_with(mgr._dashcast)
    assert isinstance(mgr._dashcast, DashCastController)
    stale.listener.cancel.assert_called_once()
    current.stop_discovery.assert_called_once()
    assert any(
        "stop_discovery" in r.message and "attempt 2" in r.message
        and r.exc_info and isinstance(r.exc_info[1], OSError)
        for r in caplog.records
    )


@pytest.mark.asyncio
async def test_cancel_during_retry_after_partial_stop(monkeypatch):
    mgr = ChromecastManager()
    mgr.browser = stale = _broken_browser()
    scan = MagicMock()
    monkeypatch.setattr(pychromecast, "get_listed_chromecasts", scan)
    sleep = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await mgr.discover_loop()
    mgr.shutdown()
    sleep.assert_awaited_once_with(10)
    scan.assert_not_called()
    stale.listener.cancel.assert_called_once()
    assert not mgr.connected and not mgr._connected_event.is_set()


def test_shutdown_continues_after_cleanup_errors(caplog):
    mgr = ChromecastManager()
    mgr.browser = stale = _broken_browser()
    stale.zc.close.side_effect = RuntimeError("close failed")
    mgr.shutdown()
    mgr.shutdown()
    assert mgr.browser is None
    stale.listener.cancel.assert_called_once()
    stale.host_browser.stop.set.assert_called_once()
    stale.host_browser.join.assert_called_once()
    assert "shutdown" in caplog.text
    assert "partial cleanup" in caplog.text
    assert "close failed" in caplog.text


@pytest.mark.asyncio
async def test_shutdown_during_scan_releases_late_browser(monkeypatch):
    mgr = ChromecastManager()
    browser, cast = MagicMock(), MagicMock()

    def scan(friendly_names):
        mgr.shutdown()
        return [cast], browser

    monkeypatch.setattr(pychromecast, "get_listed_chromecasts", scan)
    await mgr.discover_loop()
    mgr.shutdown()
    browser.stop_discovery.assert_called_once()
    cast.wait.assert_not_called()
    assert mgr.browser is None
    assert not mgr.connected and not mgr._connected_event.is_set()
