import subprocess

import pytest

from yuki.bus import BusError, BusTimeoutError
from yuki.supervisor import Supervisor


class FakeProc:
    def __init__(self, exit_code=None):
        self._exit_code = exit_code
        self.spawn_count = 0

    def poll(self):
        return self._exit_code


def _fake_factory(procs):
    index = {"n": 0}

    def factory(cmd, env=None, creationflags=None):
        if cmd[0] == "dead":
            p = procs["dead"]
            p.spawn_count += 1
            return p
        if cmd[0] == "ok":
            p = procs["ok"]
            p.spawn_count += 1
            return p
        raise AssertionError(cmd)

    return factory


def test_supervisor_restarts_dead_process():
    dead = FakeProc(exit_code=1)
    ok = FakeProc(exit_code=None)
    sup = Supervisor(
        [("dead", ["dead"]), ("ok", ["ok"])],
        popen_factory=_fake_factory({"dead": dead, "ok": ok}),
        restart_base_delay=0.0,
        bus_host="dead",
    )
    restarted = sup.tick()
    assert restarted == ["dead"]
    assert dead.spawn_count == 2  # 初始 1 次 + 重启 1 次
    assert ok.spawn_count == 1


def test_supervisor_gives_up_after_max_restarts():
    dead = FakeProc(exit_code=1)
    clock = {"now": 0.0}
    sup = Supervisor(
        [("dead", ["dead"])],
        popen_factory=_fake_factory({"dead": dead, "ok": None}),
        restart_base_delay=0.0,
        bus_host="dead",
        clock=lambda: clock["now"],
        sleep=lambda s: None,
        restart_window=100,
        restart_max_per_window=2,
    )
    for _ in range(10):
        clock["now"] += 1
        sup.tick()
    assert dead.spawn_count == 3  # 初始 + 窗口内 2 次重启后限流停止


class FakeProcWithState:
    def __init__(self, exit_code=None):
        self._exit_code = exit_code
        self.terminated = 0
        self.killed = 0
        self.waited = 0

    def poll(self):
        return self._exit_code

    def terminate(self):
        self.terminated += 1
        self._exit_code = 0

    def kill(self):
        self.killed += 1

    def wait(self, timeout=None):
        self.waited += 1
        self._exit_code = 0
        return 0


def test_supervisor_stops_started_children_if_next_spawn_fails():
    child = FakeProcWithState()

    def spawn(cmd, **kwargs):
        if cmd == ["model_worker"]:
            raise OSError("cannot spawn model_worker")
        return child

    with pytest.raises(OSError, match="cannot spawn model_worker"):
        Supervisor(
            [("yuki", ["yuki"]), ("model_worker", ["model_worker"])],
            popen_factory=spawn,
            sleep=lambda _: None,
        )

    assert child.terminated == 1


def test_terminate_children_terminates_alive():
    child = FakeProcWithState(exit_code=None)
    sup = Supervisor(
        [("cognition", ["python", "-m", "yuki.cognition"])],
        popen_factory=lambda cmd, env=None, creationflags=None: child,
        restart_delay=0.0,
        sleep=lambda s: None,
    )
    sup.terminate_children(timeout=1.0)
    assert child.terminated >= 1


def test_send_break_to_children_only_signals_alive_windows_children(monkeypatch):
    import yuki.supervisor as supervisor_module

    alive = FakeProcWithState(exit_code=None)
    alive.pid = 101
    exited = FakeProcWithState(exit_code=0)
    exited.pid = 202
    procs = {"alive": alive, "exited": exited}
    signals = []

    def factory(cmd, env=None, creationflags=None):
        return procs[cmd[0]]

    monkeypatch.setattr(supervisor_module.os, "name", "nt")
    monkeypatch.setattr(supervisor_module.signal, "CTRL_BREAK_EVENT", 21, raising=False)
    monkeypatch.setattr(
        supervisor_module.os,
        "kill",
        lambda pid, sig: signals.append((pid, sig)),
    )

    sup = Supervisor(
        [("alive", ["alive"]), ("exited", ["exited"])],
        popen_factory=factory,
        restart_delay=0.0,
        sleep=lambda s: None,
    )

    sup.send_break_to_children()

    assert signals == [(101, 21)]


