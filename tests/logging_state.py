"""Keep one test's logging setup from deafening ``capture_logs`` in a later test.

``configure_logging`` sets ``cache_logger_on_first_use=True``: a module's logger keeps the
processor *list object* that was current when it first logged. ``capture_logs`` edits the
current list in place, so it reaches those loggers only while that same object stays current.
A test that replaces the list (``configure_logging``, ``structlog.reset_defaults``, a reload of
``src.cli.main``) and does not put the original back leaves every already-used logger on a list
``capture_logs`` no longer edits. Later tests in the same worker then miss those events.

``restored_logging`` puts the originals back; ``structlog_list_kept`` (autouse, through
``tests/conftest.py``) fails the test that did not, instead of an unrelated one after it.
"""

import logging
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
import structlog


@contextmanager
def restored_logging() -> Iterator[None]:
    """Undo whatever the block does to the root logger and the structlog configuration.

    Not undone: a module's logger that logs for the first time inside the block, after a
    ``configure_logging`` there, stays cached on the block's list. Use local loggers in it.
    """
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    configured, config = structlog.is_configured(), structlog.get_config()
    try:
        yield
    finally:
        for handler in root.handlers:
            if handler not in handlers:
                handler.close()
        root.handlers = handlers
        root.setLevel(level)  # not root.level: this also clears the cached level checks
        if configured:
            structlog.configure(**config)  # the same list object, not a copy of it
        else:
            structlog.reset_defaults()


@contextmanager
def structlog_list_kept() -> Iterator[None]:
    """Fail if the block replaced a processor list that loggers may already be cached on."""
    before = structlog.get_config()
    yield
    if not before["cache_logger_on_first_use"]:
        return  # nothing is cached, so nothing can be stranded (e.g. the CLI's first import)
    if structlog.get_config()["processors"] is not before["processors"]:
        structlog.configure(**before)  # one failure here, not one in every later capture
        pytest.fail(
            "this test replaced structlog's processor list, so capture_logs would miss the "
            "loggers already in use; wrap the change in tests.logging_state.restored_logging"
        )
