from yuki.config import Config
from yuki.health import HealthStatus
from yuki.perception.audio import AudioCapture
from yuki.perception.capture import FrameStrategy, SnapshotCapture, WgcCapture, make_frame_service
from yuki.perception.observation import StableContentObservation
from yuki.perception.scroll import ScrollHook, ScrollIdleDetector
from yuki.perception.system_monitor import ForegroundProbe, SystemMonitor
from yuki.perception.text import build_text_services
from yuki.perception.wake_word import WakeWordDetector
from yuki.process import ProcessAgent
from yuki.topics import Topics
from yuki.startup import Startup

DESKTOP_APP_NAME = "yuki-desktop"


class PerceptionAgent(ProcessAgent):
    name = "perception"

    def __init__(self, config: Config, *, bus=None, shutdown=None,
                 capture=None, monitor=None, audio=None, scroll_hook=None,
                 strategy=None, foreground_hwnd: int | None = None,
                 wake_word=None, startup: Startup | None = None) -> None:
        super().__init__(config, bus=bus, shutdown=shutdown)
        self._startup = startup
        self._capture = capture
        self._monitor = monitor
        self._audio = audio
        self._scroll_hook = scroll_hook
        self._strategy = strategy
        self._foreground_hwnd = foreground_hwnd
        self._wake_word = wake_word
        self._components: dict = {}

    def setup(self) -> None:
        idle = ScrollIdleDetector(idle_ms=300)
        strategy = self._strategy or FrameStrategy(idle=idle, require_idle=True)
        observation = StableContentObservation(self.bus, dwell_s=self.config.perception.dwell_s)
        probe = ForegroundProbe()

        gate_hwnd = 0
        capture = self._capture
        if capture is None:
            hwnd = self._foreground_hwnd
            if hwnd is None:
                foreground = probe.probe() or {}
                hwnd = (
                    0 if foreground.get("app") == DESKTOP_APP_NAME else foreground.get("hwnd", 0)
                )
            gate_hwnd = hwnd
            capture = SnapshotCapture(hwnd or 0, self.config.perception.dwell_s)
        elif isinstance(capture, WgcCapture):
            gate_hwnd = capture.window_hwnd

        desktop_focused = False

        def on_focus_changed(payload: dict) -> None:
            nonlocal desktop_focused
            # Keep the external capture target while composing a desktop analysis request.
            desktop_focused = payload.get("app") == DESKTOP_APP_NAME
            if desktop_focused:
                if isinstance(capture, SnapshotCapture):
                    capture.pause_sampling()
                return
            hwnd = payload.get("hwnd")
            if hwnd is not None and isinstance(capture, SnapshotCapture):
                config = self.config.perception
                apps = {name.lower().removesuffix(".exe") for name in config.dynamic_apps if name}
                interval = config.dynamic_interval_s if payload.get("app") in apps else None
                capture.update_window(hwnd, interval=interval, threshold=config.change_threshold)
            elif hwnd is not None and hasattr(capture, "update_window"):
                capture.update_window(hwnd)
            self.bus.publish(
                Topics.FOCUS_CHANGED,
                {**payload, "content_ready_deferred": True},
            )
            observation.on_focus_changed(payload)

        monitor = self._monitor or SystemMonitor(
            probe,
            on_change=on_focus_changed,
        )
        audio = self._audio or AudioCapture(self.bus)
        wake_word = self._wake_word
        if wake_word is None and self.config.wake_word.enabled:
            wake_word = WakeWordDetector(self.bus, self.config.wake_word)

        def on_scroll() -> None:
            if desktop_focused:
                return
            idle.on_scroll_activity()
            observation.on_scroll_activity()
            if isinstance(capture, SnapshotCapture):
                capture.schedule()

        scroll_hook = self._scroll_hook or ScrollHook(on_scroll=on_scroll)

        frame_store = make_frame_service(
            self.bus,
            capture,
            strategy,
            hwnd=gate_hwnd,
            on_frame_stored=observation.on_frame_stored,
        )
        text_chain = None
        if self.config.text.enabled:
            text_chain = build_text_services(
                self.bus,
                config=self.config.text,
                frame_store=frame_store,
                startup=self._startup,
            )

        self._components = {
            "capture": capture,
            "monitor": monitor,
            "audio": audio,
            "scroll_hook": scroll_hook,
            "observation": observation,
            "text": text_chain,
            "wake_word": wake_word,
        }
        monitor.start()
        if wake_word is not None:
            wake_word.start()
        audio.start()
        capture.start()
        scroll_hook.start()

    def teardown(self) -> None:
        for key in ("scroll_hook", "capture", "monitor", "audio", "wake_word", "observation", "text"):
            comp = self._components.get(key)
            if comp is not None:
                try:
                    stop = getattr(comp, "stop", None) or getattr(comp, "close", None)
                    if stop is not None:
                        stop()
                except Exception:
                    pass

    def health_components(self):
        return {
            "audio": self._health_audio,
            "capture": self._health_capture,
            "monitor": self._health_monitor,
            "scroll_hook": self._health_scroll,
            "text": self._health_text,
            "wake_word": self._health_wake_word,
        }

    def _health_audio(self) -> HealthStatus:
        stream = getattr(self._components.get("audio"), "_stream", None)
        return HealthStatus(stream is not None, {"stream_active": stream is not None})

    def _health_capture(self) -> HealthStatus:
        capture = self._components.get("capture")
        ok = capture is not None and capture.on_frame is not None
        return HealthStatus(ok, {"frame_registered": ok})

    def _health_monitor(self) -> HealthStatus:
        monitor = self._components.get("monitor")
        thread = getattr(monitor, "_thread", None)
        alive = thread is not None and thread.is_alive()
        return HealthStatus(alive, {"thread_alive": alive})

    def _health_scroll(self) -> HealthStatus:
        scroll = self._components.get("scroll_hook")
        return HealthStatus(scroll is not None, {"installed": scroll is not None})

    def _health_text(self) -> HealthStatus:
        chain = self._components.get("text")
        if chain is None:
            return HealthStatus(True, {"enabled": False})
        return HealthStatus(True, {"enabled": True, **chain.health()})

    def _health_wake_word(self) -> HealthStatus:
        detector = self._components.get("wake_word")
        if detector is None:
            return HealthStatus(True, {"enabled": False})
        health = detector.health() if hasattr(detector, "health") else {}
        failed = bool(health.get("failed"))
        return HealthStatus(not failed, {"enabled": True, **health})
