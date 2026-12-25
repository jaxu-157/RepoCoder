"""Conservative checks for claims that can be decided from tool evidence."""
import re

from app.agent.workflow.evidence import COMMANDS, JOB_READS, WRITES, observe
from app.agent.workflow.selftest import kind, nonempty

CONTROL = {"discover_tools", "update_plan", "spawn_agent", "list_agents", "send_message", "interrupt_agent",
           "list_jobs", "stop_job", "extend_job", "wait_agent"}
TEST_REQUIREMENT = re.compile(
    r"pytest|unittest|(?:运行|执行|通过|跑完|跑通|跑)[^。；\n]{0,12}测试|测试[^。；\n]{0,10}(?:通过|成功)|"
    r"\b(?:run|pass)(?:\s+\w+){0,3}\s+tests?\b|\btests?\s+pass", re.I)
TEST_NAME = re.compile(r"\btest_[a-zA-Z0-9_]+\b")
URL = re.compile(r"https?://[^\s\]\[()<>，。；、“”\x60]+")
PATH = re.compile(r"(?<![\w./-])[\w./-]+\.(?:py|md|js|jsx|ts|tsx|txt|json|toml|ya?ml|html|css|csv)\b", re.I | re.ASCII)
BRAND_NAMES = frozenset({
    "node.js", "vue.js", "next.js", "nuxt.js", "react.js", "three.js", "express.js",
    "angular.js", "svelte.js", "chart.js", "d3.js", "p5.js", "bun.js", "deno.js",
    "electron.js", "ember.js", "backbone.js", "jquery.js", "alpine.js", "solid.js",
    "remix.js", "astro.js", "vite.js", "webpack.js", "nest.js", "fastify.js",
})
PAGE_REQUIREMENT = re.compile(r"浏览器打开|打开网页|页面快照|browser_snapshot|用\s*playwright|\bwebpage\b", re.I)
FILE_REQUIREMENT = re.compile(r"文件|读取|创建|修改|写入|生成|\b(?:file|read|create|write|edit)\b", re.I)
FILE_FORBIDDEN = re.compile(r"禁止[^。；\n]{0,24}(?:文件|读写)", re.I)


def _url_key(url):
    return url.rstrip("/").removesuffix("#").rstrip("/")


def _result(status, reason):
    return {"status": status, "reason": reason}


BASELINE_TEST_CRITERION = re.compile(
    r"基线|原有|改动前|修改前|初始(?:测试|全量)|\bbaseline\b|\bbefore\s+(?:changes?|edits?)",
    re.I,
)
DOC_ONLY_EXTS = frozenset({".md", ".rst", ".txt"})
DOC_ONLY_PREFIXES = ("readme", "changes", "changelog", "license", "notice")


def _is_doc_only_write(record):
    if record["tool_name"] not in WRITES:
        return False
    paths = observe(record).paths
    if not paths:
        return False
    for raw in paths:
        name = raw.replace("\\", "/").rsplit("/", 1)[-1].lower()
        suffix = ("." + name.rsplit(".", 1)[1]) if "." in name else ""
        if suffix not in DOC_ONLY_EXTS and not name.startswith(DOC_ONLY_PREFIXES):
            return False
    return True


