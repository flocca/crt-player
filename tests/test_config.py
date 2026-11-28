import importlib
import logging
import os

import pytest


def _reload_config(monkeypatch, **env):
    for k in (
        "CRT_MARGIN_TOP", "CRT_MARGIN_BOTTOM",
        "CRT_MARGIN_LEFT", "CRT_MARGIN_RIGHT",
    ):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    import crt.config as config
    importlib.reload(config)
    return config


def test_margins_default_to_zero(monkeypatch):
    cfg = _reload_config(monkeypatch)
    assert cfg.MARGIN_TOP == 0
    assert cfg.MARGIN_BOTTOM == 0
    assert cfg.MARGIN_LEFT == 0
    assert cfg.MARGIN_RIGHT == 0


def test_margins_read_from_env(monkeypatch):
    cfg = _reload_config(
        monkeypatch,
        CRT_MARGIN_TOP="10", CRT_MARGIN_BOTTOM="15",
        CRT_MARGIN_LEFT="5", CRT_MARGIN_RIGHT="8",
    )
    assert (cfg.MARGIN_TOP, cfg.MARGIN_BOTTOM) == (10, 15)
    assert (cfg.MARGIN_LEFT, cfg.MARGIN_RIGHT) == (5, 8)


def test_margins_negative_clamped_to_zero(monkeypatch):
    cfg = _reload_config(monkeypatch, CRT_MARGIN_TOP="-10")
    assert cfg.MARGIN_TOP == 0


def test_margins_invalid_string_fallback_to_zero(monkeypatch):
    cfg = _reload_config(monkeypatch, CRT_MARGIN_TOP="not-a-number")
    assert cfg.MARGIN_TOP == 0


def test_vertical_margins_clamped_to_half_frame(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="config")
    cfg = _reload_config(
        monkeypatch, CRT_MARGIN_TOP="500", CRT_MARGIN_BOTTOM="500",
    )
    # 500+500=1000, max_sum=288, factor=0.288 → each becomes round(500*0.288)=144
    assert cfg.MARGIN_TOP + cfg.MARGIN_BOTTOM <= 288
    assert cfg.MARGIN_TOP == 144
    assert cfg.MARGIN_BOTTOM == 144
    assert any("exceed 50%" in r.getMessage() for r in caplog.records)


def test_horizontal_margins_clamped_to_half_frame(monkeypatch):
    cfg = _reload_config(
        monkeypatch, CRT_MARGIN_LEFT="400", CRT_MARGIN_RIGHT="400",
    )
    assert cfg.MARGIN_LEFT + cfg.MARGIN_RIGHT <= 384
    assert cfg.MARGIN_LEFT == 192
    assert cfg.MARGIN_RIGHT == 192


def test_vertical_margins_asymmetric_round_respects_max_sum(monkeypatch):
    cfg = _reload_config(
        monkeypatch, CRT_MARGIN_TOP="77", CRT_MARGIN_BOTTOM="371",
    )
    # 77+371=448, factor=288/448=0.6428..., round gives 50+239=289 without clamp.
    # With the clamp we guarantee sum <= 288.
    assert cfg.MARGIN_TOP + cfg.MARGIN_BOTTOM <= 288


def test_youtube_env_vars_loaded(monkeypatch):
    cfg = _reload_config(
        monkeypatch,
        CRT_YT_PLAYLIST_ID="PLtestxxx",
        CRT_YT_CLIENT_SECRETS="/x/secrets.json",
        CRT_YT_TOKEN_FILE="/x/token.json",
        CRT_SYNC_INTERVAL_S="60",
        CRT_LOG_LEVEL="DEBUG",
    )
    assert cfg.YT_PLAYLIST_ID == "PLtestxxx"
    assert cfg.YT_CLIENT_SECRETS == "/x/secrets.json"
    assert cfg.YT_TOKEN_FILE == "/x/token.json"
    assert cfg.SYNC_INTERVAL_S == 60
    assert cfg.LOG_LEVEL == "DEBUG"


def test_youtube_env_vars_have_defaults(monkeypatch):
    for k in ("CRT_YT_PLAYLIST_ID", "CRT_YT_CLIENT_SECRETS", "CRT_YT_TOKEN_FILE",
              "CRT_SYNC_INTERVAL_S", "CRT_LOG_LEVEL"):
        monkeypatch.delenv(k, raising=False)
    cfg = _reload_config(monkeypatch)
    assert cfg.YT_PLAYLIST_ID == ""
    assert cfg.SYNC_INTERVAL_S == 300
    assert cfg.LOG_LEVEL == "INFO"
    assert "client_secrets.json" in cfg.YT_CLIENT_SECRETS
    assert "oauth_token.json" in cfg.YT_TOKEN_FILE


def test_preview_filename_derives_from_encoded_name():
    from crt import config
    assert config.preview_filename("abc_pal_crop_m35-30-25-35.mp4") == "abc_pal_crop_m35-30-25-35_noaudio.mp4"


def test_subtitle_filename_carries_video_and_track():
    from crt import config
    assert config.subtitle_filename("dS70nEztYws", "auto:en-orig") == "dS70nEztYws_subs_auto-en-orig.json3"
