"""Controller process with bounded responses; only numeric features cross stdin."""

import json
import os
import subprocess
import sys
from pathlib import Path
from queue import Empty, Queue
from threading import Thread


class Decisions:
    def __init__(self, source):
        self.responses = Queue()
        self.process = subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-S",
                "-u",
                str(Path(__file__).with_name("decision_worker.py")),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ},
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.reader = Thread(target=self.read, daemon=True)
        self.reader.start()
        try:
            self.ask({"source": source}, 3)
        except Exception:
            self.close()
            raise

    def read(self):
        for line in self.process.stdout:
            self.responses.put(line)
        self.responses.put(None)

    def ask(self, data, timeout=0.25):
        self.process.stdin.write(json.dumps(data).encode() + b"\n")
        self.process.stdin.flush()
        try:
            raw = self.responses.get(timeout=timeout)
        except Empty:
            raise TimeoutError("控制程序响应超时") from None
        if not raw:
            raise RuntimeError("控制程序退出")
        result = json.loads(raw)
        if "error" in result:
            raise ValueError(result["error"])
        return result

    def close(self):
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait(timeout=2)
        self.reader.join(1)
        self.process.stdin.close()
        self.process.stdout.close()
