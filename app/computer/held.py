"""Latest direction wins. The release watchdog never depends on another frame."""
from threading import Condition, Thread
from time import perf_counter


class HeldKeys:
    def __init__(self, send, check, cancelled):
        self.send, self.check, self.cancelled = send, check, cancelled
        self.cv = Condition()
        self.keys = []
        self.deadline = 0
        self.closed = False
        self.failure = None
        self.thread = None

    def __enter__(self):
        return self

    def release(self):
        with self.cv:
            remaining = []
            for key in reversed(self.keys):
                try:
                    self.send(key, True)
                except Exception as exc:
                    remaining.append(key)
                    self.failure = exc
            self.keys = remaining[::-1]
            if self.failure:
                raise RuntimeError("实时按键释放失败，已停止") from self.failure

    def hold(self, codes, ms):
        with self.cv:
            if self.closed or self.cancelled():
                self.release()
                return False
            if not self.thread:
                self.thread = Thread(target=self.watch, daemon=True, name="desktop-key-release")
                self.thread.start()
            if self.keys != codes:
                self.release()
                try:
                    for key in codes:
                        self.check()
                        self.send(key)
                        self.keys.append(key)
                except BaseException:
                    self.release()
                    raise
            self.deadline = perf_counter() + ms / 1000
            self.cv.notify_all()
            return True

    def watch(self):
        with self.cv:
            while not self.closed:
                if not self.keys:
                    self.cv.wait()
                    continue
                remaining = self.deadline - perf_counter()
                if remaining > 0 and not self.cancelled():
                    self.cv.wait(min(remaining, .008))
                else:
                    try:
                        self.release()
                    except RuntimeError:
                        self.closed = True

    def __exit__(self, *args):
        try:
            with self.cv:
                self.closed = True
                self.cv.notify_all()
                self.release()
        finally:
            if self.thread:
                self.thread.join()
