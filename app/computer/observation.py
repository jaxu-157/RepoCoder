"""Desktop perception: UIA, OCR, vision, geometry blobs/panels, and template matching."""

import secrets
import sqlite3
from typing import Literal

from app.computer import controls, grounding, readback, targets, vision
from app.computer.frames import Frames
from app.computer.tracking import Target


def _ctrl():
    from app.computer import controller

    return controller


class ObservationMixin:
    def recognize(self, image, *, refresh=False):
        import hashlib
        key = None
        if not refresh and hasattr(image, "size") and hasattr(image, "tobytes"):
            try:
                key = (id(vision.recognize), image.size, hashlib.sha256(image.convert("RGB").tobytes()).digest())
                cached = self._ocr_cache.get(key)
                if cached is not None:
                    return [dict(item) for item in cached]
            except Exception:
                key = None
        items = vision.recognize(image, worker=self.ocr)
        if key is not None and isinstance(items, list):
            if len(self._ocr_cache) >= 8:
                self._ocr_cache.pop(next(iter(self._ocr_cache)))
            self._ocr_cache[key] = [dict(item) for item in items]
        return items

    def observe(
        self,
        mode: Literal[
            "auto", "ocr", "vision", "both", "geometry", "uia", "ground", "marked"
        ] = "ocr",
        question: str = "描述当前界面和可操作元素",
        region: tuple[int, int, int, int] | None = None,
        points: list[tuple[int, int]] | None = None,
        blobs: list[Target] | None = None,
        incremental: bool = False,
        refresh: bool = False,
        compact: bool = True,
        expected_lines: list[str] | None = None,
        focus_hwnd: int | None = None,
    ):
        """观察前台。可传窗口列表中的 focus_hwnd 先聚焦再观察。auto 优先 UIA，缺文字时补本地 OCR。核对文字用 mode=ocr 和 expected_lines 按序比较关键内容行，忽略横向空格，不推断格式。ground 融合控件、OCR、轮廓，按 id 操作。incremental 只返回变化，refresh 完整刷新。marked 将编号截图发给视觉服务。uia 优先，默认精简返回控件、名称和短 ref。compact=false 查看原始坐标与完整控件树。region 为窗口内左上右下，points 为区域内采样点；blobs 支持本地按 RGB 批量定位色块中心、包围盒与面积（返回窗口原图坐标，优先配合 mode='geometry' 在 ~15ms 内本地完成，勿配慢速 mode='both'/'vision'）。vision 和 both 也会发送截图。"""
        with self.access():
            started = _ctrl().monotonic()
            generation = self.monitor_gaps
            if expected_lines is not None and mode not in ("ocr", "both"):
                raise ValueError("expected_lines 用于 ocr 或 both")
            self.discard()
            if self.needs_observation:
                refresh, incremental = True, False
            if focus_hwnd is not None and focus_hwnd != _ctrl().native.foreground():
                if focus_hwnd not in {w["id"] for w in _ctrl().native.windows()}:
                    raise ValueError("目标窗口已消失，请重新列出")
                self.guard_control()
                _ctrl().native.focus(focus_hwnd, "focus")
                self.journal.event("window", action="focus", hwnd=focus_hwnd)
            hwnd = _ctrl().native.foreground()
            if focus_hwnd is not None and hwnd != focus_hwnd:
                raise RuntimeError("目标窗口未聚焦，取消观察")
            rect = _ctrl().native.bounds(hwnd)
            dpi = _ctrl().native.dpi(hwnd)
            left, top, right, bottom = rect
            a, b, c, d = region or (0, 0, right - left, bottom - top)
            if not (0 <= a < c <= right - left and 0 <= b < d <= bottom - top):
                raise ValueError("截图区域越界")
            box = (left + a, top + b, left + c, top + d)
            self.hwnd, self.rect, self.dpi, self.box = hwnd, rect, dpi, box
            self.identity = _ctrl().native.identity(hwnd)
            self.menus = _ctrl().native.menus(hwnd)
            self.stream = Frames(_ctrl().native, box, self.check)
            self.stream.rate(20, 60)
            fallback = False
            uia_started = _ctrl().monotonic()
            if mode in ("uia", "auto", "ground", "marked"):
                try:
                    self.nodes = controls.inspect(hwnd, box, worker=self.uia)
                except RuntimeError:
                    fallback = True
            uia_ms = round(1000*(_ctrl().monotonic()-uia_started), 2) if mode in ("uia","auto","ground","marked") else 0
            sample = self.stream.read(after=_ctrl().monotonic() if self.nodes else 0)
            shot = sample.image
            self.baseline = shot
            if _ctrl().native.bounds(hwnd) != rect or self.stop.is_set():
                raise RuntimeError("截图时窗口已改变或操作被停止")
            token = secrets.token_hex(8)
            result = {
                "frame": token,
                "capture_ms": sample.capture_ms,
                "hwnd": hwnd,
                "dpi": dpi,
                "origin": [box[0], box[1]],
                "size": list(shot.size),
                "vision_configured": vision.configured(),
            }
            if isinstance(self.menus,list) and self.menus:
                result["popup_hint"] = "应用菜单已弹出，优先 OCR 核对菜单项，勿点击被遮挡的底层控件。"
                result["popup_boxes"] = [[x-box[0],y-box[1],r-box[0],b-box[1]] for _,x,y,r,b in self.menus]
            local_start = _ctrl().monotonic()
            if mode in ("uia", "auto"):
                result["controls"] = targets.compact(self.nodes) if compact else self.nodes
                if not result["controls"] or (mode == "auto" and not any(
                    n["name"].strip() and n["role"] in ("TextControl", "EditControl", "DocumentControl")
                    and n.get("parent") not in {b["ref"] for b in self.nodes if b["role"] in targets.BUTTONS}
                    for n in self.nodes
                )):
                    result["ocr"] = self.recognize(shot)
                    fallback = True
            if fallback:
                result["fallback"] = "uia_to_ocr"
            if mode in ("ground", "marked"):
                self.elements, detail = self.ground.scan(
                    (hwnd, self.identity, box, dpi),
                    shot,
                    self.nodes,
                    self.recognize,
                    incremental=incremental,
                    force=refresh,
                )
                result.update(detail)
            if points:
                if len(points) > 64:
                    raise ValueError("最多 64 个采样点")
                resolved_points = []
                w_img, h_img = c - a, d - b
                for x, y in points:
                    if 0 <= x < w_img and 0 <= y < h_img:
                        resolved_points.append((x, y))
                    elif region and a <= x < c and b <= y < d:
                        resolved_points.append((x - a, y - b))
                    else:
                        raise ValueError(
                            f"采样点 ({x}, {y}) 超出范围：当前图尺寸 {w_img}x{h_img}，原点 ({a}, {b})"
                        )
                result["pixels"] = [shot.getpixel(p) for p in resolved_points]
            if blobs:
                if len(blobs) > 8:
                    raise ValueError("最多 8 组色块查询")
                import cv2
                import numpy as np

                w_img, h_img = c - a, d - b
                arr = np.asarray(shot)
                blob_results = []
                for spec in blobs:
                    if spec.rgb is None:
                        raise ValueError("blobs 仅支持 rgb 目标")
                    if spec.region:
                        rx1, ry1, rx2, ry2 = spec.region
                        if 0 <= rx1 < rx2 <= w_img and 0 <= ry1 < ry2 <= h_img:
                            sub_box = (rx1, ry1, rx2, ry2)
                        elif region and a <= rx1 < rx2 <= c and b <= ry1 < ry2 <= d:
                            sub_box = (rx1 - a, ry1 - b, rx2 - a, ry2 - b)
                        else:
                            raise ValueError(
                                f"blobs 检测区域 {spec.region} 超出当前图范围 {w_img}x{h_img}（原点 {a},{b}）"
                            )
                    else:
                        sub_box = (0, 0, w_img, h_img)
                    sx1, sy1, sx2, sy2 = sub_box
                    patch = arr[sy1:sy2, sx1:sx2]
                    low = tuple(max(0, k - spec.tolerance) for k in spec.rgb)
                    high = tuple(min(255, k + spec.tolerance) for k in spec.rgb)
                    mask = cv2.inRange(patch, low, high)
                    _, _, stats, centers = cv2.connectedComponentsWithStats(mask, connectivity=8)
                    ids = np.flatnonzero(stats[1:, cv2.CC_STAT_AREA] >= spec.min_area) + 1
                    order = ids[np.argsort(-stats[ids, cv2.CC_STAT_AREA])[:32]]
                    items = []
                    for cid in order:
                        bx1 = a + sx1 + int(stats[cid, cv2.CC_STAT_LEFT])
                        by1 = b + sy1 + int(stats[cid, cv2.CC_STAT_TOP])
                        bw = int(stats[cid, cv2.CC_STAT_WIDTH])
                        bh = int(stats[cid, cv2.CC_STAT_HEIGHT])
                        cx = a + sx1 + int(centers[cid][0])
                        cy = b + sy1 + int(centers[cid][1])
                        items.append(
                            {
                                "center": [cx, cy],
                                "box": [bx1, by1, bx1 + bw, by1 + bh],
                                "area": int(stats[cid, cv2.CC_STAT_AREA]),
                            }
                        )
                    blob_results.append(
                        {
                            "rgb": list(spec.rgb),
                            "tolerance": spec.tolerance,
                            "count": int(len(ids)),
                            "items": items,
                        }
                    )
                result["blobs"] = blob_results
            if mode == "geometry":
                import cv2
                import numpy as np

                w_img, h_img = c - a, d - b
                gray = cv2.cvtColor(np.asarray(shot), cv2.COLOR_RGB2GRAY)
                edges = cv2.Canny(gray, 25, 80)
                edges = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
                contours, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
                raw_panels = []
                full_area = max(1, w_img * h_img)
                for cnt in contours:
                    px, py, pw, ph = cv2.boundingRect(cnt)
                    p_area = pw * ph
                    if pw < 160 or ph < 120 or p_area > 0.92 * full_area:
                        continue
                    c_area = cv2.contourArea(cnt)
                    peri = cv2.arcLength(cnt, True)
                    box_peri = 2 * (pw + ph)
                    if c_area / p_area >= 0.72 or (0.75 * box_peri <= peri <= 1.25 * box_peri):
                        raw_panels.append((p_area, [a + px, b + py, a + px + pw, b + py + ph], [pw, ph]))
                raw_panels.sort(key=lambda item: -item[0])
                panels = []
                for p_area, p_box, p_size in raw_panels:
                    if any(all(abs(p_box[i] - ex["box"][i]) <= 8 for i in range(4)) for ex in panels):
                        continue
                    panels.append({"box": p_box, "size": p_size, "area": int(p_area)})
                    if len(panels) >= 8:
                        break
                result["panels"] = panels
            if mode in ("ocr", "both"):
                result["ocr"] = self.recognize(shot, refresh=refresh)
                if expected_lines is not None:
                    result["readback"] = readback.compare_lines(result["ocr"], expected_lines)
            remote_start = _ctrl().monotonic()
            if mode in ("vision", "both", "marked"):
                self.guard_control()
                if self.stop.is_set() or _ctrl().native.bounds(hwnd) != rect:
                    raise RuntimeError("已停止或窗口已改变，取消发送截图")
                if mode == "marked":
                    shot = grounding.annotated(shot, self.elements)
                    question = "请使用图上的数字编号定位元素。" + question
                self.check()
                if mode == "marked" and incremental and not result["refresh"]:
                    crop = result["changed_region"]
                    if crop:
                        result["detail_vision"] = self.vision.describe(
                            shot.crop(crop), question
                        )
                        result["detail_vision"]["region"] = crop
                    result["instruction"] = (
                        "局部图只能使用 element_id，禁止直接使用局部坐标"
                    )
                else:
                    try:
                        v_question = (
                            f"本图裁剪自窗口原图区域 [{a}, {b}, {c}, {d}]（左上角对应窗口坐标 ({a}, {b})）。{question}"
                            if region
                            else question
                        )
                        result["vision"] = self.vision.describe(shot, v_question)
                        if region:
                            result["vision"]["window_origin"] = [a, b]
                    except (RuntimeError, ValueError):
                        if not result.get("ocr") and not result.get("elements"):
                            raise
                        result["vision_error"] = "远程识别不可用，保留本地观察。仅按实际证据核对。"
            if (
                _ctrl().native.bounds(hwnd) != rect
                or self.stop.is_set()
                or _ctrl().native.dpi(hwnd) != dpi
            ):
                raise RuntimeError("观察期间窗口已改变或操作被停止")
            self.guard_control()
            if generation != self.monitor_gaps:
                raise RuntimeError("观察期间监听曾延迟，请重新观察")
            if not incremental or result.get("refresh"):
                self.needs_observation = False
                if mode != "geometry" and any(result.get(k) for k in ("controls","ocr","elements","vision")):
                    self.pending_readback = False
                    self.observed = True
            self.stream.rate(5, 45, idle=True)
            self.journal.event(
                "observe",
                hwnd=hwnd,
                mode=mode,
                capture_ms=sample.capture_ms,
                elapsed_ms=round(1000*(_ctrl().monotonic()-started), 2), uia_ms=uia_ms,
                local_perception_ms=round(1000*(remote_start-local_start),2),
                vision_ms=round(1000*(_ctrl().monotonic()-remote_start),2) if mode in ("vision","both","marked") else 0,
                elements=len(self.elements),
                fallback=fallback,
            )
            self.frame = (
                token,
                hwnd,
                rect,
                dpi,
                box,
                result.get("vision", {}).get("size"),
                _ctrl().monotonic(),
            )
            if not region:
                if self.nodes and mode in ("uia","auto"):
                    page = next((n["page"] for n in self.nodes if n.get("page")),None)
                    if page:
                        result["page"] = page
                info = self.resources.observe(
                    (hwnd,self.identity), self.nodes,
                    title=str(_ctrl().native.title(hwnd)), menus=self.menus,
                )
                if info:
                    result["resource"] = info
            self.learning.current = None
            if region is None and (not incremental or result.get("refresh")) and self.journal.scope:
                try:
                    self.learning.observed((hwnd,self.identity),self.nodes,result,expected_lines)
                except (OSError, sqlite3.Error):
                    result["guide_error"] = "本地技能库不可用，按当前观察操作"
            if self.learning.current and self.learning.current[1]=="notepad":
                from .skills import NEW
                refs = [ref for ref,(node,names) in targets.index(self.nodes).items()
                        if node["role"] in targets.BUTTONS and node["enabled"]
                        and any(name.casefold() in NEW for name in names)]
                if len(refs)==1:
                    result["new_tab_ref"] = refs[0]
            if compact:
                targets.shrink(result)
            return result