def test_terminate_children_kills_on_timeout(monkeypatch):
    class HungryProc:
        def poll(self):
            return None

        def terminate(self):
            pass

        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired("cognition", 1)

        def kill(self):
            self.killed = True

    hungry = HungryProc()
    hungry.killed = False
    sup = Supervisor(
        [("cognition", ["python", "-m", "yuki.cognition"])],
        popen_factory=lambda cmd, env=None, creationflags=None: hungry,
        restart_delay=0.0,
        sleep=lambda s: None,
    )
    sup.terminate_children(timeout=0.01)
    assert hungry.killed is True


def test_stop_proc_waits_for_graceful_exit_before_terminate():
    class GracefulExitProc:
        def __init__(self):
            self.polls = 0
            self.terminated = 0
            self.killed = 0

        def poll(self):
            self.polls += 1
            return 0 if self.polls >= 10 else None

        def terminate(self):
            self.terminated += 1

        def kill(self):
            self.killed += 1

        def wait(self, timeout=None):
            return 0

    graceful = GracefulExitProc()
    sup = Supervisor(
        [("cognition", ["python", "-m", "yuki.cognition"])],
        popen_factory=lambda cmd, env=None, creationflags=None: graceful,
        restart_delay=0.0,
        sleep=lambda s: None,
    )
    sup.terminate_children()
    assert graceful.terminated == 0
    assert graceful.killed == 0


def test_backoff_increases_with_attempts():
    class P:
        def __init__(self):
            self._alive = False

        def poll(self):
            return 1 if not self._alive else None

    procs = {}
    created = []

    def factory(cmd, env=None, creationflags=None):
        p = P()
        procs[cmd[0]] = p
        created.append(cmd[0])
        return p

    clock = {"now": 100.0}

    def fake_clock():
        return clock["now"]

    sup = Supervisor(
        [("a", ["a"])],
        popen_factory=factory,
        restart_delay=1.0,
        env=None,
        clock=fake_clock,
        sleep=lambda s: None,
        restart_window=600,
        restart_max_per_window=5,
        bus_host="a",
    )
    clock["now"] = 101.0
    sup.tick()
    clock["now"] = 102.0
    sup.tick()
    assert created == ["a", "a", "a"]


def test_window_limit_stops_restarting():
    class DeadProc:
        def poll(self):
            return 1

    created = []

    def factory(cmd, env=None, creationflags=None):
        created.append(cmd[0])
        return DeadProc()

    clock = {"now": 0.0}

    def fake_clock():
        return clock["now"]

    sup = Supervisor(
        [("a", ["a"])],
        popen_factory=factory,
        restart_delay=0.0,
        env=None,
        clock=fake_clock,
        sleep=lambda s: None,
        restart_window=100,
        restart_max_per_window=2,
        bus_host="a",
    )
    for _ in range(5):
        clock["now"] += 1
        sup.tick()
    assert created == ["a", "a", "a"]  # 初始 + 2 次重启后窗口限流停止


def test_health_probe_failure_counts_as_restart():
    created = []
    poll_results = {"a": None}

    class Proc:
        def __init__(self):
            self.terminated = 0

        def poll(self):
            return poll_results["a"]

        def terminate(self):
            self.terminated += 1

        def wait(self, timeout=None):
            return 0

        def kill(self):
            pass

    procs = []

    def factory(cmd, env=None, creationflags=None):
        p = Proc()
        procs.append(p)
        created.append(cmd[0])
        return p

    class ProbeBus:
        def request(self, service, payload, timeout_ms=2000):
            if service == "health/a":
                raise BusTimeoutError("no heartbeat")

    sup = Supervisor(
        [("a", ["a"])],
        popen_factory=factory,
        restart_delay=0.0,
        env=None,
        clock=lambda: 0.0,
        sleep=lambda s: None,
        bus_host="a",
        startup_grace_s=-1.0,
    )
    sup.tick(bus=ProbeBus(), health_timeout_ms=200)
    assert created == ["a", "a"]  # 初始 + 探活失败重启
    assert procs[0].terminated == 1  # 重启前终止旧存活进程，不留孤儿


def test_probe_restart_terminates_live_child():
    procs = []

    class LiveProc:
        def __init__(self):
            self.terminated = 0

        def poll(self):
            return None

        def terminate(self):
            self.terminated += 1

        def wait(self, timeout=None):
            return 0

        def kill(self):
            pass

    class ProbeBus:
        def request(self, service, payload, timeout_ms=2000):
            raise BusTimeoutError("no heartbeat")

    def factory(cmd, env=None, creationflags=None):
        p = LiveProc()
        procs.append(p)
        return p

    sup = Supervisor(
        [("a", ["a"])],
        popen_factory=factory,
        restart_delay=0.0,
        env=None,
        clock=lambda: 0.0,
        sleep=lambda s: None,
        bus_host="a",
        startup_grace_s=-1.0,
    )
    sup.tick(bus=ProbeBus(), health_timeout_ms=200)
    assert len(procs) == 2  # 初始 + 探活失败重启
    assert procs[0].terminated == 1  # 旧存活进程被终止，不留孤儿