def _test_result(criterion, evidence, records):
    targets = {t for t in TEST_NAME.findall(criterion) if t + ".py" not in criterion}
    files = re.findall(r"\btest_[\w.-]+\.py\b", criterion)
    is_baseline = bool(BASELINE_TEST_CRITERION.search(criterion))
    last_write = max(
        (
            i
            for i, r in enumerate(records)
            if (
                r["tool_name"] in WRITES
                and r["tool_name"] != "install_dependency"
                and not _is_doc_only_write(r)
            )
            or r["tool_name"] == "wait_agent"
        ),
        default=-1,
    )
    for index, record, obs in reversed(evidence):
        if obs.kind != "command":
            continue
        start = index
        if record["tool_name"] in JOB_READS:
            start = next((j for j in range(index, -1, -1)
                          if records[j]["tool_name"] in COMMANDS
                          and obs.job_id is not None and observe(records[j]).job_id == obs.job_id), -1)
        if start < 0 or (not is_baseline and start <= last_write):
            continue
        args = records[start]["arguments"]
        argv = args.get("argv")
        if not isinstance(argv, list):
            continue
        command = " ".join(map(str, argv))
        runner = kind(argv)
        if not runner:
            continue
        if runner=="smoke" and re.search(r"pytest|unittest|vitest|jest|ctest|mocha|playwright|单元测试|全量|测试套件",criterion,re.I):
            continue
        if any(t not in TEST_NAME.findall(obs.text + " " + command) for t in targets):
            continue
        if any(path not in obs.text + " " + command for path in files):
            continue
        if obs.outcome in {"failed", "timed_out"}:
            return _result("failed", "目标测试执行失败或超时。")
        if obs.outcome == "completed" and (runner=="smoke" or nonempty(obs.text)):
            return None
    return _result("unverified", "缺少最近修改后目标测试实际运行并通过的证据，请核对测试范围和结果。")


def _desktop_page(criterion, urls, evidence, stages):
    from app.computer.context import payload
    from app.computer.controls import page_identity
    if not stages or len(urls)>1 or re.search(
            r"playwright|browser_snapshot|快照|snapshot|输入框|按钮|复选框|勾选|页面结构|textbox|checkbox|button",criterion,re.I):
        return False
    for i,record,_ in evidence:
        if i not in stages.reads or not stages.reads[i] or not stages.supports([i]):
            continue
        data = payload(record["result"])
        page = data.get("page")
        if not isinstance(page,dict) or not page.get("origin") or not page.get("address_hash"):
            continue
        try:
            if not urls or page_identity(next(iter(urls)))==page:
                return True
        except ValueError:
            continue
    return False


def _page_result(criterion, evidence, records, stages=None):
    urls = {_url_key(u) for u in URL.findall(criterion)}
    last_change = max((i for i, r in enumerate(records) if r["tool_name"].endswith(
        ("_browser_navigate", "_browser_click", "_browser_type", "_browser_close", "_browser_snapshot"))), default=-1)
    pages = [o for i, _, o in evidence if o.kind == "browser" and i >= last_change]
    if last_change<0 and not pages and _desktop_page(criterion,urls,evidence,stages):
        return None
    if not pages or not pages[-1].url:
        return _result("unverified", "缺少最后一次页面操作后的地址或快照。")
    page = pages[-1]
    if page.outcome == "blank" or (len(urls) == 1 and _url_key(page.url) not in urls):
        return _result("failed", "浏览器仍是空白页或地址与目标不符，请核对会话和当前页面。")
    if re.search(r"输入框|按钮|复选框|勾选|页面(?:结构|内容)|快照|snapshot|textbox|checkbox|button", criterion, re.I):
        # A link to a YAML file or a diff is not the full current state.
        match = re.search(r"\x60{3}yaml\s*\n(.*?)\x60{3}", page.text, re.S)
        if not match or not match[1].strip():
            return _result("unverified", "需要读取当前页面的完整快照，快照路径不足以验收。")
        tree = match[1]
        for label, role in (("输入框", "textbox"), ("复选框", "checkbox"), ("按钮", "button")):
            if label in criterion and role not in tree and not re.search("没有|不存在|移除|隐藏", criterion):
                return _result("unverified", f"当前快照未找到{label}，请核对目标控件。")
        # Only bind a checked state to the named item, not to a nearby checkbox.
        for negative, label in re.findall(r'(未|不要|取消)?勾选\s*["“\x60]([^"”\x60]+)["”\x60]', criterion):
            items = re.split(r"(?m)^\s*- listitem\b", tree)
            matches = [item for item in items if label in item and "checkbox" in item]
            if len(matches) != 1:
                return _result("unverified", "未能唯一定位目标复选框。")
            boxes = [line for line in matches[0].splitlines() if "- checkbox " in line]
            if len(boxes) != 1:
                return _result("unverified", "目标项中的复选框不唯一。")
            if ("[checked]" in boxes[0]) == bool(negative):
                return _result("failed", "目标复选框当前状态不符合要求。")
    return None


