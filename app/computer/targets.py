"""Small, frame-local views. Only the host maps labels to live controls."""
from collections import defaultdict

CONTAINERS = {"WindowControl", "PaneControl", "GroupControl", "CustomControl"}
BUTTONS = {"ButtonControl", "ToggleButtonControl", "SplitButtonControl"}
SYMBOLS = {"零":"0", "一":"1", "二":"2", "三":"3", "四":"4", "五":"5",
           "六":"6", "七":"7", "八":"8", "九":"9", "加":"+", "减":"-",
           "乘以":"×", "除以":"÷", "等于":"="}


def index(nodes):
    children = defaultdict(list)
    buttons = {n["ref"] for n in nodes if n["role"] in BUTTONS}
    for n in nodes:
        if n["role"] == "TextControl" and n.get("parent") in buttons:
            text = n["name"].strip()
            if text and not any("\ue000" <= ch <= "\uf8ff" for ch in text):
                children[n["parent"]].append(text)
    rows = {}
    for i, node in enumerate(nodes, 1):
        role = node["role"]
        if role in CONTAINERS or (role == "TextControl" and node.get("parent") in buttons):
            continue
        aliases = list(dict.fromkeys([node["name"].strip(), *children[node["ref"]]]))
        if role in BUTTONS and aliases[0] in SYMBOLS:
            symbol = SYMBOLS[aliases[0]]
            if symbol not in aliases:
                aliases.append(symbol)
        rows[f"u{i}"] = (node, [a for a in aliases if a])
    return rows


def compact(nodes):
    rows = []
    for ref, (n, labels) in index(nodes).items():
        item = {"ref":ref, "role":n["role"].removesuffix("Control"), "name":n["name"]}
        other = [label for label in labels if label != n["name"].strip()]
        if other:
            item["aliases"] = other
        for key in ("enabled", "focused", "toggle", "selected"):
            if key in n and (key in ("selected","toggle") or n[key] != (key == "enabled")):
                item[key] = n[key]
        rows.append(item)
    return rows


def match(nodes, name, role):
    role = role.casefold().removesuffix("control")
    matches = [n for n, labels in index(nodes).values()
               if (not role or n["role"].casefold().removesuffix("control") == role)
               and name.strip().casefold() in {s.casefold() for s in labels}]
    if len(matches) != 1 or not matches[0]["enabled"]:
        raise ValueError(f"名称匹配 {len(matches)} 项，需唯一且启用。请核对角色或使用观察中的 ref")
    return matches[0]["ref"]


def slim(item):
    return {k:v for k,v in item.items() if k in (
        "id","name","role","label","box","toggle","sources") or k=="enabled" and not v}


def shrink(result):
    if "ocr" in result:
        result["ocr"] = [{k:w[k] for k in ("text","center","score") if k in w}
                         for w in result["ocr"]]
    if "elements" in result:
        result["elements"] = [slim(n) for n in result["elements"]]
    if "delta" in result:
        delta = dict(result["delta"])
        for k in ("added", "changed"):
            delta[k] = [slim(n) for n in delta[k]]
        result["delta"] = delta
