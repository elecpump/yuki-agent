"""Smoke test the Windows release executable with an isolated supervisor."""

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest


@pytest.mark.e2e
@pytest.mark.skipif(os.name != "nt", reason="Windows desktop launcher")
def test_pet_start_duplicate_and_stop(tmp_path):
    root = Path(__file__).resolve().parents[1]
    exe = Path("frontend/src-tauri/target/release/yuki-desktop.exe")
    if not (root / exe).exists():
        pytest.skip("Build the Tauri release first")
    (tmp_path / exe).parent.mkdir(parents=True)
    (tmp_path / "scripts").mkdir()
    shutil.copy(root / "scripts/desktop_pet.py", tmp_path / "scripts")
    (tmp_path / "config.yaml").touch()
    # The stub records orderly shutdown without starting capture or loading models.
    package = tmp_path / "yuki"
    package.mkdir()
    (package / "__init__.py").touch()
    (package / "supervisor.py").write_text(
        """import os, signal, threading
from pathlib import Path
stop = threading.Event()
signal.signal(signal.SIGBREAK, lambda *_: stop.set())
Path("started").write_text(str(os.getpid()))
for _ in range(300):
    if stop.wait(0.1):
        Path("stopped").touch()
        break
"""
    )
    shutil.copy(root / exe, tmp_path / exe)

    def launch(action):
        return subprocess.run(
            [sys.executable, "scripts/desktop_pet.py", action],
            cwd=tmp_path,
            env={**os.environ, "YUKI_DESKTOP_LAUNCH_BACKEND": "true"},
            capture_output=True,
            text=True,
            timeout=40,
            check=True,
        )

    try:
        launch("start")
        for _ in range(50):
            if (tmp_path / "started").exists():
                break
            time.sleep(0.1)
        log = (tmp_path / "logs/desktop.log").read_text(errors="replace")
        if "using external" in log or "occupied" in log:
            pytest.skip("Gateway port already in use")
        assert (tmp_path / "started").exists(), log
        pid = int((tmp_path / "started").read_text())
        assert "already running" in launch("start").stdout
    finally:
        launch("stop")
    assert (tmp_path / "stopped").exists()
    assert not psutil.pid_exists(pid)
    launch("stop")
