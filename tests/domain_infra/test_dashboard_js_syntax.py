from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path("src/dashboard/static")
MODULES = sorted([STATIC / "main.js", *(STATIC / "modules").glob("*.js")])

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


@pytest.mark.parametrize("path", MODULES, ids=lambda p: p.name)
def test_dashboard_module_parses(path: Path, tmp_path: Path) -> None:
    copy = tmp_path / f"{path.stem}.mjs"
    copy.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    result = subprocess.run(["node", "--check", str(copy)], capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 0, f"{path}: {result.stderr.strip()[:400]}"
