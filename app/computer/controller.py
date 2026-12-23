"""One foreground desktop lease per agent run. No unbounded key holds."""

import secrets
import sqlite3
import threading
from contextlib import ExitStack, contextmanager
from time import perf_counter as monotonic
from typing import Literal

from pydantic import BaseModel, Field

from app.computer import apps, controls, grounding, vision, targets, readback
from app.computer import windows as native
from app.computer.background import Background
from app.computer.decisions import Decisions
from app.computer.frames import Frames
from app.computer.held import HeldKeys
from app.computer.stages import Entry, compile_fields
from app.computer.history import Journal
from app.computer.session import Channel
from app.computer.tracking import Box, Controller, Policy, Target, difference, validate_box
from app.persistence.storage import trusted_data_dir
from app.computer.actions import ActionMixin
from app.computer.observation import ObservationMixin
from app.computer.realtime import RealtimeMixin
from app.security.sandbox.resources import resource


class Expect(BaseModel):
    kind: Literal["text", "control", "changed", "stable", "pixel"]
    value: str = Field("", max_length=140)
    region: Box | None = None
    rgb: tuple[int, int, int] | None = None
    point: tuple[int, int] | None = None
    tolerance: int = Field(15, ge=0, le=100)
    timeout_ms: int = Field(3000, ge=100, le=15000)
    threshold: float = Field(0.02, gt=0, le=1)


class Action(BaseModel):
    kind: Literal[
        "move",
        "relative",
        "click",
        "double_click",
        "drag",
        "scroll",
        "keys",
        "text",
        "wait",
    ]
    x: int | None = None
    y: int | None = None
    end_x: int | None = None
    end_y: int | None = None
    button: Literal["left", "right", "middle"] = "left"
    ticks: int = Field(0, ge=-30, le=30,description="滚轮格数，负值向下，正值向上，显式 direction 优先")
    direction: Literal["up","down"] | None = None
    keys: list[str] = Field(default_factory=list, max_length=6)
    text: str = Field("", max_length=1500)
    ms: int = Field(40, ge=0, le=5000)
    ref: str | None = None
    name: str | None = Field(None, min_length=1, max_length=140)
    role: str = ""
    element_id: int | None = None
    skip_if_met: bool = False
    expect: Expect | None = None


    def wheel_ticks(self):
        if self.direction:
            return (-1 if self.direction=="down" else 1) * (abs(self.ticks) or 1)
        return self.ticks


class Rule(BaseModel):
    x: int
    y: int
    rgb: tuple[int, int, int]
    tolerance: int = Field(15, ge=0, le=255)
    keys: list[str] = Field(default_factory=list, max_length=4)
    hold_ms: int = Field(25, ge=1, le=300)
    stop: bool = False


