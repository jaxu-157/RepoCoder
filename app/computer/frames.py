"""Single-slot capture. Frames never accumulate behind a slow observer."""

from dataclasses import dataclass
from threading import Condition, Event, Thread
from time import perf_counter as monotonic, sleep


@dataclass(frozen=True)
class Sample:
    seq: int
    started: float
    image: object
    capture_ms: float


class Frames:
    def __init__(self, native, box, check):
        self.native, self.box, self.check = native, box, check
        self.changed = Condition()
        self.done = Event()
        self.latest = self.failure = None
        self.fps = 5
        self.idle = False
        self.expires = monotonic() + 60
        self.worker = Thread(target=self.run, daemon=True, name="desktop-capture")
        self.worker.start()

    def run(self):
        previous = self.native.user.SetThreadDpiAwarenessContext(-4)
        try:
            with self.native.source(self.box) as grab:
                seq = 0
                previous_hash = None
                still = 0
                due = monotonic()
                while not self.done.is_set() and monotonic() < self.expires:
                    self.check()
                    start = monotonic()
                    image = grab()
                    if self.idle:
                        fingerprint = image.resize((48, 32), resample=0).tobytes()
                        still = still + 1 if fingerprint == previous_hash else 0
                        previous_hash = fingerprint
                    self.check()
                    seq += 1
                    with self.changed:
                        self.latest = Sample(
                            seq, start, image, round(1000 * (monotonic() - start), 2)
                        )
                        self.changed.notify_all()
                        rate = self.fps
                        effective = 2 if self.idle and still >= 5 else rate
                        # Absolute deadlines remove accumulated sleep/processing jitter.
                        period = 1 / effective
                        due = max(due + period, start + period * .5)
                        if effective < 15:
                            self.changed.wait_for(
                                lambda rate=rate: self.done.is_set() or self.fps != rate,
                                timeout=max(0, due - monotonic()),
                            )
                            if rate != self.fps:
                                due = monotonic()
                            continue
                    # Python on Windows uses a high-resolution waitable timer for sleep.
                    while not self.done.is_set() and self.fps == rate:
                        remaining = due - monotonic()
                        if remaining <= 0:
                            break
                        sleep(min(remaining, .02))
        except Exception as exc:  # noqa: BLE001 - propagate worker failure to read()
            self.failure = exc
        finally:
            if previous:
                self.native.user.SetThreadDpiAwarenessContext(previous)
            self.done.set()
            with self.changed:
                self.changed.notify_all()

    def rate(self, fps, seconds, *, idle=False):
        with self.changed:
            self.fps = fps
            self.idle = idle
            self.expires = monotonic() + seconds
            self.changed.notify_all()

    def read(self, after=0, timeout=2):
        with self.changed:
            if not self.changed.wait_for(
                lambda: (
                    self.done.is_set() or (self.latest and self.latest.started > after)
                ),
                timeout,
            ):
                raise TimeoutError("等待新截图超时")
            if self.done.is_set():
                if self.failure:
                    raise self.failure
                raise RuntimeError("采集已结束，请重新观察")
            self.check()
            return self.latest

    def close(self):
        self.done.set()
        with self.changed:
            self.changed.notify_all()
        self.worker.join(2)
        if self.worker.is_alive():
            raise RuntimeError("截图线程未退出，停止本轮桌面操作")
        self.latest = None
