"""One test's logging setup must not deafen ``capture_logs`` in the tests after it."""

import logging

import pytest
import structlog
from structlog.testing import capture_logs

from src.utils.logging import configure_logging
from tests.logging_state import restored_logging, structlog_list_kept

pytestmark = pytest.mark.unit


@pytest.fixture
def used_logger(tmp_path, monkeypatch):
    """A logger already cached on the application's configuration, as a module's would be."""
    monkeypatch.chdir(tmp_path)  # configure_logging creates ./logs
    with restored_logging():
        configure_logging()
        logger = structlog.get_logger("used")
        logger.info("first_use")
        yield logger


def test_a_used_logger_is_still_captured_after_logging_was_reconfigured(used_logger):
    with restored_logging():
        configure_logging()

    with capture_logs() as captured:
        used_logger.info("later")

    assert [entry["event"] for entry in captured] == ["later"]


@pytest.mark.parametrize("replace", [configure_logging, structlog.reset_defaults])
def test_replacing_the_list_fails_the_test_that_did_it(used_logger, replace):
    with pytest.raises(pytest.fail.Exception, match="restored_logging"), structlog_list_kept():
        replace()

    with capture_logs() as captured:  # and the tests after it are unharmed
        used_logger.info("later")

    assert [entry["event"] for entry in captured] == ["later"]


def test_capturing_and_restoring_are_allowed(used_logger):
    with structlog_list_kept():
        with capture_logs():
            used_logger.info("captured")
        with restored_logging():
            configure_logging()


def test_the_first_configuration_of_a_process_is_allowed(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with restored_logging():
        structlog.reset_defaults()
        with structlog_list_kept():
            configure_logging()


def test_the_root_logger_is_put_back_and_the_blocks_handlers_closed(used_logger):
    root, child = logging.getLogger(), logging.getLogger("probe.child")
    with restored_logging():
        root.setLevel(logging.WARNING)
        kept = root.handlers[:]
        with restored_logging():
            configure_logging()
            log_file = next(h for h in root.handlers if isinstance(h, logging.FileHandler))
            root.setLevel(logging.DEBUG)
            assert child.isEnabledFor(logging.INFO)

        assert root.handlers == kept
        assert log_file.stream is None  # closed
        assert not child.isEnabledFor(logging.INFO)  # not the level cached inside the block
