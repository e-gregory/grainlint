"""Browser tests of the playground: Monaco + the analyzer in Pyodide, driven by Playwright.

Needs the vendored assets (``npm install`` in ``playground/`` and ``python
playground/build.py vendor``), Node and Playwright with a Chromium.  Skipped
when any of them is missing.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PLAYGROUND = ROOT / "playground"

pytestmark = pytest.mark.browser


def _build_module():
    spec = importlib.util.spec_from_file_location("playground_build", PLAYGROUND / "build.py")
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def site():
    if not (PLAYGROUND / "vendor" / "python" / "index.json").exists():
        pytest.skip("playground/vendor is not built (python playground/build.py vendor)")
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    if subprocess.run([node, "-e", "require('playwright')"], capture_output=True, check=False).returncode != 0:
        pytest.skip("Playwright is not installed for node")
    build = _build_module()
    # vendor/ must hold this checkout's code, or the browser would test something else
    subprocess.run([sys.executable, str(PLAYGROUND / "build.py"), "python"], check=True, capture_output=True)
    httpd = build.serve(PLAYGROUND, port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield node, f"http://127.0.0.1:{httpd.server_address[1]}/"
    httpd.shutdown()


def test_playground_end_to_end(site):
    node, url = site
    p = subprocess.run(
        [node, "--test", "--test-concurrency=1", str(Path(__file__).with_name("playground.test.js"))],
        env=dict(os.environ, PLAYGROUND_URL=url), capture_output=True, text=True, timeout=900, check=False,
    )  # fmt: skip
    assert p.returncode == 0, p.stdout[-6000:] + p.stderr[-2000:]
