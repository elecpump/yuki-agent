"""Double-click launcher for the Windows desktop companion."""

import msvcrt
import os
import subprocess
import sys
import time
from pathlib import Path

import psutil
import win32con
import win32gui
import win32process

ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "frontend"
EXE = FRONTEND / "src-tauri/target/release/yuki-desktop.exe"
LOG = ROOT / "logs/desktop.log"


def desktop() -> psutil.Process | None:
    for process in psutil.process_iter(["name", "exe", "cmdline"]):
        info = process.info
        if (
            info["name"] == EXE.name
            and info["exe"]
            and Path(info["exe"]) == EXE
            and "--pet" in (info["cmdline"] or [])
        ):
            return process
    return None


def window(process: psutil.Process) -> int | None:
    handles = []

    def collect(hwnd, _):
        if (
            win32process.GetWindowThreadProcessId(hwnd)[1] == process.pid
            and win32gui.GetWindowText(hwnd) == "Yuki"
        ):
            handles.append(hwnd)

    for _ in range(150):
        if not process.is_running():
            return None
        win32gui.EnumWindows(collect, None)
        if handles:
            return handles[0]
        time.sleep(0.1)
    raise SystemExit(f"Yuki window unavailable. See {LOG}")


def build_if_needed() -> None:
    sources = [
        FRONTEND / name
        for name in (
            "package.json",
            "package-lock.json",
            "index.html",
            "vite.config.ts",
            "src-tauri/tauri.conf.json",
            "src-tauri/Cargo.toml",
            "src-tauri/Cargo.lock",
        )
    ]
    for folder in ("src", "src-tauri/src", "src-tauri/capabilities"):
        sources.extend((FRONTEND / folder).rglob("*"))
    if EXE.exists() and EXE.stat().st_mtime >= max(
        (p.stat().st_mtime for p in sources if p.exists()), default=0
    ):
        return
    print("Building Yuki desktop...", flush=True)
    subprocess.run(["npm.cmd", "install", "--no-audit", "--no-fund"], cwd=FRONTEND, check=True)
    subprocess.run(
        ["npm.cmd", "run", "tauri", "build", "--", "--no-bundle"], cwd=FRONTEND, check=True
    )


def start() -> None:
    if desktop() is not None:
        print("Yuki desktop is already running.")
        return
    if not (ROOT / "config.yaml").is_file():
        raise SystemExit("Missing config.yaml. Copy config.example.yaml first.")
    build_if_needed()
    startup = subprocess.STARTUPINFO()
    startup.dwFlags = subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = subprocess.SW_HIDE
    with LOG.open("ab") as log:
        child = subprocess.Popen(
            [str(EXE), "--pet"],
            cwd=ROOT,
            env={
                **os.environ,
                "YUKI_WORKDIR": str(ROOT),
                "YUKI_PYTHON": sys.executable,
                "PYTHONIOENCODING": "utf-8",
                "PYTHONUNBUFFERED": "1",
            },
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NEW_CONSOLE,
            startupinfo=startup,
        )
    if window(psutil.Process(child.pid)) is None:
        raise SystemExit(f"Yuki exited during startup. See {LOG}")


def stop() -> None:
    process = desktop()
    if process is None:
        return
    hwnd = window(process)
    if hwnd is not None:
        win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
        process.wait(timeout=25)


if __name__ == "__main__":
    LOG.parent.mkdir(exist_ok=True)
    # Serialize double clicks, including the first build.
    with (LOG.parent / "desktop.lock").open("wb") as lock:
        msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        {"start": start, "stop": stop}[sys.argv[1]]()