def test_probe_skipped_when_bus_host_down():
    created = []
    probes = []

    class Proc:
        def __init__(self, name):
            self.name = name
            self.terminated = 0

        def poll(self):
            return 1 if self.name == "yuki" else None

        def terminate(self):
            self.terminated += 1

    class ProbeBus:
        def request(self, service, payload, timeout_ms=2000):
            probes.append(service)
            raise BusTimeoutError("no heartbeat")

    def factory(cmd, env=None, creationflags=None):
        p = Proc(cmd[0])
        created.append(p)
        return p

    sup = Supervisor(
        [("yuki", ["yuki"]), ("model_worker", ["model_worker"])],
        popen_factory=factory,
        restart_delay=0.0,
        env=None,
        clock=lambda: 0.0,
        sleep=lambda s: None,
        bus_host="yuki",
    )
    sup.tick(bus=ProbeBus(), health_timeout_ms=200)
    assert probes == []  # bus host 未存活时跳过所有探活
    assert created[1].terminated == 0  # model_worker 未被误重启


def test_probe_service_not_found_does_not_restart():
    procs = []

    class Proc:
        def __init__(self):
            self.terminated = 0

        def poll(self):
            return None

        def terminate(self):
            self.terminated += 1

    class ProbeBus:
        def request(self, service, payload, timeout_ms=2000):
            raise BusError("service not found")

    def factory(cmd, env=None, creationflags=None):
        p = Proc()
        procs.append(p)
        return p

    sup = Supervisor(
        [("a", ["a"])],
        popen_factory=factory,
        restart_delay=0.0,
        env=None,
        clock=lambda: 0.0,
        sleep=lambda s: None,
        bus_host="a",
    )
    sup.tick(bus=ProbeBus(), health_timeout_ms=200)
    assert len(procs) == 1  # 服务未注册属瞬时状态，不重启
    assert procs[0].terminated == 0

def test_unhealthy_health_result_restarts_process():
    created = []

    class Proc:
        def __init__(self):
            self.terminated = 0

        def poll(self):
            return None

        def terminate(self):
            self.terminated += 1

        def wait(self, timeout=None):
            return 0

        def kill(self):
            pass

    def factory(cmd, env=None, creationflags=None):
        p = Proc()
        created.append(p)
        return p

    class ProbeBus:
        def request(self, service, payload, timeout_ms=2000):
            return {"healthy": False, "process": service.removeprefix("health/")}

    sup = Supervisor(
        [("a", ["a"])],
        popen_factory=factory,
        restart_delay=0.0,
        env=None,
        clock=lambda: 0.0,
        sleep=lambda s: None,
        bus_host="a",
    )
    restarted = sup.tick(bus=ProbeBus(), health_timeout_ms=200)
    assert restarted == ["a"]
    assert len(created) == 2
    assert created[0].terminated == 1

def test_async_restart_schedules_then_spawns_at_due_time():
    class Proc:
        def __init__(self):
            self.alive = False

        def poll(self):
            return None if self.alive else 1

    created = []

    def factory(cmd, env=None, creationflags=None):
        p = Proc()
        p.alive = True
        created.append(p)
        return p

    clock = {"now": 0.0}

    sup = Supervisor(
        [("a", ["a"])],
        popen_factory=factory,
        restart_base_delay=5.0,
        clock=lambda: clock["now"],
        sleep=lambda s: None,
        async_restarts=True,
        bus_host="a",
    )
    created[0].alive = False
    assert sup.tick() == []
    clock["now"] = 4.0
    assert sup.tick() == []
    clock["now"] = 5.0
    assert sup.tick() == ["a"]
    assert len(created) == 2


