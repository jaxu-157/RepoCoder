"""One owned foreground controller. Events are bounded; policy updates coalesce."""

from collections import deque
from secrets import token_hex
from threading import Condition, Thread, current_thread
from time import perf_counter


class Background:
    def __init__(self):
        self.cv = Condition()
        self.thread = None
        self.events = deque(maxlen=32)
        self.seq = 0
        self.id = None
        self.state = "idle"
        self.result = None
        self.update = None
        self.running_kind = None

    def active(self):
        return self.thread is not None and self.thread.is_alive()

    def owner(self):
        return self.thread is current_thread()

    def emit(self, kind, **data):
        with self.cv:
            self.seq += 1
            self.events.append(dict(seq=self.seq, kind=kind, **data))
            self.cv.notify_all()

    def feedback(self):
        """Only host-generated labels and counters, never page or screenshot text."""
        with self.cv:
            if not self.id:
                return ""
            latest = self.events[-1] if self.events else {}
            return (f"控制器 {self.id} · {self.state} · {latest.get('kind','')} "
                    f"#{self.seq}" + (f" · {latest['seen']} 帧" if "seen" in latest else ""))

    def snapshot(self, after=0):
        with self.cv:
            return {
                "job": self.id,
                "status": self.state,
                "cursor": self.seq,
                "events": [e for e in self.events if e["seq"] > after][-8:],
                "result": self.result,
            }

    def run(self, fn, kwargs):
        try:
            result = fn(**kwargs)
            with self.cv:
                self.result = result
                self.state = "stopped" if self.state == "stopping" else "done"
        except Exception as exc:  # noqa: BLE001 - worker boundary
            with self.cv:
                self.state = "stopped" if self.state == "stopping" else "failed"
                self.result = {"error": str(exc)[:350]}
        finally:
            self.emit(self.state)

    def start(self, fn, **kwargs):
        with self.cv:
            if self.active():
                raise RuntimeError("已有后台控制器")
            self.id = token_hex(6)
            self.events.clear()
            self.result = self.update = None
            self.state = "running"
            self.running_kind = fn.__name__
            self.thread = Thread(
                target=self.run,
                args=(fn, kwargs),
                daemon=True,
                name="desktop-background",
            )
            self.thread.start()
            self.emit("started")
            return self.snapshot()

    def command(self, job, op, after, timeout, policy, significant_only=False):
        with self.cv:
            if job != self.id or not job:
                raise ValueError("请使用本轮有效 job")
            if op == "wait":
                self.cv.wait_for(
                    lambda: (
                        self.state in ("failed", "done", "stopped")
                        or any(e["seq"] > after and (not significant_only or e["kind"] != "tracking")
                               for e in self.events)
                    ),
                    timeout,
                )
            elif op != "status":
                if self.state not in ("running", "paused"):
                    return self.snapshot(after)
                if op == "update":
                    if policy is None or self.running_kind != "react":
                        raise ValueError("仅跟踪任务支持更新 policy")
                    self.update = policy
                else:
                    self.state = {
                        "stop": "stopping",
                        "pause": "paused",
                        "resume": "running",
                    }[op]
                self.emit(op + "_requested")
            return self.snapshot(after)

    def tick(self, stop, deadline):
        if not self.owner():
            return True, None
        with self.cv:
            if self.state == "paused":
                self.emit("paused")
            while (
                self.state == "paused"
                and not stop.is_set()
                and perf_counter() < deadline
            ):
                self.cv.wait(0.05)
            pending, self.update = self.update, None
            return (
                self.state == "running"
                and not stop.is_set()
                and perf_counter() < deadline,
                pending,
            )

    def close(self):
        with self.cv:
            if self.active():
                self.state = "stopping"
                self.cv.notify_all()
        if self.thread:
            self.thread.join(2)
