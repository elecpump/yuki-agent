import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time

import psutil
import pytest

from yuki.bus import BusError, BusNode


pytestmark = [pytest.mark.e2e, pytest.mark.skipif(os.name != "nt", reason="Windows launcher")]

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNTIME_MODULES = ("yuki.supervisor.launcher", "yuki.supervisor", "yuki.app", "yuki.model_worker")


def _find_bus_port() -> int:
    # The wire bus binds three consecutive TCP ports starting at base_port.
    for _ in range(20):
        with socket.socket() as base, socket.socket() as xpub, socket.socket() as router:
            base.bind(("127.0.0.1", 0))
            port = base.getsockname()[1]
            if port > 65533:
                continue
            try:
                xpub.bind(("127.0.0.1", port + 1))
                router.bind(("127.0.0.1", port + 2))
            except OSError:
                continue
            return port
    pytest.fail("could not find three free consecutive ports for the wire bus")


def _health_pids(bus: BusNode, log_file: Path) -> dict[str, int]:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        try:
            health = {
                name: bus.request(f"health/{name}", {}, timeout_ms=500)
                for name in ("yuki", "model_worker")
            }
        except BusError:
            time.sleep(0.1)
            continue
        if all(status["healthy"] for status in health.values()):
            return {name: status["pid"] for name, status in health.items()}
        time.sleep(0.1)
    output = log_file.read_text(encoding="utf-8", errors="replace") if log_file.exists() else ""
    pytest.fail(f"Yuki and model_worker did not become healthy\n{output[-4000:]}")


def _runtime_processes(checkout: Path) -> list[psutil.Process]:
    workspace = os.path.normcase(str(checkout))
    return [
        process
        for process in psutil.process_iter(["cwd", "cmdline"])
        if process.info["cwd"]
        and os.path.normcase(process.info["cwd"]) == workspace
        and any(module in (process.info["cmdline"] or []) for module in RUNTIME_MODULES)
    ]


def test_windows_launcher_starts_and_stops_both_processes(tmp_path: Path) -> None:
    checkout = tmp_path / "yuki checkout"
    checkout.mkdir()
    launcher = Path(shutil.copyfile(REPO_ROOT / "yuki.cmd", checkout / "yuki.cmd"))
    port = _find_bus_port()
    (checkout / "config.yaml").write_text(
        json.dumps(
            {
                "bus": {"base_port": port, "register_interval_s": 1},
                "vlm": {"enabled": False},
                "stt": {"enabled": False},
                "local_brain": {"enabled": False},
            }
        ),
        encoding="utf-8",
    )
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("YUKI_")}
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env["PATH"]

    def run(action: str) -> str:
        result = subprocess.run(
            [env["COMSPEC"], "/d", "/c", "call", str(launcher), action],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=40,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout

    bus = BusNode(base_port=port)
    log_file = checkout / "logs" / "yuki.log"
    try:
        assert "Yuki Agent started" in run("start")
        pids = _health_pids(bus, log_file)
        assert log_file.is_file()
        processes = _runtime_processes(checkout)
        assert set(pids.values()) <= {process.pid for process in processes}

        run("start")
        assert _health_pids(bus, log_file) == pids
        assert {process.pid for process in _runtime_processes(checkout)} == {
            process.pid for process in processes
        }

        assert "Yuki Agent stopped." in run("stop")
        _, survivors = psutil.wait_procs(processes, timeout=5)
        assert survivors == []
        run("stop")

        assert "Yuki Agent started" in run("start")
        _health_pids(bus, log_file)
        processes = _runtime_processes(checkout)
        assert "Yuki Agent stopped." in run("stop")
        _, survivors = psutil.wait_procs(processes, timeout=5)
        assert survivors == []
    finally:
        bus.close()
        remaining = _runtime_processes(checkout)
        for process in remaining:
            try:
                process.kill()
            except psutil.NoSuchProcess:
                pass
        psutil.wait_procs(remaining, timeout=5)