def test_async_restart_gives_up_once_without_thrashing():
    created = []
    critical_logs = []

    from yuki.supervisor import logger as slog

    orig_critical = slog.critical
    slog.critical = lambda *a, **k: (critical_logs.append(a), orig_critical(*a, **k))

    class DeadProc:
        def poll(self):
            return 1

    def factory(cmd, env=None, creationflags=None):
        created.append(DeadProc())
        return created[-1]

    clock = {"now": 0.0}

    sup = Supervisor(
        [("a", ["a"])],
        popen_factory=factory,
        restart_base_delay=1.0,
        clock=lambda: clock["now"],
        sleep=lambda s: None,
        restart_window=100,
        restart_max_per_window=2,
        async_restarts=True,
        bus_host="a",
    )
    try:
        for _ in range(15):
            clock["now"] += 1
            sup.tick()
    finally:
        slog.critical = orig_critical
    assert len(created) == 3  # 初始 + 窗口内 2 次重启后放弃，不再反复调度
    assert len(critical_logs) == 1  # "giving up" 只记一次，不刷屏


class _TopologyProc:
    def __init__(self, name, alive=True):
        self.name = name
        self.alive = alive
        self.terminated = 0

    def poll(self):
        return None if self.alive else 1

    def terminate(self):
        self.terminated += 1
        self.alive = False

    def wait(self, timeout=None):
        self.alive = False
        return 0

    def kill(self):
        self.alive = False


def _topology_supervisor(*, initial_alive=None):
    clock = {"now": 0.0}
    created = {"yuki": [], "model_worker": []}
    initial_alive = initial_alive or {}

    def factory(cmd, env=None, creationflags=None):
        name = cmd[0]
        alive = initial_alive.get(name, True) if not created[name] else True
        proc = _TopologyProc(name, alive=alive)
        created[name].append(proc)
        return proc

    supervisor = Supervisor(
        [("yuki", ["yuki"]), ("model_worker", ["model_worker"])],
        popen_factory=factory,
        restart_base_delay=0.0,
        clock=lambda: clock["now"],
        sleep=lambda _: None,
        startup_grace_s=10.0,
        bus_host="yuki",
        bus_recovery_grace_s=20.0,
    )
    return supervisor, clock, created


def test_bus_host_exit_does_not_probe_or_restart_model_worker():
    probes = []

    class Bus:
        def request(self, service, payload, timeout_ms=2000):
            probes.append(service)
            raise AssertionError("bus must not be probed while its host is restarting")

    supervisor, clock, created = _topology_supervisor(initial_alive={"yuki": False})
    clock["now"] = 30.0

    assert supervisor.tick(bus=Bus()) == ["yuki"]
    assert probes == []
    assert len(created["yuki"]) == 2
    assert len(created["model_worker"]) == 1


def test_bus_recovery_grace_tolerates_temporarily_missing_health_services():
    class Bus:
        def request(self, service, payload, timeout_ms=2000):
            if service == "health/bus_server":
                return {"healthy": True}
            raise BusError("service not found")

    supervisor, clock, created = _topology_supervisor()
    clock["now"] = 30.0

    assert supervisor.tick(bus=Bus()) == []
    assert len(created["yuki"]) == 1
    assert len(created["model_worker"]) == 1


def test_model_worker_unhealthy_restarts_only_model_worker():
    probes = []

    class Bus:
        def request(self, service, payload, timeout_ms=2000):
            probes.append(service)
            return {"healthy": service != "health/model_worker"}

    supervisor, clock, created = _topology_supervisor()
    clock["now"] = 30.0

    assert supervisor.tick(bus=Bus()) == ["model_worker"]
    assert probes == ["health/bus_server", "health/yuki", "health/model_worker"]
    assert len(created["yuki"]) == 1
    assert len(created["model_worker"]) == 2


def test_yuki_unhealthy_restarts_bus_host_without_probing_model_worker():
    probes = []

    class Bus:
        def request(self, service, payload, timeout_ms=2000):
            probes.append(service)
            return {"healthy": service != "health/yuki"}

    supervisor, clock, created = _topology_supervisor()
    clock["now"] = 30.0

    assert supervisor.tick(bus=Bus()) == ["yuki"]
    assert probes == ["health/bus_server", "health/yuki"]
    assert len(created["yuki"]) == 2
    assert len(created["model_worker"]) == 1


def test_bus_hub_unhealthy_restarts_yuki_even_during_startup_grace():
    probes = []

    class Bus:
        def request(self, service, payload, timeout_ms=2000):
            probes.append(service)
            return {"healthy": False}

    supervisor, clock, created = _topology_supervisor()
    clock["now"] = 1.0

    assert supervisor.tick(bus=Bus()) == ["yuki"]
    assert probes == ["health/bus_server"]
    assert len(created["yuki"]) == 2
    assert len(created["model_worker"]) == 1
