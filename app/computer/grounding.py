"""Window-local element identity and incremental observations."""

from collections import OrderedDict
from dataclasses import dataclass, field


def center(box):
    l, t, r, b = box
    return (l + r) // 2, (t + b) // 2


def overlap(a, b):
    x, y, r, s = a
    i, j, u, v = b
    area = max(0, min(r, u) - max(x, i)) * max(0, min(s, v) - max(y, j))
    return area / max(1, (r - x) * (s - y) + (u - i) * (v - j) - area)


def changes(old, new):
    import cv2
    import numpy as np

    if old is None or old.size != new.size:
        return (0, 0, *new.size)
    diff = cv2.absdiff(np.asarray(old), np.asarray(new))
    mask = (diff.max(axis=2) > 14).astype("uint8")
    x, y, w, h = cv2.boundingRect(mask)
    if not w:
        return None
    return (
        max(0, x - 32),
        max(0, y - 24),
        min(new.width, x + w + 32),
        min(new.height, y + h + 24),
    )


def annotated(image, nodes):
    from PIL import ImageDraw

    copy = image.copy()
    draw = ImageDraw.Draw(copy)
    for item in nodes:
        x, y, r, b = item["box"]
        draw.rectangle((x, y, r - 1, b - 1), outline="orange", width=2)
        label = str(item["id"])
        y = max(0, y - 14)
        draw.rectangle((x, y, x + 7 * len(label) + 4, y + 13), fill="#002050")
        draw.text((x + 1, y), label, fill="white")
    return copy


def outlines(image):
    import cv2
    import numpy as np

    gray = cv2.cvtColor(np.asarray(image), cv2.COLOR_RGB2GRAY)
    contours, _ = cv2.findContours(
        cv2.Canny(gray, 70, 170), cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE
    )
    boxes = []
    for contour in sorted(contours, key=cv2.contourArea, reverse=True)[:300]:
        x, y, w, h = cv2.boundingRect(contour)
        if 14 <= w <= 360 and 14 <= h <= 130 and cv2.contourArea(contour) > 0.7 * w * h:
            box = [x, y, x + w, y + h]
            if not any(overlap(box, other) > 0.6 for other in boxes):
                boxes.append(box)
        if len(boxes) >= 24:
            break
    return boxes


@dataclass
class View:
    image: object = None
    words: list = field(default_factory=list)
    elements: list = field(default_factory=list)
    count: int = 0


class Grounding:
    def __init__(self):
        self.views = OrderedDict()
        self.serial = 0

    def scan(self, key, shot, nodes, recognize, *, incremental=False, force=False):
        old = self.views.get(key, View())
        full = force or old.count % 8 == 0 or old.image is None
        crop = (0, 0, *shot.size) if full else changes(old.image, shot)
        if not crop:
            words = old.words
        else:
            # Avoid slicing existing text lines at the edge of a changed tile.
            x, y, r, b = crop
            for item in old.words:
                if overlap(item["box"], (x, y, r, b)):
                    a, t, c, d = item["box"]
                    x, y, r, b = min(a, x), min(t, y), max(c, r), max(d, b)
            crop = x, y, r, b
            words = [w for w in old.words if not overlap(w["box"], crop)]
            for word in recognize(shot.crop(crop)):
                a, t, c, d = word["box"]
                box = [x + a, y + t, x + c, y + d]
                words.append(dict(word, box=box, center=center(box)))
        items = [
            dict(n, sources=["uia"])
            for n in nodes
            if n["role"]
            not in ("WindowControl", "PaneControl", "GroupControl", "DocumentControl")
        ]
        for word in words:
            box = word["box"]
            x, y = center(box)
            candidates = [
                n
                for n in items
                if "uia" in n["sources"]
                and n["box"][0] <= x < n["box"][2]
                and n["box"][1] <= y < n["box"][3]
                and (overlap(box, n["box"]) > 0.12 or word["text"] == n["name"])
            ]
            if candidates:
                match = max(candidates, key=lambda n: overlap(box, n["box"]))
                if "ocr" not in match["sources"]:
                    match["sources"].append("ocr")
                match["label"] = word["text"]
            else:
                items.append(
                    {
                        "name": word["text"],
                        "role": "text",
                        "box": box,
                        "sources": ["ocr"],
                    }
                )
        for box in outlines(shot):
            if not any(overlap(box, n["box"]) > 0.2 for n in items):
                items.append(
                    {"name": "", "role": "candidate", "box": box, "sources": ["opencv"]}
                )
        prior = {n["id"]: n for n in old.elements}
        result = []
        for item in items[:100]:
            matches = [
                k
                for k, n in prior.items()
                if n["role"] == item["role"]
                and (
                    (item.get("ref") and item["ref"] == n.get("ref"))
                    or (
                        not item.get("ref")
                        and n["name"] == item["name"]
                        and overlap(n["box"], item["box"]) > 0.35
                    )
                )
            ]
            if len(matches) == 1:
                identity = matches[0]
                prior.pop(identity)
            else:
                self.serial += 1
                identity = self.serial
            result.append(dict(item, id=identity))
        previous = {n["id"]: n for n in old.elements}
        delta = {
            "added": [n for n in result if n["id"] not in previous],
            "changed": [
                n for n in result if n["id"] in previous and n != previous[n["id"]]
            ],
            "removed": list(prior),
        }
        self.views[key] = View(shot, words[:180], result, old.count + 1)
        self.views.move_to_end(key)
        if len(self.views) > 3:
            self.views.popitem(last=False)
        detail = {"delta": delta} if incremental and not full else {"elements": result}
        return result, dict(**detail, refresh=full, changed_region=crop)


def unique_label(items, name):
    matches = [w for w in items if w["text"].strip() == name.strip()]
    if len(matches) == 1 and name.strip() and matches[0]["score"] >= 0.87:
        return center(matches[0]["box"])
    raise RuntimeError("无法唯一定位目标，请重新观察，不要重试已提交动作")
