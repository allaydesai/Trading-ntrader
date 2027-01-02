"""configure_logging can target a stream other than stdout (the MCP server uses stderr)."""

import io

import pytest
import structlog

from src.utils.logging import configure_logging
from tests.logging_state import restored_logging

pytestmark = pytest.mark.unit


@pytest.fixture
def restore_logging():
    with restored_logging():
        yield


def test_console_output_goes_to_the_given_stream(restore_logging, capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    buffer = io.StringIO()
    configure_logging(stream=buffer)
    structlog.get_logger("probe").warning("probe_event")

    assert "probe_event" in buffer.getvalue()
    assert "probe_event" not in capsys.readouterr().out


def test_defaults_to_stdout(restore_logging, capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    configure_logging()
    structlog.get_logger("probe").warning("probe_default")

    assert "probe_default" in capsys.readouterr().out
