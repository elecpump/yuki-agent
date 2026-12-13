"""Start and stop a background supervisor from the Windows command line."""

import argparse
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import time

import pywintypes
import win32api
import win32con
import win32event
from winerror import ERROR_ALREADY_EXISTS, ERROR_FILE_NOT_FOUND

from yuki.config import Config
from yuki.supervisor.main import main as run_supervisor

LOG_PATH = Path("logs/yuki.log")


def _event_name(name: str) -> str:
    workspace = os.path.normcase(str(Path.cwd().resolve()))
    workspace_id = hashlib.sha256(workspace.encode("utf-8")).hexdigest()[:24]
    return rf"Local\yuki-{workspace_id}-{name}"


def _open_instance():
    try:
        return win32event.OpenEvent(win32con.SYNCHRONIZE, False, _event_name("stopped"))
    except pywintypes.error as exc:
        if exc.winerror != ERROR_FILE_NOT_FOUND:
            raise
        return None


def _start() -> None:
    instance = _open_instance()
    if instance is not None:
        instance.Close()
        print("Yuki Agent is already running or shutting down.")
        return

    LOG_PATH.parent.mkdir(exist_ok=True)
    startup = subprocess.STARTUPINFO()
    startup.dwFlags = subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = subprocess.SW_HIDE
    # Keep a hidden console so the supervisor can send CTRL_BREAK to its children.
    with LOG_PATH.open("ab") as log:
        child = subprocess.Popen(
            [sys.executable, "-m", "yuki.supervisor.launcher", "_run"],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"},
            creationflags=subprocess.CREATE_NEW_CONSOLE,
            startupinfo=startup,
        )

    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        instance = _open_instance()
        if instance is not None:
            instance.Close()
            print(f"Yuki Agent started. Log: {LOG_PATH}")
            return
        if child.poll() is not None:
            raise SystemExit(f"Yuki Agent exited during startup. See {LOG_PATH}.")
        time.sleep(0.05)
    raise SystemExit(f"Timed out waiting for Yuki Agent to start. See {LOG_PATH}.")


def _stop() -> None:
    stopped = _open_instance()
    if stopped is None:
        print("Yuki Agent is already stopped.")
        return

    try:
        # The stop request can arrive while the supervisor is still initializing.
        stop = win32event.CreateEvent(None, True, True, _event_name("stop"))
        try:
            win32event.SetEvent(stop)
            if win32event.WaitForSingleObject(stopped, 30_000) != win32event.WAIT_OBJECT_0:
                raise SystemExit(f"Timed out waiting for Yuki Agent to stop. See {LOG_PATH}.")
        finally:
            stop.Close()
    finally:
        stopped.Close()
    print("Yuki Agent stopped.")


def _run() -> None:
    config = Config.from_env()
    stopped = win32event.CreateEvent(None, True, False, _event_name("stopped"))
    if win32api.GetLastError() == ERROR_ALREADY_EXISTS:
        stopped.Close()
        return

    try:
        stop = win32event.CreateEvent(None, True, False, _event_name("stop"))
        try:
            run_supervisor(
                config=config,
                stop_requested=lambda: (
                    win32event.WaitForSingleObject(stop, 0) == win32event.WAIT_OBJECT_0
                ),
            )
        finally:
            stop.Close()
    finally:
        win32event.SetEvent(stopped)
        stopped.Close()


def main() -> None:
    if sys.argv[1:] == ["_run"]:
        _run()
        return

    parser = argparse.ArgumentParser(prog="yuki.cmd", description=__doc__)
    parser.add_argument("command", choices=("start", "stop"))
    args = parser.parse_args()
    if args.command == "start":
        _start()
    else:
        _stop()


if __name__ == "__main__":
    main()
