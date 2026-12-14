"""Per-worker reusable AppContainers, globally coordinated by durable lease journals."""
import atexit
import json
import logging
import os
import re
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from app.security.sandbox.resources import cancelled, pause, process_birth, scope
from app.execution.jobs import current_job

MAX_PROFILES = 4
MAX_COMMANDS = 8
PER_PROFILE = 4
IDLE = 600
_worker_id = uuid.uuid4().hex
_sweeper = None
_wake = threading.Event()


def _save(path, record):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _release(path, state, token):
    from .windows import _revoke
    if not re.fullmatch(r"[0-9a-f]{32}",token):
        raise ValueError("非法命令租约")
    entry = state["leases"][token]
    try:
        (path.parent / token).unlink(missing_ok=True)
    except PermissionError:
        # The native launcher still owns the non-shared handle.
        return False
    scratch = Path(entry["scratch"])
    if scratch.exists():
        _revoke(scratch, state["sid"])
    del state["leases"][token]
    state["idle"] = time.time()
    _save(path, state)
    return True


def sweep(launcher, close=None):
    """Called with the metadata lock. Never reclaim a live launcher's permissions."""
    from .windows import _journal_directory, _cleanup_journal
    profiles = []
    for path in sorted(_journal_directory().glob("RepoCoder.Run.*.json")):
        state = json.loads(path.read_text(encoding="utf-8"))
        if "owner" not in state:
            _cleanup_journal(path, launcher)
            continue
        dead = process_birth(state["pid"]) != state["birth"]
        if dead:
            for token in list(state["leases"]):
                _release(path, state, token)
        closing = close and state["owner"] == _worker_id and close in ("*", state["scope"])
        if not state["leases"] and (dead or closing or time.time()-state["idle"] >= IDLE):
            _cleanup_journal(path, launcher)
        else:
            profiles.append((path, state))
    return profiles


def close_scope(name="*"):
    from .windows import _sandbox_lock, _launcher_path
    with _sandbox_lock():
        sweep(_launcher_path(), name)


def _expire(launcher):
    from .windows import _sandbox_lock
    while not _wake.wait(30):
        try:
            with _sandbox_lock():
                sweep(launcher)
        except Exception:
            logging.exception("沙箱清理失败，将在下轮重试")


def _start_sweeper(launcher):
    global _sweeper
    if _sweeper is None:
        _sweeper = threading.Thread(target=_expire, args=(launcher,), daemon=True)
        _sweeper.start()
        atexit.register(close_scope)
        atexit.register(_wake.set)


def _create(launcher, name, permissions, readonly):
    from .windows import _journal_directory, _write_journal, _grant, _cleanup_journal, SandboxError
    profile = "RepoCoder.Run." + uuid.uuid4().hex
    path = _journal_directory() / (profile + ".json")
    _write_journal(path, profile, None, [])
    try:
        created = subprocess.run([str(launcher), "--create", profile], capture_output=True,
                                 text=True, encoding="utf-8", errors="replace", timeout=30, check=True)
        sid = created.stdout.strip()
        if not re.fullmatch(r"S-1-15-2-(?:\d+-){6}\d+", sid):
            raise SandboxError("非法沙箱身份")
        _write_journal(path, profile, sid, list(permissions))
        for target, access in permissions.items():
            _grant(Path(target), sid, access)
        state = dict(profile=profile, sid=sid, owner=_worker_id, pid=os.getpid(),
                     birth=process_birth(os.getpid()), scope=name, readonly=readonly,
                     paths=list(permissions), permissions=permissions, leases={}, idle=time.time())
        _save(path, state)
        return path, state
    except BaseException:
        _cleanup_journal(path, launcher)
        raise


def _admit(launcher, name, permissions, readonly, scratch, reusable):
    from .windows import _grant, _cleanup_journal
    profiles = sweep(launcher)
    if sum(len(state["leases"]) for _, state in profiles) >= MAX_COMMANDS:
        return
    for path, state in profiles:
        if (state["owner"] == _worker_id and state["scope"] == name
                and state["permissions"] == permissions and state["readonly"] == readonly):
            if len(state["leases"]) >= PER_PROFILE:
                return
            break
    else:
        if len(profiles) >= MAX_PROFILES:
            idle = [(s["idle"], p) for p, s in profiles if not s["leases"]]
            if not idle:
                return
            _cleanup_journal(min(idle)[1], launcher)
        path, state = _create(launcher, name, permissions, readonly)
    token = uuid.uuid4().hex
    state["leases"][token] = {"scratch": str(scratch)}
    _save(path, state)
    try:
        (path.parent/token).touch(exist_ok=False)
        _grant(scratch, state["sid"], "M")
    except BaseException:
        _release(path, state, token)
        raise
    if reusable:
        _start_sweeper(launcher)
    return path, state, token


@contextmanager
def acquire(launcher, permissions, scratch, readonly):
    from .windows import _sandbox_lock, _cleanup_journal
    name = scope.get()
    job = current_job.get()
    if job:
        name = job.scope
    reusable = bool(name)
    name = name or uuid.uuid4().hex
    permissions = {str(k): v for k, v in permissions.items()}
    deadline = time.monotonic() + (90 if readonly else 3600)
    # While a supervisor is queued, give it first use of newly released capacity.
    from .windows import _journal_directory
    directory = _journal_directory()
    ticket = None
    if name.startswith("supervisor-"):
        directory.mkdir(parents=True, exist_ok=True)
        ticket = directory / ("priority-" + uuid.uuid4().hex)
        ticket.touch()
    try:
        entry = _reserve(launcher,name,permissions,readonly,scratch,reusable,deadline,ticket,directory,job)
    finally:
        if ticket:
            ticket.unlink(missing_ok=True)
    path, state, token = entry
    try:
        cancelled()
        yield state["profile"], path.parent/token
    finally:
        with _sandbox_lock():
            state = json.loads(path.read_text(encoding="utf-8"))
            if _release(path, state, token) and not state["leases"] and not reusable:
                _cleanup_journal(path, launcher)


def _reserve(launcher,name,permissions,readonly,scratch,reusable,deadline,ticket,directory,job):
    from .windows import _sandbox_lock
    while True:
        cancelled()
        with _sandbox_lock():
            priority = False
            for item in directory.glob("priority-*"):
                try:
                    if time.time()-item.stat().st_mtime < 90:
                        priority = True
                    else:
                        item.unlink(missing_ok=True)
                except FileNotFoundError:
                    continue
            if ticket or not priority:
                entry = _admit(launcher, name, permissions, readonly, scratch, reusable)
                if entry:
                    return entry
        if job:
            job.wait_for_sandbox()
        pause(deadline)
