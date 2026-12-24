"""The market-data import runbook exists, is linked from the entry points, and its code parses."""

import ast
import re
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[3]

RUNBOOK = REPO_ROOT / "docs" / "runbooks" / "market-data-import.md"


def test_the_runbook_is_linked_and_documents_the_wrapper() -> None:
    text = RUNBOOK.read_text()
    for needle in (
        "scripts/import-unit.sh",
        "--system",
        ".import-incomplete",
        "/proc/pressure/memory",
        "MANIFEST",
        "get_settings().catalog.catalog_base_path",
    ):
        assert needle in text
    for linker in ("README.md", "docs/index.md", "CLAUDE.md", "docs/agent/data-pipeline.md"):
        assert "runbooks/market-data-import.md" in (REPO_ROOT / linker).read_text(), linker


def test_the_runbook_python_snippets_parse() -> None:
    blocks = re.findall(r"```python\n(.*?)```", RUNBOOK.read_text(), flags=re.DOTALL)
    assert blocks
    for block in blocks:
        ast.parse(block)


def test_the_runbook_shell_blocks_are_valid_bash() -> None:
    blocks = re.findall(r"```bash\n(.*?)```", RUNBOOK.read_text(), flags=re.DOTALL)
    assert blocks
    for block in blocks:
        result = subprocess.run(
            ["bash", "-n"], input=block, capture_output=True, text=True, timeout=30, check=False
        )
        assert result.returncode == 0, f"{result.stderr}\n{block}"
