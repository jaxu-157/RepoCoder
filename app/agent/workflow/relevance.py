"""Find old matching observations before asking for new work. Ranking is not proof."""
from collections import Counter
import re
from app.computer.context import payload, ocr_rows
from .evidence import observe
from .verification import CONTROL


def terms(text):
    text = str(text).casefold().replace("，",",")
    words = set(re.findall(r"[a-z][a-z0-9_.-]+|\d+(?:[.,/-]\d+)*",text))
    for part in re.findall(r"[\u4e00-\u9fff]+",text):
        words.update(part[i:i+2] for i in range(len(part)-1))
    return words


def retrieve(records, criteria, answer, stages):
    candidates = {}
    counts = Counter()
    for i,r in enumerate(records):
        name = r["tool_name"]
        if name in CONTROL or r["status"]!="success":
            continue
        if name.startswith("mcp_desktop_"):
            if i not in stages.reads:
                continue
            data = payload(r["result"])
            lines = [v.get("text") or v.get("name") for k in ("ocr","controls","elements")
                     for v in data.get(k,[]) if isinstance(v,dict)]
            rows = ocr_rows(data.get("ocr",[]))
            if rows:
                lines = rows
            lines.extend([data.get("vision"),data.get("readback")])
        else:
            obs = observe(r)
            if obs.outcome not in ("ok","completed"):
                continue
            lines = obs.text[:12000].splitlines()
            if obs.paths and lines:
                lines[0] = " ".join(obs.paths[:3])+" "+lines[0]
        parts = [(str(line)[:400],terms(str(line)[:400])) for line in lines[:250] if line]
        counts.update(set().union(*(t for _,t in parts)))
        candidates[i] = parts

    result, snippets = {}, {}
    # Preserve a fact-bearing neighborhood from each source window independently.
    # A copy in the destination document must not crowd out its source.
    anchors = set(re.findall(r"(?<!\d)\d+(?:[./-]\d+){1,3}(?!\d)|(?<!\d)\d{4,}(?!\d)",answer[:2000])[:32])
    sources = {}
    for i,parts in candidates.items():
        if i not in stages.reads or not anchors:
            continue
        for j,(s,_) in enumerate(parts):
            neighborhood = parts[j:j+3]
            covered = {a for a in anchors if any(a in row for row,_ in neighborhood)}
            if not covered:
                continue
            snippet = " | ".join(row for row,_ in neighborhood)
            rank = (len(covered),sum(any(a in row for a in covered) for row,_ in neighborhood),
                    int(records[i]["arguments"].get("mode")=="ocr"),i,-len(snippet))
            window = stages.reads[i]
            if window not in sources or rank>sources[window][0]:
                sources[window] = (rank,records[i]["tool_call_id"],snippet[:380])
    for _,key,snippet in sorted(sources.values(),reverse=True)[:6]:
        snippets[key] = snippet
    source_keys = list(snippets)
    facts = terms(answer[:2000])
    for number, criterion in enumerate(criteria[:16],1):
        wanted = terms(criterion)
        def score(tokens):
            return sum((3 if t in wanted else 1)/(1+counts[t]**.5)
                       for t in tokens & (wanted|facts))
        ranked = []
        for i,parts in candidates.items():
            if not parts:
                continue
            scores = [score(t) for _,t in parts]
            best = max(scores)
            if best:
                ranked.append((best+min(sum(scores),best*3)*.15,i,scores.index(best)))
        ids = []
        for _,i,j in sorted(ranked,reverse=True)[:3]:
            key = records[i]["tool_call_id"]
            if key not in snippets and len(snippets)>=18:
                continue
            ids.append(key)
            parts = candidates[i]
            snippets.setdefault(key," | ".join(s for s,_ in parts[max(0,j-1):j+2])[:380])
        if ids or source_keys:
            result[f"C{number}"] = list(dict.fromkeys(ids+source_keys))
    return result, snippets