def _path_matches(target, paths):
    suffix = "/" + target
    return any(p == target or p.endswith(suffix) for p in paths)


def _file_result(criterion, evidence, records):
    for path in PATH.findall(criterion.replace("\\", "/")):
        path = path.removeprefix("./")
        if path.startswith("test_") and TEST_REQUIREMENT.search(criterion):
            continue
        latest = max((i for i, r in enumerate(records) if r["tool_name"] in WRITES
                      and _path_matches(path, observe(r).paths)), default=-1)
        if "/" not in path and path.lower() in BRAND_NAMES and latest < 0:
            continue
        reads = [
            o for i, r, o in evidence
            if (i >= latest and o.kind == "file" and _path_matches(path, o.paths))
            or (
                r["tool_name"] in {"workspace_diff", "git_diff"}
                and i >= latest
                and (path in str(r["result"]) or path.rsplit("/", 1)[-1] in str(r["result"]))
            )
        ]
        if not reads:
            return _result("unverified", f"需要读取 {path} 的当前内容，不能仅凭写入响应验收。")
        expected = re.search(r'(?:包含|含有|contains?)\s*["“\x60]([^"”\x60]+)["”\x60]', criterion, re.I)
        if expected and not any(expected[1] in o.text for o in reads):
            return _result("unverified", f"读取的 {path} 片段中未找到指定内容。")
    return None


def verify(criterion, check, records, selected, stages=None):
    if not check or not check.evidence_ids:
        return _result("unverified", "未引用验收证据。")
    ids = set(check.evidence_ids)
    evidence = [(i, r, observe(r)) for i, r in enumerate(records) if r["tool_call_id"] in ids]
    if not ids.issubset(selected) or len(evidence) != len(ids):
        return _result("unverified", "证据不在本次验收范围内或引用不唯一。")
    if any(r["status"]=="stale" for _,r,_ in evidence):
        return _result("unverified", "文件版本已变化，请读取最新内容。")
    if any(r["tool_name"].startswith("mcp_desktop_") for _, r, _ in evidence):
        from .stages import DesktopStages
        stages = stages or DesktopStages(records)
        if all(r["tool_name"] in {"mcp_desktop_history","mcp_desktop_controller"} for _,r,_ in evidence):
            return _result("unverified","回放、技能和控制器状态不能代替当前桌面观察。")
        if not stages.supports(i for i,_,_ in evidence):
            return _result("unverified", "桌面输入不能证明操作成功，请引用动作后的观察结果。")
    if TEST_REQUIREMENT.search(criterion) and not re.search("不用|无需|不要|跳过|不必|不运行", criterion):
        problem = _test_result(criterion, evidence, records)
        if problem:
            return problem
    if PAGE_REQUIREMENT.search(criterion) or any(obs.kind == "browser" for _, _, obs in evidence):
        problem = _page_result(criterion, evidence, records, stages)
        if problem:
            return problem
    if (FILE_REQUIREMENT.search(criterion)
            and not re.search("删除|不存在|不要|无需|未修改", criterion)
            and not (FILE_FORBIDDEN.search(criterion) and not any(r["tool_name"] in WRITES for r in records))):
        problem = _file_result(criterion, evidence, records)
        if problem:
            return problem
    if all(r["tool_name"] in CONTROL for _, r, _ in evidence):
        return _result("unverified", "计划、调度和子任务答复不能单独证明交付结果，请核对最终产物。")
    for _, record, obs in evidence:
        if obs.outcome not in {"ok", "completed"} or record["status"] != "success":
            return _result("unverified", "引用的工具结果不确定、为空白页或未成功。")
    return _result("passed" if check.passed else "failed", check.reason)
