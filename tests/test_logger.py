"""The application's log file: what reaches it, its level and Clear Logs."""

from __future__ import annotations

import logging

import pytest

from big_remote_play.utils.logger import Logger

NAME = "brp-logger-test"


@pytest.fixture
def log(fake_home):
    yield lambda **kwargs: Logger(NAME, **kwargs)
    logger = logging.getLogger(NAME)
    for handler in logger.handlers[:]:
        logger.removeHandler(handler)
        handler.close()
    logger.setLevel(logging.NOTSET)


def written(logger: Logger) -> str:
    return "".join(path.read_text(encoding="utf-8") for path in logger.log_dir.glob("*.log"))


def test_credentials_never_reach_the_file(log):
    logger = log()
    logger.warning("joining with tskey-auth-kABC123-SECRETVALUE")
    logging.getLogger(NAME).error("header %s", {"Authorization": "Bearer SECRETVALUE"})
    text = written(logger)
    assert "joining with" in text and "header" in text and "SECRETVALUE" not in text


def test_logging_goes_on_after_the_logs_are_cleared(log):
    logger = log()
    logger.info("before")
    logger.clear_old_logs()
    assert written(logger) == ""
    logger.info("after")
    text = written(logger)
    assert "after" in text and "before" not in text


def test_detailed_logs_stay_on_for_every_later_logger(log):
    log().set_verbose(True)
    logger = log()
    logger.debug("detail")
    assert "detail" in written(logger)
    logger.set_verbose(False)
    log().debug("too much")
    assert "too much" not in written(logger)


@pytest.mark.parametrize("enabled,level", [(True, logging.DEBUG), (False, logging.INFO)])
def test_the_app_starts_with_the_saved_setting(fake_home, enabled, level):
    from big_remote_play import app
    from big_remote_play.utils.config import Config

    Config().set("verbose_logging", enabled)
    logger = logging.getLogger("big-remoteplay")
    before = logger.level
    logger.setLevel(logging.ERROR)
    try:
        app.BigRemotePlayApp()
        assert logger.level == level
    finally:
        logger.setLevel(before)


def test_damaged_settings_are_named_in_the_log_file(fake_home, monkeypatch):
    from big_remote_play import app

    app.paths.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    (app.paths.CONFIG_DIR / "config.json").write_text("{ damaged")
    logger = logging.getLogger("big-remoteplay")
    before, level = logger.handlers[:], logger.level
    logger.handlers.clear()
    try:
        assert "config.json" in written(app.BigRemotePlayApp().logger)
    finally:
        for handler in logger.handlers:
            handler.close()
        logger.handlers[:] = before
        logger.setLevel(level)


def test_settings_left_behind_are_named_in_the_log_file(fake_home, monkeypatch):
    """The old folder is taken over before the log opens."""
    from big_remote_play import app

    logger = logging.getLogger("big-remoteplay")
    before, level = logger.handlers[:], logger.level
    logger.handlers.clear()
    monkeypatch.setattr(app.paths, "migrate_legacy_config_dir", lambda: "kept in the old folder")
    try:
        assert "kept in the old folder" in written(app.BigRemotePlayApp().logger)
    finally:
        for handler in logger.handlers:
            handler.close()
        logger.handlers[:] = before
        logger.setLevel(level)
