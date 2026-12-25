"""Desktop action execution, coordinate grounding, batching, and post-action verification."""

from contextlib import ExitStack, contextmanager
from typing import Literal

from pydantic import BaseModel, Field

from app.computer import controls, grounding, readback, targets
from app.computer.stages import Entry, compile_fields
from app.computer.tracking import Box, difference, validate_box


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


def _ctrl():
    from app.computer import controller

    return controller


class ActionMixin:
    def check(self):
        if _ctrl().native.emergency():
            self.interrupt("ctrl_alt_f12", hard=True)
        self.guard_control()
        if self.stream and self.stream.failure:
            raise self.stream.failure
        if self.jobs.owner() and self.jobs.state == "stopping":
            raise RuntimeError("后台控制已停止")
        if self.task_id and _ctrl().native.foreground() != self.hwnd:
            if _ctrl().native.owned_menu(self.hwnd,_ctrl().native.foreground()) is True:
                raise RuntimeError("应用菜单已接管前台，停止本批，重新观察菜单")
            self.interrupt("focus_changed")
            raise RuntimeError("前台窗口已改变，暂停并等待用户继续")
        if self.identity is not None and _ctrl().native.identity(self.hwnd) != self.identity:
            raise RuntimeError("窗口身份已改变，请重新观察")
        if _ctrl().native.bounds(self.hwnd) != self.rect or _ctrl().native.dpi(self.hwnd) != self.dpi:
            raise RuntimeError("窗口位置已变，请重新观察")

    def begin(self, frame):
        if self.needs_observation or not self.frame or self.frame[0] != frame:
            raise ValueError("旧观察编号失效，请重新观察")
        _, self.hwnd, self.rect, self.dpi, self.box, self.visual, stamp = self.frame
        self.frame = None
        if _ctrl().monotonic() - stamp > 45:
            raise ValueError("截图已过期，请重新观察")
        self.check()
        if _ctrl().native.identity(self.hwnd) != self.identity:
            raise RuntimeError("窗口身份已改变，请重新观察")
        self.stream.read()
        self.stream.rate(20, 60)

    def point(self, x, y, visual=False):
        a, b, c, d = self.box
        w, h = self.visual if visual and self.visual else (c - a, d - b)
        if x is None or y is None or not (0 <= x < w and 0 <= y < h):
            raise ValueError("位置超出截图范围")
        return a + x * (c - a) // w, b + y * (d - b) // h

    def delay(self, ms):
        end = _ctrl().monotonic() + ms / 1000
        while True:
            self.check()
            left = end - _ctrl().monotonic()
            if left <= 0:
                break
            self.stop.wait(min(left, 0.02))

    def play(self, action, visual=False, *, tracked=False):
        self.check()
        kind = action.kind
        if kind == "wait":
            self.delay(action.ms)
        elif kind == "keys":
            if not action.keys:
                raise ValueError("keys 不能为空")
            with ExitStack() as held:
                for code in map(_ctrl().native.keycode, action.keys):
                    self.check()
                    self.phase = "dispatching"
                    _ctrl().native.keyboard(code)
                    held.callback(_ctrl().native.keyboard, code, True)
                self.delay(action.ms)
        elif kind == "text":
            # Only synthesize Enter in a confirmed Notepad window. In other apps
            # Enter may submit a form or execute a command.
            notepad = self.identity[1].casefold() == "notepad"
            text = action.text.replace("\r\n","\n").replace("\r","\n") if notepad else action.text
            raw = text.encode("utf-16-le")
            for i in range(0, len(raw), 2):
                self.check()
                unit = int.from_bytes(raw[i : i + 2], "little")
                if unit == 10 and notepad:
                    self.phase = "dispatching"
                    _ctrl().native.keyboard(13)
                    _ctrl().native.keyboard(13, True)
                elif unit:
                    self.phase = "dispatching"
                    _ctrl().native.keyboard(0, False, unit)
                    _ctrl().native.keyboard(0, True, unit)
        elif kind == "relative":
            self.phase = "dispatching"
            _ctrl().native.mouse(1, action.x or 0, action.y or 0)
        else:
            x, y = self.point(action.x, action.y, visual)
            if kind != "move":
                if not tracked:
                    self.guard(x - self.box[0], y - self.box[1])
                surface = _ctrl().native.hit(self.hwnd, x, y)
                if isinstance(surface,int) and surface!=self.hwnd:
                    if tracked or not any(m[0]==surface and m in self.menus for m in _ctrl().native.menus(self.hwnd)):
                        raise RuntimeError("弹出菜单遮挡原目标，请用 OCR 重新观察菜单后按坐标操作")
            self.check()
            own_before = self.intent.own_events if self.intent else None
            _ctrl().native.move(x, y)
            if own_before is not None and self.intent.own_events == own_before:
                # Windows may silently drop a stalled low-level hook. Fail before a click.
                deadline = _ctrl().monotonic() + .12
                while self.intent.own_events == own_before:
                    self.guard_control()
                    if _ctrl().monotonic() >= deadline:
                        self.interrupt("input_marker_missing", hard=True)
                        raise RuntimeError(self.reason)
                    self.stop.wait(.002)
            self.phase = "moved"
            if kind == "move":
                return
            if kind == "scroll":
                self.check()
                if _ctrl().native.hit(self.hwnd,x,y) != surface:
                    raise RuntimeError("滚动前弹窗已改变，请重新观察")
                _ctrl().native.confirm_pointer(x, y)
                self.phase = "dispatching"
                _ctrl().native.mouse(0x800, data=120 * action.wheel_ticks())
                return
            down, up = {"left": (2, 4), "right": (8, 16), "middle": (32, 64)}[
                action.button
            ]
            if kind == "drag":
                ex, ey = self.point(action.end_x, action.end_y, visual)
            for _ in range(2 if kind == "double_click" else 1):
                self.check()
                if _ctrl().native.hit(self.hwnd, x, y) != surface:
                    raise RuntimeError("点击前弹窗已改变，请重新观察")
                _ctrl().native.confirm_pointer(x, y)
                self.guard_control()
                _ctrl().native.mouse(down)
                try:
                    self.phase = "pressed"
                    if kind == "drag":
                        for i in range(1, 16):
                            self.delay(action.ms / 15)
                            _ctrl().native.move(x + (ex - x) * i / 15, y + (ey - y) * i / 15)
                    elif action.ms:
                        self.delay(action.ms)
                finally:
                    _ctrl().native.mouse(up)
                    self.phase = "released_unverified"
                if kind == "double_click":
                    self.stop.wait(0.04)

    @contextmanager
    def batch(self, frame):
        with self.access():
            generation = self.monitor_gaps
            self.begin(frame)
            self.batch_generation = generation
            try:
                yield
            finally:
                self.batch_generation = None
                self.discard()

    def guard(self, x, y):
        # Check both the center and surrounding label. A small icon can change
        # without making a measurable difference to the whole window.
        w, h = self.baseline.size
        shot = self.stream.read(_ctrl().monotonic()).image
        for radius in (6, 24):
            crop = (
                max(0, x - radius),
                max(0, y - radius),
                min(w, x + radius + 1),
                min(h, y + radius + 1),
            )
            if difference(self.baseline, shot, crop) > 0.08:
                raise RuntimeError("目标附近画面已变化，取消剩余动作，请重新观察")

    def resolve(self, action):
        def unique(items):
            found = [item for item in items if item["ref"] == action.ref]
            if len(found) != 1:
                raise RuntimeError("控件已消失或引用不唯一，请重新观察")
            return found[0]

        original = unique(self.nodes)
        current = None
        for attempt in range(2):
            self.check()
            try:
                # Resolve names uniquely on the observation. Short references
                # and prebound button sequences can revalidate just one live node.
                nodes = controls.inspect(self.hwnd, self.box, worker=self.uia,
                                         ref=None if action.name else action.ref)
            except RuntimeError:
                nodes = []
            candidates = [item for item in nodes if item["ref"] == action.ref]
            if candidates:
                current = unique(candidates)
                if action.name and targets.match(nodes, action.name, action.role) != action.ref:
                    raise RuntimeError("名称对应控件已改变，请重新观察")
                break
            if attempt == 0:
                self.delay(120)
        if current is None:
            # Relocate before the first input only. Never retry a dispatched click.
            if (
                action.name or action.role or not original["enabled"]
                or not original["name"]
                or "toggle" in original
                or nodes
            ):
                raise RuntimeError("控件结构已改变，重新观察")
            x, y = grounding.unique_label(
                self.recognize(self.stream.read(_ctrl().monotonic()).image), original["name"]
            )
            if not grounding.overlap(original["box"], (x, y, x + 1, y + 1)):
                raise RuntimeError("控件与 OCR 位置冲突，请重新观察")
            self.journal.event("recover", strategy="uia_to_local_ocr")
            return action.model_copy(update={"x": x, "y": y, "ref": None})
        self.check()
        if not current["enabled"] or any(
            current[k] != original[k]
            for k in ("name", "role", "toggle")
            if k in original
        ):
            raise RuntimeError("控件已禁用或状态改变，请重新观察")
        a, b, c, d = current["box"]
        return action.model_copy(update={"x": (a + c) // 2, "y": (b + d) // 2})

    def bind(self, action, visual):
        if action.kind == "keys":
            action = action.model_copy(update={"keys":readback.chord(action.keys)})
        if action.skip_if_met and (
            not action.expect or action.expect.kind not in ("text", "control", "pixel")
        ):
            raise ValueError("仅文字、控件和像素目标可在已满足时跳过")
        if action.name is not None:
            if action.ref is not None and not visual and all(v is None for v in
                    (action.x,action.y,action.element_id)) and action.kind in ("click","double_click","move","scroll"):
                node = targets.index(self.nodes).get(action.ref)
                ref = node[0]["ref"] if node else action.ref
                if targets.match(self.nodes,action.name,action.role)!=ref:
                    raise ValueError("名称和引用指向不同控件，请重新定位")
                return action.model_copy(update={"ref":ref})
            if action.ref is not None or action.element_id is not None or action.x is not None or action.y is not None or visual:
                raise ValueError("按名称定位时请勿混用其他定位参数")
            ref = targets.match(self.nodes, action.name, action.role)
            return action.model_copy(update={"ref": ref})
        if action.role:
            raise ValueError("role 必须与 name 搭配")
        if action.ref and action.ref.startswith("u"):
            rows = targets.index(self.nodes)
            if action.ref not in rows:
                raise ValueError("本帧没有该短引用")
            action = action.model_copy(update={"ref": rows[action.ref][0]["ref"]})
        if action.element_id is None:
            return action
        if (
            visual
            or action.ref
            or action.kind not in ("move", "click", "double_click", "scroll")
        ):
            raise ValueError("元素编号仅用于原图点击、移动、滚动")
        item = next((e for e in self.elements if e["id"] == action.element_id), None)
        if not item or not item.get("enabled", True):
            raise RuntimeError("元素已消失或禁用，请重新观察")
        x, y = grounding.center(item["box"])
        return action.model_copy(update={"x": x, "y": y, "ref": item.get("ref")})

    def validate(self, action, visual):
        if action.ref is not None:
            if (
                action.kind not in ("click", "double_click", "move", "scroll")
                or visual
                or not self.nodes
            ):
                raise ValueError("请先使用 uia 观察，并用 ref 定位普通点击、移动或滚动")
            if not any(item["ref"] == action.ref for item in self.nodes):
                raise ValueError("观察中没有该控件")
        elif action.kind in ("click", "double_click", "drag", "move", "scroll"):
            self.point(action.x, action.y, visual)
            if action.kind == "drag":
                self.point(action.end_x, action.end_y, visual)
        if action.kind == "keys":
            if not action.keys:
                raise ValueError("缺少按键")
            for key in action.keys:
                _ctrl().native.keycode(key)
        exp = action.expect
        if exp:
            if exp.region:
                validate_box(exp.region, self.baseline.size)
            if exp.kind in ("control", "text") and not exp.value.strip():
                raise ValueError("请指定目标文字 value")
            if exp.kind == "pixel":
                if (
                    exp.point is None
                    or exp.rgb is None
                    or any(v < 0 or v > 255 for v in exp.rgb)
                ):
                    raise ValueError("请提供采样点 point 和目标颜色 rgb")
                self.point(*exp.point)

    def wait_for(self, exp, before):
        started = _ctrl().monotonic()
        deadline = started + exp.timeout_ms / 1000
        previous = before
        stable_since = None
        after = started
        while _ctrl().monotonic() < deadline:
            self.check()
            try:
                sample = self.stream.read(after, timeout=max(0, deadline - _ctrl().monotonic()))
            except TimeoutError:
                break
            image = sample.image
            if exp.kind == "text":
                items = self.recognize(
                    image.crop(exp.region) if exp.region else image
                )
                matched = any(exp.value in item["text"] for item in items)
            elif exp.kind == "control":
                box = self.box
                if exp.region:
                    x, y = box[:2]
                    a, b, c, d = exp.region
                    box = x + a, y + b, x + c, y + d
                items = controls.inspect(
                    self.hwnd, box, worker=self.uia, timeout=max(0.01, deadline - _ctrl().monotonic())
                )
                matched = any(
                    node["name"] == exp.value and node["enabled"] for node in items
                )
            elif exp.kind == "pixel":
                matched = (
                    max(abs(a - b) for a, b in zip(image.getpixel(exp.point), exp.rgb))
                    <= exp.tolerance
                )
            elif exp.kind == "changed":
                matched = difference(before, image, exp.region) >= exp.threshold
            else:
                if difference(previous, image, exp.region) < exp.threshold:
                    if stable_since is None:
                        stable_since = sample.started
                else:
                    stable_since = None
                matched = (
                    stable_since is not None and sample.started - stable_since >= 0.2
                )
                previous = image
            self.check()
            if matched and _ctrl().monotonic() <= deadline:
                return True
            after = sample.started + 0.001
        return False

    def checkpoint_text(self, region):
        """Read between groups without asking a model to operate the mouse again."""
        self.delay(100)
        self.check()
        lines = []
        if not region and self.nodes:
            try:
                nodes = controls.inspect(self.hwnd, self.box, timeout=2, worker=self.uia)
            except RuntimeError:
                nodes = []
            lines = [n["name"] for n, _ in targets.index(nodes).values()
                     if n["role"] in ("TextControl","EditControl","DocumentControl","StatusBarControl")
                     and n["name"].strip()]
        method = "uia"
        if not lines:
            method = "ocr"
            image = self.stream.read(_ctrl().monotonic()).image
            rows = self.recognize(image.crop(region) if region else image)
            lines = [r["text"] for r in rows if r.get("score",0) >= .9]
        self.check()
        if not lines:
            raise RuntimeError("中间回读为空，停止本批，请重新观察")
        return {"method":method, "lines":lines[:12], "truncated":len(lines)>12}

    def verify_focus(self, ref):
        """Fail closed before selecting or entering text, including after a click."""
        deadline = _ctrl().monotonic()+.7
        while _ctrl().monotonic()<deadline:
            self.check()
            nodes = controls.inspect(self.hwnd,self.box,worker=self.uia,ref=ref,timeout=.5)
            self.check()
            nodes = [n for n in nodes if n["ref"]==ref]
            role = next((n["role"] for n in self.nodes if n["ref"]==ref),None)
            if len(nodes)==1 and role in ("EditControl","DocumentControl") and nodes[0]["role"]==role and (
                    nodes[0]["enabled"] and nodes[0].get("focused")):
                return
            self.delay(40)
        raise RuntimeError("未确认目标编辑框获得焦点，未发送本步；先回读已填字段")

    def act(
        self,
        frame: str,
        actions: list[Action] | None = None,
        coordinates: Literal["ocr", "vision"] = "ocr",
        clicks: list[str] | None = None,
        read_after: list[int] | None = None,
        read_region: Box | None = None,
        fields: list[Entry] | None = None,
    ):
        """一次规划到下一处不确定状态，顺序执行 1–20 步。actions、clicks、fields 三选一。fields=[{"ref":"u2","text":"内容"}] 单个已聚焦 Document 支持直接插入多行，Edit 仅单行，依次点击并复核焦点，默认插入，明确允许覆盖整个字段时用 mode=replace。插入2步，替换3步。read_after 可列最多5个步号(从1起)，每到该步本地回读文本。read_region 指定原图区域时用 OCR。连续内容合并为 text，组合键例 keys=["ctrl","f"]。clicks 可用本帧按钮短引用如 u3 或名称。uia 后优先 clicks=["1","2","加","3","等于"] 一次点击多个按钮，或 actions=[{"kind":"click","name":"保存","role":"Button"}]。二选一。ground/marked 用 element_id，uia 用 ref，视觉图坐标用 vision。逐步指定 expect：text 为 OCR 包含 value，control 为启用控件同名，pixel 为 point 颜色，changed/stable 为局部变化/稳定。skip_if_met 跳过已满足的目标。失败取消后续步骤，执行后重新观察。"""
        from collections import deque

        with self.batch(frame):
            guards = {}
            if fields is not None:
                if actions is not None or clicks is not None or coordinates!="ocr":
                    raise ValueError("fields 单独使用，仅支持当前 UIA 编辑框")
                actions,guards = compile_fields(fields,self.nodes,Action)
            if clicks is not None:
                if actions is not None or not 1 <= len(clicks) <= 20:
                    raise ValueError("clicks 需要 1–20 个按钮名，不能同时传 actions")
                index = targets.index(self.nodes)
                actions = []
                for name in clicks:
                    if name in index:
                        node,_ = index[name]
                        if (node["role"] not in targets.BUTTONS or not node["enabled"] or
                                any(name.casefold() in [label.casefold() for label in labels] and
                                    other["ref"]!=node["ref"] for other,labels in index.values())):
                            raise ValueError("引用不是唯一可用按钮；全批未发送")
                        actions.append(_ctrl().Action(kind="click",ref=node["ref"]))
                    else:
                        actions.append(_ctrl().Action(kind="click",name=name,role="Button"))
            if not actions:
                raise ValueError("需要 clicks 或 actions")
            visual = coordinates == "vision"
            if visual and not self.visual:
                raise ValueError("本次观察没有视觉图，请使用原始坐标")
            if (
                not 1 <= len(actions) <= 20
                or sum(a.ms + (a.expect.timeout_ms if a.expect else 0) for a in actions)
                > 30000
            ):
                raise ValueError("动作批次超限")
            checkpoints = set(read_after or [])
            if (len(read_after or []) > 5 or any(i < 1 or i > len(actions) for i in checkpoints)
                    or (read_region and not checkpoints)):
                raise ValueError("read_after 需为有效的步骤序号，最多5步")
            if read_region:
                validate_box(read_region,self.baseline.size)
            prepared = []
            for i, action in enumerate(actions, 1):
                try:
                    action = self.bind(action, visual)
                    self.validate(action, visual)
                except (ValueError, RuntimeError) as exc:
                    raise ValueError(f"第 {i} 步预检失败，全批未发送。重新观察后修正。{exc}") from exc
                prepared.append(action)
            from .resources import tabs, selected, overlay_kind, safe_overlay_input
            key = (self.hwnd,self.identity)
            title = str(_ctrl().native.title(self.hwnd))
            live_menus = _ctrl().native.menus(self.hwnd)
            try:
                view = self.nodes
                keyboard = any(a.kind in ("keys","text") for a in prepared)
                status, base_tab, overlay = self.resources.classify(key, view, title=title, menus=live_menus)
                if keyboard and status == "stale_unobserved":
                    # Local auto-recovery: re-verify window/tab identity without forcing an extra model turn.
                    refreshed = controls.inspect(self.hwnd, self.rect, worker=self.uia)
                    if refreshed:
                        view = refreshed
                        if tabs(view):
                            self.resources.observe(key, view, title=title, menus=live_menus)
                    status, base_tab, overlay = self.resources.classify(key, view, title=title, menus=live_menus)
                popup = overlay != "none"
                if popup and keyboard and not all(safe_overlay_input(overlay, a) for a in prepared):
                    if overlay == "find_bar":
                        raise ValueError("查找栏已聚焦，请单独按 Esc，回读 UIA 后再导航")
                    raise ValueError(f"临时浮层（{overlay}）已聚焦，请先完成浮层操作或按 Esc 关闭后再导航")
                opening = self.resources.preflight(key, view, prepared, title, menus=live_menus)
            except ValueError as exc:
                raise ValueError(f"资源预检失败，全批未发送。{exc}") from exc
            old_tabs = tabs(view)
            if not popup and not old_tabs and key in self.resources.known and keyboard:
                st = self.resources.states.get(key)
                # If cached window state confirms an owned tab and title hasn't drifted to workbench, allow safe input.
                if not (st and st.active_tab in self.resources.owned.get(key, set()) and "repocoder 工作台" not in title.casefold()):
                    raise ValueError("资源预检失败，全批未发送。键盘输入需完整 UIA 确认当前标签")
            if old_tabs and (opening or selected(old_tabs) in self.resources.owned.get(key,set())):
                current = tabs(controls.inspect(self.hwnd,self.rect,worker=self.uia))
                if current and (old_tabs.keys()!=current.keys() or selected(current)!=selected(old_tabs)):
                    raise ValueError("标签已变化，全批未发送，请重新观察")
            self.learning.pending = None
            actions = prepared
            queue = deque(actions)
            active_tab = selected(old_tabs) if old_tabs else base_tab
            guarded_tab = active_tab if active_tab in self.resources.owned.get(key,set()) else None
            checks = []
            count = 0
            while queue:
                action = queue.popleft()
                started = _ctrl().monotonic()
                self.phase = "not_sent"
                step = len(actions) - len(queue)
                try:
                    self.check()
                    if action.skip_if_met and self.wait_for(
                        action.expect.model_copy(
                            update={"timeout_ms": min(action.expect.timeout_ms, 1200)}
                        ),
                        self.stream.read().image,
                    ):
                        checks.append(
                            {
                                "skipped": True,
                                "kind": action.expect.kind,
                                "matched": True,
                            }
                        )
                        if step in checkpoints:
                            checks.append({"step": step, **self.checkpoint_text(read_region)})
                        self.journal.event("skip", kind_of_action=action.kind)
                        continue
                    if action.ref is not None:
                        if clicks and action.name:
                            original = next(n for n in self.nodes if n["ref"] == action.ref)
                            label = original["name"].strip()
                            if label and action.name.strip() in (label, targets.SYMBOLS.get(label)):
                                action = action.model_copy(update={"name": None})
                        action = self.resolve(action)
                    if (
                        count == 0
                        and action.kind in ("keys", "text")
                        and difference(
                            self.baseline, self.stream.read(_ctrl().monotonic()).image
                        )
                        > 0.12
                    ):
                        raise RuntimeError("键盘输入前界面已改变，请重新观察")
                    if step in guards:
                        self.verify_focus(guards[step])
                    if (guarded_tab or popup) and action.kind in ("keys","text"):
                        check_nodes = controls.inspect(self.hwnd,self.rect,worker=self.uia)
                        live_overlay = overlay_kind(check_nodes, _ctrl().native.menus(self.hwnd))
                        in_overlay = live_overlay != "none" and safe_overlay_input(live_overlay, action)
                        if popup and not in_overlay:
                            raise RuntimeError("临时浮层焦点已改变，取消后续输入")
                        live_tabs = tabs(check_nodes)
                        if not in_overlay and live_tabs and selected(live_tabs)!=guarded_tab:
                            raise RuntimeError("输入目标标签已改变，重新观察后再操作")
                    if step>1 and action.kind in ("keys","text") and "repocoder 工作台" in str(_ctrl().native.title(self.hwnd)).casefold():
                        raise RuntimeError("工作台已获得焦点，取消后续输入")
                    before = self.stream.read().image
                    self.pending_readback = True
                    self.play(action, visual, tracked=action.ref is not None)
                    count += 1
                    self.phase = "sent"
                    if opening and step==1:
                        self.resources.pending[key] = set(old_tabs)
                        # Never dispatch a follow-up input until the new active tab is proven.
                        if queue:
                            for delay in (100,180,300):
                                self.delay(delay)
                                self.check()
                                current = controls.inspect(self.hwnd,self.rect,worker=self.uia)
                                if set(old_tabs) < tabs(current).keys() and selected(tabs(current)) in (tabs(current).keys()-old_tabs.keys()):
                                    break
                            info = self.resources.observe(key,current)
                            if (info.get("selected")!="created" or selected(tabs(current)) in old_tabs
                                    or "repocoder 工作台" in _ctrl().native.title(self.hwnd).casefold()):
                                raise RuntimeError("新标签选中状态未确认，未发送后续输入")
                            guarded_tab = selected(tabs(current))
                            checks.append({"step":step,"new_tab_selected":True})
                    if action.expect:
                        ok = self.wait_for(action.expect, before)
                        checks.append(
                            {"step": step, "kind": action.expect.kind, "matched": ok}
                        )
                        if not ok:
                            self.journal.action(
                                self.identity[1], action, self.nodes, started, "uncertain",
                                phase=self.phase, index=step, cause="expect_timeout"
                            )
                            return {
                                "executed": count,
                                "cancelled": len(queue),
                                "step": step, "phase": self.phase,
                                "checks": checks,
                                "verified": False,
                                "status": "timeout",
                                "next": "动作可能生效，重新观察，禁止直接重放",
                            }
                    if step in checkpoints:
                        checks.append({"step": step, **self.checkpoint_text(read_region)})
                    self.journal.action(
                        self.identity[1],
                        action,
                        self.nodes,
                        started,
                        "matched" if action.expect else "sent", index=step, phase=self.phase,
                    )
                except Exception as exc:
                    uncertain = self.phase not in ("not_sent", "moved")
                    self.journal.action(
                        self.identity[1], action, self.nodes, started,
                        "uncertain" if uncertain else "failed",
                        phase=self.phase, index=step, cause=self.cause or type(exc).__name__
                    )
                    raise RuntimeError(
                        f"完整执行 {count} 步，第 {step} 步状态 {self.phase}，取消后续 {len(queue)} 步。"
                        f"已发出的输入可能生效，先重新观察，不得直接重放。{exc}"
                    ) from exc
            if count == len(actions):
                self.learning.sent(actions,self.nodes)
            return {
                "executed": count,
                "checks": checks,
                "verified": False,
                "next": "阶段已发出，独立回读核实。局部错整段替换，多处错先确认归属再评估整块重建。",
            }
