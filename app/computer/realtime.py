"""Dual-system real-time local controller (30 FPS tracking loop, policy worker, replay)."""

from contextlib import ExitStack
from typing import Literal

from pydantic import BaseModel, Field

from app.computer.decisions import Decisions
from app.computer.held import HeldKeys
from app.computer.tracking import Controller, Policy, difference


class Rule(BaseModel):
    x: int
    y: int
    rgb: tuple[int, int, int]
    tolerance: int = Field(15, ge=0, le=255)
    keys: list[str] = Field(default_factory=list, max_length=4)
    hold_ms: int = Field(25, ge=1, le=300)
    stop: bool = False


def _ctrl():
    from app.computer import controller

    return controller


class RealtimeMixin:
    def history(
        self,
        action: Literal["sessions", "trace", "skills", "load", "replay"],
        name: str = "",
        after: int = 0,
        policy: Policy | None = None,
    ):
        """按仓库检索桌面会话、只读轨迹或技能。trace 的 name 是 session，load 的 name 是技能名。replay 用本轮最近 react 的内存样本离线测试新 policy，不发送键鼠。"""
        if action != "replay":
            return self.journal.query(action, name, after)
        if not policy or not self.recording or self.jobs.active():
            raise ValueError("需先完成 react 预演，提供 policy 并等待后台任务结束")
        from contextlib import closing

        with ExitStack() as stack:
            controller = Controller(policy, self.initial)
            if policy.source:
                controller.worker = stack.enter_context(
                    closing(Decisions(policy.source))
                )
            events = []
            for sample in self.recording:
                state, proposal = controller.decide(sample.image, sample.started)
                step = (
                    controller.transition(state, sample.started)
                    if state and policy.mode == "program"
                    else None
                )
                if step:
                    proposal = {"keys": step.keys}
                    controller.commit(step, sample.started)
                events.append(
                    {"frame": sample.seq, "state": state, "proposal": proposal}
                )
                if (
                    (step and controller.state is None)
                    or (state and state.get("action") == 2)
                    or (proposal and policy.mode == "click_once")
                ):
                    break
            return {"replayed": len(events), "events": events, "executed": 0}

    def controller(
        self,
        action: Literal[
            "start", "live", "status", "update", "pause", "resume", "stop", "wait"
        ],
        job: str = "",
        frame: str = "",
        policy: Policy | None = None,
        dry_run: bool = True,
        seconds: float = 10,
        fps: int = 15,
        after: int = 0,
        timeout: float = 2,
        significant_only: bool = False,
        question: str = "描述界面变化",
        start_keys: list[str] | None = None,
        start_click: list[int] | None = None,
    ):
        """start 启动后台跟踪（默认预演，最长300秒，follow 可设 lead_ms 短时预测，推荐30 FPS）；可传 start_click=[x,y] 和/或 start_keys=['space'] 在启动抓屏流后瞬间点击开局按钮或发开局键并在下一帧（~33ms）立刻接管，消除开局盲区。python 模式支持完整 2D 控制与避障：可用变量为 x, y, vx, vy, dt, ref, ref_x, ref_y, rvx, rvy, head_dx, head_dy, ref_moved, reg_x1, reg_y1, reg_x2, reg_y2, error, dx, dy, width, height, obstacles（[[cx,cy,x1,y1,x2,y2], ...]）和跨帧 state；支持列表下标与 for 循环，可返回 -1/0/1/2 或方向键名 'up'/'down'/'left'/'right'/'w'/'a'/'s'/'d'/'space'/''/'stop' 或 policy.keys_map 中的键。结束时返回 trace 关键帧轨迹便于复盘死因。live 持续发送最新变化截图给视觉服务。需 frame。返回 job，后续操作携带 job。wait 的 after 用上次 cursor。significant_only 忽略例行 tracking，最长等30秒。update 用新 policy 替换，重置状态。暂停仍消耗时限。"""
        if action not in ("start", "live"):
            return self.jobs.command(
                job, action, after, min(30, max(0, timeout)), policy, significant_only
            )
        if (
            not self.frame
            or self.frame[0] != frame
            or self.stop.is_set()
            or not 0 < seconds <= (15 if action == "live" else 300)
            or not 1 <= fps <= 30
        ):
            raise ValueError("需有效观察编号，跟踪最多 300 秒，live 最多 15 秒，目标帧率 1–30")
        if action == "live":
            return self.jobs.start(
                self.live, frame=frame, seconds=seconds, question=question
            )
        if not policy:
            raise ValueError("需要 policy")
        if start_click is not None:
            if (
                not isinstance(start_click, (list, tuple))
                or len(start_click) != 2
                or not all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in start_click)
            ):
                raise ValueError("start_click 须为两个非负整数坐标 [x, y]")
        if start_keys and len(start_keys) > 4:
            raise ValueError("start_keys 最多 4 个按键")
        if start_keys:
            for k in start_keys:
                _ctrl().native.keycode(k)
        if bool(policy.source) != (policy.mode == "python"):
            raise ValueError("只有 python 模式使用 source")
        if policy.mode == "python":
            from . import decision_worker

            decision_worker.program(policy.source)
        return self.jobs.start(
            self.react,
            frame=frame,
            policy=policy,
            seconds=seconds,
            fps=fps,
            dry_run=dry_run,
            start_keys=start_keys,
            start_click=start_click,
        )

    def live(self, frame, seconds, question):
        with self.batch(frame):
            end = _ctrl().monotonic() + seconds
            self.stream.rate(5, seconds + 2)
            previous = None
            after = _ctrl().monotonic()
            sent = 0
            while self.jobs.tick(self.stop, end)[0]:
                sample = self.stream.read(after)
                if _ctrl().monotonic() >= end:
                    break
                after = sample.started + 0.4
                if previous and difference(previous, sample.image) < 0.005:
                    continue
                self.check()
                if self.jobs.state != "running":
                    continue
                answer = self.vision.describe(sample.image, question,timeout=max(.1,end-_ctrl().monotonic()))
                self.check()
                sent += 1
                previous = sample.image
                if self.jobs.state == "running" and _ctrl().monotonic() < end:
                    if difference(sample.image,self.stream.read().image)>.12:
                        self.jobs.emit("vision_stale")
                        continue
                    self.jobs.emit(
                        "vision",
                        age_ms=int(1000 * (_ctrl().monotonic() - sample.started)),
                        answer=answer,
                    )
            return {"sent": sent}

    def compile_policy(self, policy):
        for keys in [
            policy.negative,
            policy.positive,
            *policy.keys_map.values(),
            *[s.keys for s in policy.transitions],
        ]:
            for k in keys:
                _ctrl().native.keycode(k)
        controller = Controller(policy, self.baseline)
        if self.decisions:
            self.decisions.close()
            self.decisions = None
        if policy.source:
            self.decisions = controller.worker = Decisions(policy.source)
        return controller

    def react(
        self,
        frame: str,
        rules: list[Rule] | None = None,
        seconds: float = 3,
        fps: int = 15,
        policy: Policy | None = None,
        dry_run: bool = False,
        start_keys: list[str] | None = None,
        start_click: list[int] | None = None,
    ):
        """本地实时控制，使用原图坐标。rules 固定像素按键或 policy 跟踪，二选一。target/reference 用 rgb 或初始图 template 矩形，region 限搜索范围。detect 只检测，point 移动鼠标，click_once 点击一次，follow 比较目标和参考或 anchor，负/正偏差按 negative/positive 键。program 用 transitions 从 state=0 开始，按序匹配目标所在 zone 和偏差 when，按 keys 后切换 next_state，省略 next_state 则结束。先 dry_run 预览。"""
        background = self.jobs.owner()
        def cancelled():
            return self.stop.is_set() or self.paused.is_set() or self.child_cancel.is_set() or self.monitor_gaps != self.batch_generation or (
                background and (self.jobs.state != "running" or self.jobs.update is not None)
            )

        with self.batch(frame), HeldKeys(_ctrl().native.keyboard, self.check, cancelled) as held:
            if not dry_run and "repocoder 工作台" in str(_ctrl().native.title(self.hwnd)).casefold():
                raise ValueError("工作台不允许实时输入")
            if (
                not 0 < seconds <= (300 if background else 15)
                or not 1 <= fps <= 30
                or (policy is None) == (not rules)
                or len(rules or []) > 32
            ):
                raise ValueError("需要 policy 或 1–32 条规则、1–30 FPS、最多 15 秒")
            rules = rules or []
            for r in rules:
                self.point(r.x, r.y)
                if any(k < 0 or k > 255 for k in r.rgb) or (not r.stop and not r.keys):
                    raise ValueError("检查 RGB 和按键")
                for k in r.keys:
                    _ctrl().native.keycode(k)
            if start_keys:
                if len(start_keys) > 4:
                    raise ValueError("start_keys 最多 4 个按键")
                for k in start_keys:
                    _ctrl().native.keycode(k)
            controller = self.compile_policy(policy) if policy else None
            self.initial = self.baseline
            self.recording = []
            max_samples = min(
                24, 48_000_000 // (4 * self.initial.width * self.initial.height)
            )
            next_event = 0
            self.stream.rate(fps, seconds + 3)
            start = _ctrl().monotonic()
            end = start + seconds
            latencies = []
            decisions = []
            trace = []
            last_trace_pos = None
            last_trace_act = None
            lost = False
            static_anchor = None
            ref_anchor = None
            static_since = start
            static_warned = False
            hits = [0] * len(rules)
            seen = sent = proposed = skipped = 0
            after = last_seen = start
            stats = {"matches": hits, "dry_run": dry_run, "reason": "duration"}
            if (start_click or start_keys) and not dry_run:
                self.check()
                self.pending_readback = True
                if start_click:
                    self.play(_ctrl().Action(kind="click", x=int(start_click[0]), y=int(start_click[1])), tracked=True)
                    stats["start_click"] = [int(start_click[0]), int(start_click[1])]
                if start_keys:
                    self.play(_ctrl().Action(kind="keys", keys=list(start_keys)), tracked=True)
                    stats["start_keys"] = list(start_keys)
                after = last_seen = _ctrl().monotonic()
            while _ctrl().monotonic() < end:
                self.guard_control()
                if cancelled():
                    held.release()
                running, new_policy = self.jobs.tick(self.stop, end)
                if not running:
                    stats["reason"] = "stopped"
                    break
                if new_policy:
                    held.release()
                    controller = self.compile_policy(new_policy)
                    policy = new_policy
                    after = last_seen = _ctrl().monotonic()
                    self.jobs.emit("updated")
                try:
                    sample = self.stream.read(
                        after, timeout=min(2, max(0, end - _ctrl().monotonic()))
                    )
                except TimeoutError:
                    if _ctrl().monotonic() < end:
                        raise
                    break
                after = sample.started
                deciding = _ctrl().monotonic()
                seen += 1
                sample_interval = min(0.18, seconds / max(1, max_samples))
                if not self.recording or sample.started - self.recording[-1].started >= sample_interval:
                    self.recording.append(sample)
                    if len(self.recording) > max_samples:
                        self.recording.pop(0)
                action = None
                step = None
                if controller:
                    state, proposal = controller.decide(sample.image, sample.started)
                    if self.jobs.owner() and sample.started >= next_event:
                        self.jobs.emit(
                            "tracking", seen=seen, detection=state, executed=sent
                        )
                        next_event = sample.started + 0.5
                    decisions.append(1000 * (_ctrl().monotonic() - deciding))
                    if (state is None) != lost:
                        lost = state is None
                        if background:
                            if lost and controller.last_miss:
                                self.jobs.emit("lost", seen=seen, detail=controller.last_miss)
                            else:
                                self.jobs.emit("lost" if lost else "reacquired", seen=seen)
                    if state is None:
                        if last_trace_act != "lost":
                            trace.append({"t": round(_ctrl().monotonic() - start, 2), "lost": controller.last_miss})
                            last_trace_act = "lost"
                        held.release()
                        static_anchor = None
                        ref_anchor = None
                        static_warned = False
                        if _ctrl().monotonic() - last_seen >= policy.lost_ms / 1000:
                            stats["reason"] = "target_lost"
                            break
                        continue
                    now_t = _ctrl().monotonic()
                    last_seen = now_t
                    stats["last_detection"] = state
                    tgt = state.get("target")
                    rpos = state.get("ref_pos")
                    if tgt and policy.mode in ("follow", "python") and not dry_run:
                        tgt_moved = (
                            static_anchor is None
                            or abs(tgt[0] - static_anchor[0]) > 2
                            or abs(tgt[1] - static_anchor[1]) > 2
                        )
                        ref_moved = bool(
                            rpos
                            and (
                                ref_anchor is None
                                or abs(rpos[0] - ref_anchor[0]) > 2
                                or abs(rpos[1] - ref_anchor[1]) > 2
                            )
                        )
                        if tgt_moved or (ref_moved and controller.target.last_candidates <= 1):
                            static_anchor = tgt
                            ref_anchor = rpos
                            static_since = now_t
                            static_warned = False
                        elif not static_warned and now_t - static_since >= 2.0:
                            static_warned = True
                            if background:
                                self.jobs.emit(
                                    "static_lock",
                                    seen=seen,
                                    target=tgt,
                                    ref_pos=rpos,
                                    candidates=controller.target.last_candidates,
                                )
                            stats["reason"] = "static_lock"
                            stats["hint"] = "目标与参考物连续 2 秒未移动（可能已撞墙/失败弹窗或结束），已自动停止；请查看 trace 复盘死因并观察当前画面。"
                            break
                    if state.get("action") == 2:
                        stats["reason"] = "program_complete"
                        break
                    if policy.mode == "program":
                        step = controller.transition(state, _ctrl().monotonic())
                        if step and step.keys:
                            proposal = {
                                "kind": "keys",
                                "keys": step.keys,
                                "ms": policy.hold_ms,
                            }
                    if proposal:
                        action = _ctrl().Action(**proposal)
                    cur_act = action.keys if (action and action.kind == "keys") else (state.get("action") if isinstance(state, dict) else None)
                    cur_pos = (tuple(rpos) if rpos else tuple(tgt)) if (rpos or tgt) else None
                    moved_far = (
                        last_trace_pos is None
                        or (cur_pos is not None and (abs(cur_pos[0] - last_trace_pos[0]) >= 18 or abs(cur_pos[1] - last_trace_pos[1]) >= 18))
                    )
                    if seen == 1 or cur_act != last_trace_act or moved_far:
                        entry = {"t": round(now_t - start, 2), "target": list(tgt) if tgt else None, "action": cur_act}
                        if rpos:
                            entry["ref"] = list(rpos)
                        if controller.heading != (0, 0):
                            entry["dir"] = [controller.heading[0], controller.heading[1]]
                        if "obs_count" in state:
                            entry["obs"] = state["obs_count"]
                        trace.append(entry)
                        if len(trace) > 30:
                            trace = trace[-20:]
                        last_trace_pos = cur_pos
                        last_trace_act = cur_act
                else:
                    for i, r in enumerate(rules):
                        pixel = sample.image.getpixel((r.x, r.y))
                        if max(abs(a - b) for a, b in zip(pixel, r.rgb)) <= r.tolerance:
                            hits[i] += 1
                            if r.stop:
                                stats.update(stop_rule=i, reason="stop_rule")
                            else:
                                action = _ctrl().Action(kind="keys", keys=r.keys, ms=r.hold_ms)
                            break
                    if "stop_rule" in stats:
                        break
                if self.jobs.owner() and (
                    self.jobs.state != "running" or self.jobs.update
                ):
                    continue
                if (action or step) and (
                    _ctrl().monotonic() - sample.started > 0.15 or _ctrl().monotonic() >= end
                ):
                    held.release()
                    skipped += 1
                    continue
                if not action:
                    held.release()
                if action:
                    latencies.append(1000 * (_ctrl().monotonic()-sample.started))
                    proposed += 1
                    stats["last_proposal"] = action.model_dump(
                        include={"kind", "x", "y", "keys"}
                    )
                    if not dry_run:
                        if self.jobs.owner() and self.jobs.state == "stopping":
                            stats["reason"] = "stopped"
                            break
                        try:
                            self.check()
                            self.pending_readback = True
                            if action.kind == "keys" and policy and policy.mode in ("follow", "python"):
                                if not held.hold([_ctrl().native.keycode(k) for k in action.keys], action.ms):
                                    if self.jobs.owner() and self.jobs.state == "stopping":
                                        stats["reason"] = "stopped"
                                        break
                                    continue
                            else:
                                held.release()
                                self.play(action, tracked=True)
                                after = _ctrl().monotonic()
                            sent += 1
                        except RuntimeError as exc:
                            if "后台控制已停止" in str(exc):
                                stats["reason"] = "stopped"
                                break
                            raise
                    if action.kind == "click":
                        stats["reason"] = "click_once"
                        break
                if step:
                    controller.commit(step, _ctrl().monotonic())
                    stats["transitions"] = stats.get("transitions", 0) + 1
                    stats["last_state"] = controller.state
                    if controller.state is None:
                        stats["reason"] = "program_complete"
                        break
            held.release()
            elapsed = _ctrl().monotonic() - start
            if trace:
                stats["trace"] = trace[-15:]
            if controller and controller.multi_candidate_seen:
                stats["multi_candidates"] = True
            if controller and controller.last_miss and (stats["reason"] == "target_lost" or stats.get("last_detection") is None):
                miss = controller.last_miss
                stats["diagnostics"] = miss
                if miss["target_found"] and not miss["reference_found"]:
                    stats["hint"] = "已检出 target，但未检出 reference（挡板/参考物）。请重点修正 reference.region 或 reference.rgb，不要盲调 target。"
                elif not miss["target_found"] and miss["reference_found"]:
                    stats["hint"] = "已检出 reference，但未检出 target（目标）。请检查 target.region、target.rgb，或确认游戏已开始且无待机遮罩。"
                else:
                    stats["hint"] = "target 与 reference 均未检出。请确认游戏已开始（无待机遮罩），并用 observe(mode='geometry', blobs=[...]) 或 points 采样原图真实颜色与区域。"
            if decisions:
                from math import ceil
                stats["decision_p95_ms"] = round(sorted(decisions)[ceil(.95*len(decisions))-1], 2)
            if latencies:
                # Capture start to proposal, not display-to-effect latency.
                from math import ceil
                stats["proposal_p95_ms"] = round(sorted(latencies)[ceil(.95*len(latencies))-1], 2)
            self.journal.event(
                "react",
                decision_p95_ms=stats.get("decision_p95_ms"),
                proposal_p95_ms=stats.get("proposal_p95_ms"),
                last_detection=stats.get("last_detection"),
                stale=skipped,
                frames=seen,
                executed=sent,
                reason=stats["reason"],
                dry_run=dry_run,
                elapsed=elapsed,
            )
            return dict(
                **stats,
                frames=seen,
                replay_samples=len(self.recording),
                elapsed=round(elapsed, 3),
                processed_fps=round(seen / max(0.001, elapsed), 1),
                executed=sent,
                proposed=proposed,
                skipped_stale=skipped,
                verified=False,
            )