class Desktop(ObservationMixin, ActionMixin, RealtimeMixin):
    HEARTBEAT_WARN = 1.0
    HEARTBEAT_STOP = 5.0
    USER_TAKEOVER_CAUSES = frozenset({
        "pointer_move", "pointer_button_or_wheel", "keyboard",
        "escape", "double_escape", "ctrl_alt_f12", "focus_changed",
    })

    def __init__(self, task_id=None, root=None):
        from .skills import Learning
        from .resources import Resources
        self.resources = Resources()
        self.learning = Learning()
        self.docs_online = False
        self.identity = None
        self.menus = []
        self.task_id = task_id
        self.routing = threading.Lock()
        self.child_cancel = threading.Event()
        self.delegate = None
        self.run_id = self.parent_run = None
        self.observed = False
        self.pending_readback = False
        self.uia = controls.Worker()
        self.ocr = controls.Worker(vision.__file__)
        self._ocr_cache = {}
        self.journal = Journal(root, task_id)
        self.ground = grounding.Grounding()
        self.vision = vision.Session()
        self.jobs = Background()
        self.elements = []
        self.windows = {}
        self.recording = []
        self.decisions = None
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.lease = ExitStack()
        self.thread = None
        self.frame = None
        self.stream = None
        self.baseline = None
        self.nodes = []
        self.ready = threading.Event()
        self.reason = "桌面控制已停止"
        self.paused = threading.Event()
        self.pause_since = 0
        self.transition = threading.Lock()
        self.channel = Channel(task_id, self.journal.session) if task_id else None
        self.cause = ""
        self.exit_reason = ""
        self.workbench_hwnd = 0
        self.indicator = None
        self._used_desktop = False
        self.needs_observation = False
        self.phase = "not_sent"
        self.intent = None
        self.monitor_tick = None
        self.monitor_gaps = 0
        self.longest_gap = 0.0
        self.task_thread = None

    def transfer(self, agent_id):
        """One run, one monitor and one input lease, including across delegation."""
        with self.routing:
            if agent_id is not None:
                self.guard_control()
                if self.delegate is not None or self.jobs.active() or self.pending_readback or self.needs_observation:
                    raise RuntimeError("桌面已委派、正在执行或尚未回读，请先完成当前操作")
            elif self.jobs.active():
                self.jobs.close()
                if self.jobs.active():
                    self.interrupt("controller_not_stopped", hard=True)
                    raise RuntimeError("后台控制器未退出")
            with self.lock:
                self.discard()
                self.recording.clear()
                self.initial = None
                self.learning.current = self.learning.pending = None
                self.learning.seen.clear()
                self.windows.clear()
                self.resources.pending.clear()
                self.ground.views.clear()
                self.jobs = Background()
                self.observed = False
                with self.transition:
                    self.delegate = agent_id
                    self.child_cancel.clear()
                self.journal.event("owner", agent_id=agent_id)
            if agent_id is None:
                if self.indicator:
                    self.indicator.update("hidden")
                if self.channel and self.task_thread and not self.cause:
                    try:
                        self.channel.sync("closed", "delegate_done")
                    except Exception:
                        pass
                self._return_to_workbench("delegate_done")
            elif self.indicator:
                self.indicator.update("paused" if self.paused.is_set() else "running")

    def discard(self):
        if self.decisions:
            self.decisions.close()
            self.decisions = None
        self.elements = []
        self.frame = self.baseline = None
        self.nodes = []
        if self.stream:
            self.stream.close()
            self.stream = None

    def _capture_workbench(self):
        if self.workbench_hwnd:
            return self.workbench_hwnd
        try:
            fg = native.foreground()
            if fg and "repocoder 工作台" in (native.title(fg) or "").lower():
                self.workbench_hwnd = int(fg)
                return self.workbench_hwnd
            finder = getattr(native, "find_workbench", None)
            if callable(finder):
                found = finder()
                if found:
                    self.workbench_hwnd = int(found)
        except Exception:
            pass
        return self.workbench_hwnd

    def _start_indicator(self):
        if self.indicator is not None:
            self.indicator.start("paused" if self.paused.is_set() else "running")
            return
        if not getattr(native.physical_input, "__module__", "").startswith("app.computer."):
            return
        try:
            from .indicator import Indicator
            ind = Indicator()
            if ind.start("paused" if self.paused.is_set() else "running"):
                self.indicator = ind
        except Exception:
            pass

    def _activate_workbench_tab(self, hwnd):
        try:
            current_title = (native.title(hwnd) or "").lower()
            if "repocoder 工作台" in current_title:
                return True
            box = native.bounds(hwnd)
            nodes = controls.inspect(hwnd, box, timeout=2, worker=self.uia)
            for node in nodes or ():
                if node.get("role") != "TabItemControl":
                    continue
                if "repocoder 工作台" not in (node.get("name") or "").lower():
                    continue
                if node.get("selected"):
                    return True
                tb = node.get("box")
                if tb and len(tb) == 4:
                    cx = box[0] + (tb[0] + tb[2]) // 2
                    cy = box[1] + (tb[1] + tb[3]) // 2
                    native.move(cx, cy)
                    native.mouse(2)
                    native.mouse(4)
                    return True
        except Exception:
            pass
        return False

    def _return_to_workbench(self, reason=""):
        if not self._used_desktop:
            return False
        if self.cause in self.USER_TAKEOVER_CAUSES:
            return False
        hwnd = self.workbench_hwnd or self._capture_workbench()
        if not hwnd:
            return False
        try:
            native.focus(hwnd, "focus")
            tab_switched = self._activate_workbench_tab(hwnd)
            self.journal.event(
                "workbench_return",
                hwnd=hwnd,
                tab_switched=tab_switched,
                reason=reason or self.cause or self.exit_reason or "completed",
            )
            return True
        except Exception:
            return False

    def close(self, reason=None):
        if reason and not self.exit_reason:
            self.exit_reason = str(reason)
        self.stop.set()
        self.jobs.close()
        if self.thread:
            self.thread.join(1)
        if self.task_thread:
            self.task_thread.join(2)
        final_reason = self.cause or self.exit_reason or "completed"
        is_error_stop = bool(self.cause) or str(self.exit_reason).startswith("run_error")
        with self.lock:
            try:
                if self.indicator:
                    try:
                        self.indicator.close()
                    except Exception:
                        pass
                    self.indicator = None
                self._return_to_workbench(final_reason)
                self.discard()
            finally:
                self.lease.close()
                self.uia.close()
                self.ocr.close()
                self.vision.close()
                self.recording.clear()
                self.initial=None
                self.ground.views.clear()
        if self.task_thread:
            try:
                self.channel.sync("stopped" if is_error_stop else "closed", final_reason)
            except Exception:
                pass
        if self.thread:
            self.journal.event("control_end", monitor_gaps=self.monitor_gaps, longest_gap_ms=round(self.longest_gap*1000),
                               uia_starts=self.uia.starts, cache_hits=self.uia.hits, cause=final_reason,
                               own_events=getattr(self.intent, "own_events", 0),
                               jitter=getattr(self.intent, "jitter", 0))

    def interrupt(self, cause, *, hard=False):
        with self.transition:
            if self.stop.is_set() or (self.paused.is_set() and not hard):
                return
            self.cause = cause
            if hard or not self.task_id:
                self.reason = f"桌面接管或停止（{cause}），本轮不再发送输入。"
                self.stop.set()
            else:
                self.reason = f"用户接管，桌面已暂停（{cause}），继续前须重新观察。"
                self.pause_since = monotonic()
                self.paused.set()

    def resume(self):
        # Never unblock an interrupted action or reuse its capture stream.
        if self.jobs.active() or not self.lock.acquire(False):
            return False
        try:
            self.discard()
            self.ground.views.clear()
            with self.transition:
                if self.stop.is_set() or not self.paused.is_set():
                    return False
                self.needs_observation = True
                self.cause = ""
                self.reason = "桌面控制已停止"
                self.paused.clear()
                return True
        finally:
            self.lock.release()

    def task_monitor(self):
        from app.persistence.coordination import stop_requested

        # No database work on the input thread.
        pending_resume = False
        previous = None
        try:
            while not self.stop.wait(.10):
                self.heartbeat_age()
                aid = self.delegate
                if aid:
                    from app.persistence.coordination import rows
                    active = rows("SELECT stop_requested FROM agents WHERE id=?", aid)
                    if not active or active[0]["stop_requested"]:
                        with self.transition:
                            if self.delegate == aid:
                                self.child_cancel.set()
                if stop_requested(self.task_id):
                    self.interrupt("task_stop", hard=True)
                    break
                state = "paused" if self.paused.is_set() else "running"
                if previous != state:
                    self.journal.event("control", state=state, cause=self.cause)
                    if self.indicator:
                        self.indicator.update(state)
                    previous = state
                self.channel.agent = self.delegate
                self.channel.feedback = self.jobs.feedback()
                command = self.channel.sync(state, self.cause)
                if command == "stop":
                    self.interrupt("gui_stop", hard=True)
                elif command == "pause":
                    self.interrupt("gui_pause")
                elif command == "resume" and self.paused.is_set():
                    pending_resume = True
                if self.paused.is_set():
                    if monotonic()-self.pause_since > 120:
                        self.interrupt("pause_timeout", hard=True)
                    elif pending_resume and self.resume():
                        pending_resume = False
        except Exception:
            self.interrupt("control_channel_error", hard=True)
        finally:
            if self.cause:
                try:
                    self.channel.sync("stopped", self.cause)
                except Exception:
                    # No further input is permitted, even if the GUI is offline.
                    self.stop.set()

    def monitor(self):
        try:
            with native.physical_input() as active:
                from app.computer.takeover import Intent
                if isinstance(getattr(active, "intent", None), Intent):
                    self.intent = active.intent
                self.monitor_tick = monotonic()
                self.ready.set()
                while not self.stop.wait(0.008):
                    cause = active()
                    if native.emergency():
                        self.interrupt("ctrl_alt_f12", hard=True)
                    elif cause:
                        self.interrupt(str(cause), hard=cause == "double_escape")
                    # Publish a heartbeat only after processing pending user input.
                    age = self.heartbeat_age()
                    if age > self.HEARTBEAT_WARN:
                        self.monitor_gaps += 1
                        self.longest_gap = max(self.longest_gap, age)
                        self.needs_observation = True
                    self.monitor_tick = monotonic()
        except Exception:
            self.interrupt("monitor_error", hard=True)
        finally:
            self.ready.set()

    def heartbeat_age(self):
        age = monotonic() - self.monitor_tick if self.monitor_tick is not None else 0
        if age >= self.HEARTBEAT_STOP:
            self.interrupt("monitor_stalled", hard=True)
        return age

    def guard_control(self):
        if getattr(self,"batch_generation",None) is not None and self.batch_generation != self.monitor_gaps:
            raise RuntimeError("监听曾延迟，取消本批，先重新观察")
        if self.child_cancel.is_set():
            raise RuntimeError("桌面子任务已中断")
        age = self.heartbeat_age()
        if age > self.HEARTBEAT_WARN and not (self.stop.is_set() or self.paused.is_set()):
            self.needs_observation = True
            raise RuntimeError("监听心跳延迟，已取消本批。恢复后重新观察，禁止重放输入")
        if self.stop.is_set() or self.paused.is_set():
            raise RuntimeError(self.reason)

    @contextmanager
    def access(self):
        if self.jobs.active() and not self.jobs.owner():
            raise RuntimeError("请先停止后台控制器并等待结束，再切换窗口或操作")
        if not self.lock.acquire(False):
            raise RuntimeError("桌面工具需要串行执行")
        previous = None
        try:
            # Wait for recovery only between operations, never with a key down.
            while self.heartbeat_age() > self.HEARTBEAT_WARN and not self.stop.wait(.02):
                if self.paused.is_set():
                    break
            self.guard_control()
            if not self.thread:
                if self.task_id:
                    from app.persistence.coordination import stop_requested

                    if stop_requested(self.task_id):
                        self.stop.set()
                        raise RuntimeError(self.reason)
                self._used_desktop = True
                self._capture_workbench()
                self.lease.enter_context(
                    resource("desktop", trusted_data_dir() / "desktop-input", wait=0)
                )
                self.thread = threading.Thread(target=self.monitor, daemon=True)
                self.thread.start()
                if self.task_id:
                    self.channel.open()
                    self.task_thread = threading.Thread(target=self.task_monitor, daemon=True)
                    self.task_thread.start()
                if not self.ready.wait(3) or self.stop.is_set():
                    self.stop.set()
                    raise RuntimeError(self.reason)
                self._start_indicator()
            else:
                self._used_desktop = True
                if self.indicator:
                    self.indicator.update("paused" if self.paused.is_set() else "running")
            self.guard_control()
            previous = native.user.SetThreadDpiAwarenessContext(-4)
            yield
        except Exception:
            self.discard()
            raise
        finally:
            if previous:
                native.user.SetThreadDpiAwarenessContext(previous)
            self.lock.release()

    def window(
        self,
        action: Literal[
            "guide", "create_skill", "update_skill", "manual", "search_help",
            "apps", "launch", "wait", "start_menu", "close",
            "list", "focus", "maximize", "minimize", "restore", "bind", "switch"
        ] = "list",
        hwnd: int = 0,
        alias: str = "",
        app: str = "",
        frame: str = "",
        timeout: float = 5,
        topic: str = "help",
        steps: list[str] | None = None,
    ):
        """guide 按 app 查用户技能与统计（支持 notepad/calculator/browser/explorer）；create_skill/update_skill 用 steps 组合 allowed 列表。manual 看官方资料、search_help 搜微软帮助（支持任意 Windows 应用），topic=help/tabs/table/buttons/shortcuts/save/files/find。list 列窗口。apps 按 app 搜索已安装应用，launch 按唯一完整名称激活或复用，wait 仅等窗口，timeout 0.1–20 秒。start_menu 仅按 Windows 键打开开始菜单。close 仅限本轮新启动且无多文档的前台窗口，需 hwnd 和最新 frame，保留保存提示。按 hwnd 切换/调整。bind 将 hwnd 绑定 alias，switch 按 alias 切换并复核进程和窗口类。切换后重新观察。"""
        if not .1 <= timeout <= 20:
            raise ValueError("timeout 应为 0.1–20 秒")
        if action in ("guide","create_skill","update_skill","manual","search_help"):
            from .skills import canonical,lookup
            from .manuals import manual
            if action=="guide" and not app:
                return {"apps":["notepad","calculator","browser","explorer"]}
            if action in ("manual","search_help"):
                return manual(app,topic,action=="search_help",self.docs_online)
            if action=="guide" and app.casefold() in ("chrome","google chrome","edge","firefox","browser","浏览器"):
                from .skills import BROWSER
                return {"app":"browser","tips":[BROWSER]}
            key = canonical(app)
            return lookup(key,"tabs" if key in ("notepad","browser") else "standard",steps,action.split("_")[0])
        if action == "close":
            return apps.close_window(native,self,hwnd,frame,min(timeout,1.5))
        with self.access():
            if action == "apps":
                return apps.discover(app)
            if action in ("launch","wait","start_menu"):
                self.discard()
                self.guard_control()
                if self.needs_observation and action != "wait":
                    raise RuntimeError("恢复后先观察，不能重新启动应用")
                self.journal.event("window",action=action,app=app)
                if action == "start_menu":
                    code = native.keycode("win")
                    self.guard_control()
                    native.keyboard(code)
                    try:
                        self.stop.wait(.04)
                    finally:
                        native.keyboard(code,True)
                    self.stop.wait(.35)
                    self.guard_control()
                    return {"foreground":native.foreground(),"next":"先观察并确认开始菜单，再搜索或点击。"}
                return apps.open_app(native,self,app,timeout,launch=action=="launch")
            if action == "bind":
                if (
                    not alias
                    or len(alias) > 50
                    or hwnd not in {w["id"] for w in native.windows()}
                ):
                    raise ValueError("请提供有效窗口和别名")
                self.windows[alias] = (hwnd, native.identity(hwnd))
                return {"aliases": list(self.windows)}
            if action == "switch":
                if alias not in self.windows:
                    if hwnd and hwnd in {w["id"] for w in native.windows()}:
                        action = "focus"
                    else:
                        raise ValueError(f"未找到窗口别名 {alias}，请先 bind 绑定或使用 focus/observe(focus_hwnd=...)")
                else:
                    hwnd, identity = self.windows[alias]
                    if identity != native.identity(hwnd):
                        raise RuntimeError("窗口身份已改变，请重新绑定")
                    action = "focus"
            if action != "list":
                self.discard()
                self.guard_control()
                native.focus(hwnd, action)
                self.journal.event("window", action=action, hwnd=hwnd)
            windows = native.windows()
            return windows if action == "list" else [w for w in windows if w["id"] == hwnd]

