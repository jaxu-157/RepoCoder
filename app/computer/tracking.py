"""Compile model-supplied tracking policies without evaluating Python."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Box = tuple[int, int, int, int]


def validate_box(box, size):
    a, b, c, d = box
    if not (0 <= a < c <= size[0] and 0 <= b < d <= size[1]):
        raise ValueError("检测区域超出原图")
    return box


def difference(before, after, region=None):
    import cv2
    import numpy as np

    if region:
        before = before.crop(validate_box(region, before.size))
        after = after.crop(region)
    delta = cv2.absdiff(np.asarray(before), np.asarray(after))
    return float((delta.max(axis=2) > 25).mean())


class Target(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rgb: tuple[int, int, int] | None = None
    tolerance: int = Field(15, ge=0, le=100)
    min_area: int = Field(8, ge=1)
    template: Box | None = None
    score: float = Field(0.9, ge=0.6, le=1)
    region: Box | None = None

    @model_validator(mode="after")
    def valid(self):
        if (self.rgb is None) == (self.template is None):
            raise ValueError("目标须指定 rgb 或 template，二选一")
        if self.rgb and any(c < 0 or c > 255 for c in self.rgb):
            raise ValueError("RGB 必须在 0–255 之间")
        return self


class Transition(BaseModel):
    model_config = ConfigDict(extra="forbid")
    state: int = Field(0, ge=0, le=31)
    zone: Box | None = None
    when: Literal["seen", "negative", "positive", "aligned"] = "seen"
    keys: list[str] = Field(default_factory=list, max_length=4)
    next_state: int | None = Field(None, ge=0, le=31)
    cooldown_ms: int = Field(80, ge=0, le=2000)


_DIRECT_KEYS = frozenset(
    {"up", "down", "left", "right", "w", "a", "s", "d", "space", "enter"}
)


class Policy(BaseModel):
    """Generated per task. Coordinates always use the unscaled observation."""

    model_config = ConfigDict(extra="forbid")
    target: Target = Field(
        ...,
        description="主目标（如球、食物或待追踪色块），底层 OpenCV 每帧自动提取其中心 (x, y) 与速度 (vx, vy)",
    )
    reference: Target | None = Field(
        None,
        description="参考/受控目标（如挡板、蛇头或玩家角色），底层自动提取 (ref_x, ref_y)、(rvx, rvy) 与持续朝向 (head_dx, head_dy)",
    )
    obstacles: Target | None = Field(
        None,
        description="障碍物目标（单个 Target，如蛇身或墙壁色块），底层自动提取所有连通块列表 obstacles=[[cx,cy,x1,y1,x2,y2], ...]",
    )
    axis: Literal["x", "y"] = "x"
    anchor: int | None = None
    lead_ms: int = Field(0, ge=0, le=150)
    deadband: int = Field(5, ge=0)
    negative: list[str] = Field(default_factory=lambda: ["left"], max_length=4)
    positive: list[str] = Field(default_factory=lambda: ["right"], max_length=4)
    keys_map: dict[str, list[str]] = Field(default_factory=dict, max_length=12)
    hold_ms: int = Field(30, ge=1, le=300)
    mode: Literal["follow", "point", "click_once", "detect", "program", "python"] = (
        "detect"
    )
    source: str = Field(
        "",
        max_length=6000,
        description=(
            "仅 mode='python' 使用，须定义 def decide():（可写辅助函数）。内置变量: x,y,vx,vy,dt,ref,ref_x,ref_y,rvx,rvy,"
            "head_dx,head_dy,ref_moved,reg_x1,reg_y1,reg_x2,reg_y2,error,dx,dy,width,height,obstacles,state"
            "（注意 ref/ref_x/ref_y 是数值不是像素采样函数；多目标/障碍请配 target/reference/obstacles）。"
            "支持标准 Python（dict/set/list 方法、推导式、while、lambda、辅助函数，并预置 math、deque、heapq；禁止 import、文件/网络 IO 和双下划线属性）。"
            "返回 -1/0/1/2 或方向键名 'up'/'down'/'left'/'right'/'w'/'a'/'s'/'d'/'space'/''/'stop'。"
        ),
    )
    transitions: list[Transition] = Field(default_factory=list, max_length=32)
    lost_ms: int = Field(600, ge=50, le=5000)


class Detector:
    def __init__(self, target, initial):
        import numpy as np

        self.target = target
        self.area = validate_box(target.region or (0, 0, *initial.size), initial.size)
        self.last = None
        self.prev_mask = None
        self.last_candidates = 0
        self.static_frames = 0
        if target.template:
            patch = initial.crop(validate_box(target.template, initial.size))
            a, b, c, d = self.area
            if not (3 <= patch.width <= c - a and 3 <= patch.height <= d - b):
                raise ValueError("模板应至少为 3×3 且不大于搜索区域")
            self.patch = np.array(patch)
            if self.patch.std(axis=(0, 1)).max() < 3:
                raise ValueError("模板缺少纹理，请使用 RGB 目标")

    def find(self, image):
        import cv2
        import numpy as np

        a, b = self.area[:2]
        source = np.asarray(image.crop(self.area))
        t = self.target
        if t.template:
            scores = cv2.matchTemplate(source, self.patch, cv2.TM_CCOEFF_NORMED)
            _, score, _, (x, y) = cv2.minMaxLoc(scores)
            if score < t.score:
                return None
            h, w = self.patch.shape[:2]
            # Refuse indistinguishable template hits at different locations.
            scores[
                max(0, y - h // 2) : y + h // 2 + 1, max(0, x - w // 2) : x + w // 2 + 1
            ] = -1
            if scores.max() >= score - 0.02:
                return None
            return a + x + w // 2, b + y + h // 2
        low = tuple(max(0, k - t.tolerance) for k in t.rgb)
        high = tuple(min(255, k + t.tolerance) for k in t.rgb)
        mask = cv2.inRange(source, low, high)
        _, labels, stats, centers = cv2.connectedComponentsWithStats(mask, connectivity=8)
        ids = np.flatnonzero(stats[1:, cv2.CC_STAT_AREA] >= t.min_area) + 1
        self.last_candidates = int(len(ids))
        if not len(ids):
            self.prev_mask = mask
            return None
        pool = ids
        if len(ids) >= 2 and self.prev_mask is not None and self.prev_mask.shape == mask.shape:
            changed = cv2.bitwise_xor(mask, self.prev_mask)
            moving = [
                cid for cid in ids
                if int(np.count_nonzero(changed[labels == cid])) >= max(3, int(stats[cid, cv2.CC_STAT_AREA] * 0.05))
            ]
            if moving:
                pool = np.array(moving, dtype=ids.dtype)
        self.prev_mask = mask
        if self.last is None:
            index = pool[np.argmax(stats[pool, cv2.CC_STAT_AREA])]
        else:
            index = pool[np.argmin(((centers[pool] - self.last) ** 2).sum(axis=1))]
        chosen = centers[index]
        if self.last is not None and float(((chosen - self.last) ** 2).sum()) <= 2.25:
            self.static_frames += 1
        else:
            self.static_frames = 0
        self.last = chosen
        return a + int(self.last[0]), b + int(self.last[1])

    def find_all(self, image, limit=48):
        import cv2
        import numpy as np

        t = self.target
        if t.template:
            hit = self.find(image)
            return [[hit[0], hit[1], hit[0], hit[1], hit[0], hit[1]]] if hit else []
        a, b = self.area[:2]
        source = np.asarray(image.crop(self.area))
        low = tuple(max(0, k - t.tolerance) for k in t.rgb)
        high = tuple(min(255, k + t.tolerance) for k in t.rgb)
        mask = cv2.inRange(source, low, high)
        _, _, stats, centers = cv2.connectedComponentsWithStats(mask, connectivity=8)
        ids = np.flatnonzero(stats[1:, cv2.CC_STAT_AREA] >= t.min_area) + 1
        if not len(ids):
            return []
        order = ids[np.argsort(-stats[ids, cv2.CC_STAT_AREA])[:limit]]
        items = []
        for cid in order:
            x1 = a + int(stats[cid, cv2.CC_STAT_LEFT])
            y1 = b + int(stats[cid, cv2.CC_STAT_TOP])
            w = int(stats[cid, cv2.CC_STAT_WIDTH])
            h = int(stats[cid, cv2.CC_STAT_HEIGHT])
            cx = a + int(centers[cid][0])
            cy = b + int(centers[cid][1])
            items.append([cx, cy, x1, y1, x1 + w, y1 + h])
        return items


class Controller:
    def __init__(self, policy, initial):
        self.policy = policy
        if bool(policy.source) != (policy.mode == "python"):
            raise ValueError("只有 python 模式使用 source")
        self.previous = None
        self.prev_ref = None
        self.heading = (0, 0)
        self.worker = None
        self.state = 0
        self.cooldown = 0
        self.last_miss = None
        self.multi_candidate_seen = False
        self.steps = {}
        if bool(policy.transitions) != (policy.mode == "program"):
            raise ValueError("program 需要提供 transitions，仅该模式使用状态转换")
        for step in policy.transitions:
            if step.zone:
                validate_box(step.zone, initial.size)
            self.steps.setdefault(step.state, []).append(step)
        if self.steps and (
            0 not in self.steps
            or any(
                s.next_state is not None and s.next_state not in self.steps
                for s in policy.transitions
            )
        ):
            raise ValueError("程序应从状态 0 开始，转移目标必须存在")
        self.target = Detector(policy.target, initial)
        self.ref = Detector(policy.reference, initial) if policy.reference else None
        self.obstacles = Detector(policy.obstacles, initial) if policy.obstacles else None
        self.axis = int(policy.axis == "y")
        self.anchor = policy.anchor
        if self.anchor is None:
            self.anchor = initial.size[self.axis] // 2
        if not 0 <= self.anchor < initial.size[self.axis]:
            raise ValueError("固定参考点超出截图")
        if self.ref and (
            policy.anchor is not None
            or policy.mode not in ("follow", "program", "python")
        ):
            raise ValueError(
                "动态参考仅用于 follow、python 或 program，不能同时设置 anchor"
            )

    def transition(self, observation, now):
        """Select a step. Commit its transition only after the input was accepted."""
        if now < self.cooldown:
            return None
        x, y = observation["target"]
        error = observation["error"]
        direction = (
            "aligned"
            if abs(error) <= self.policy.deadband
            else ("negative" if error < 0 else "positive")
        )
        for step in self.steps[self.state]:
            if step.zone:
                a, b, c, d = step.zone
                if not (a <= x < c and b <= y < d):
                    continue
            if step.when in ("seen", direction):
                return step
        return None

    def commit(self, step, now):
        self.state = step.next_state
        self.cooldown = now + step.cooldown_ms / 1000

    def decide(self, image, stamp=0):
        target = self.target.find(image)
        p = self.policy
        reference = self.ref.find(image) if self.ref else None
        if self.target.last_candidates > 1:
            self.multi_candidate_seen = True
        if target is None or (self.ref and reference is None):
            self.last_miss = {
                "target_found": target is not None,
                "reference_found": (reference is not None) if self.ref else True,
                "target": target,
                "reference": reference,
            }
            self.previous = None
            self.prev_ref = None
            self.heading = (0, 0)
            return None, None
        self.last_miss = None
        observation = {"target": target}
        if p.mode == "detect":
            return observation, None
        if p.mode not in ("follow", "program", "python"):
            return observation, {
                "kind": "move" if p.mode == "point" else "click",
                "x": target[0],
                "y": target[1],
            }
        ref = reference[self.axis] if reference else self.anchor
        error = target[self.axis] - ref
        observation.update(reference=ref, error=error)
        if reference:
            observation["ref_pos"] = list(reference)
        if p.mode == "follow" and p.lead_ms:
            previous = self.previous
            self.previous = error, stamp
            if previous and .005 <= stamp - previous[1] <= .2:
                velocity = (error - previous[0]) / (stamp - previous[1])
                limit = image.size[self.axis] * .1
                error += max(-limit, min(limit, velocity * p.lead_ms / 1000))
                observation["predicted_error"] = round(error, 2)
        if p.mode == "python":
            x, y = target
            px, py, last = self.previous or (x, y, stamp)
            self.previous = x, y, stamp
            dt = max(0.001, stamp - last)
            ref_x = reference[0] if reference else (self.anchor if self.axis == 0 else image.width // 2)
            ref_y = reference[1] if reference else (self.anchor if self.axis == 1 else image.height // 2)
            prx, pry, rlast = self.prev_ref or (ref_x, ref_y, stamp)
            self.prev_ref = ref_x, ref_y, stamp
            rdt = max(0.001, stamp - rlast)
            md_x = ref_x - prx
            md_y = ref_y - pry
            ref_moved = 1 if (abs(md_x) >= 3 or abs(md_y) >= 3) else 0
            if ref_moved:
                if abs(md_x) >= abs(md_y):
                    self.heading = (1 if md_x > 0 else -1, 0)
                else:
                    self.heading = (0, 1 if md_y > 0 else -1)
            reg_x1, reg_y1, reg_x2, reg_y2 = self.ref.area if self.ref else self.target.area
            obs = self.obstacles.find_all(image) if self.obstacles else []
            verdict = self.worker.ask(
                {
                    "x": x,
                    "y": y,
                    "vx": (x - px) / dt,
                    "vy": (y - py) / dt,
                    "dt": dt,
                    "ref": ref,
                    "ref_x": ref_x,
                    "ref_y": ref_y,
                    "rvx": md_x / rdt,
                    "rvy": md_y / rdt,
                    "head_dx": self.heading[0],
                    "head_dy": self.heading[1],
                    "ref_moved": ref_moved,
                    "reg_x1": reg_x1,
                    "reg_y1": reg_y1,
                    "reg_x2": reg_x2,
                    "reg_y2": reg_y2,
                    "error": error,
                    "dx": x - ref_x,
                    "dy": y - ref_y,
                    "width": image.width,
                    "height": image.height,
                    "obstacles": obs,
                }
            )
            observation.update(verdict)
            if obs:
                observation["obs_count"] = len(obs)
            direction = verdict["action"]
            if direction in (2, "stop"):
                observation["action"] = 2
                return observation, None
            if isinstance(direction, str):
                if direction == "":
                    keys = []
                elif direction in p.keys_map:
                    keys = p.keys_map[direction]
                elif direction in _DIRECT_KEYS:
                    keys = [direction]
                else:
                    raise ValueError(
                        f"未知按键动作 {direction!r}，请返回 up/down/left/right/w/a/s/d/space/enter/''/'stop' 或在 keys_map 中声明"
                    )
            else:
                keys = (
                    p.negative if direction == -1 else p.positive if direction == 1 else []
                )
            return observation, {
                "kind": "keys",
                "keys": keys,
                "ms": p.hold_ms,
            } if keys else None
        if p.mode == "program" or abs(error) <= p.deadband:
            return observation, None
        keys = p.negative if error < 0 else p.positive
        return observation, {
            "kind": "keys",
            "keys": keys,
            "ms": p.hold_ms,
        } if keys else None
