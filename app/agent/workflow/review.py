import hashlib
import json
import subprocess
from pathlib import Path
from typing import Literal

from langchain.messages import HumanMessage, SystemMessage, ToolMessage
from app.agent.context.artifacts import stale, source_revision
from langgraph.runtime import Runtime
from pydantic import BaseModel, Field, ValidationError
from langchain_core.exceptions import OutputParserException

from app.agent.context import WorkspaceContext
from app.agent.context.window import MAX_MODEL_INPUT_TOKENS, estimated_tokens
from app.agent.model import create_model
from app.agent.usage import input_limit, invoke
from app.persistence.coordination import inbox, rows, execution_limit
from app.agent.prompts import REVIEW_PROMPT
from app.agent.state import AgentState
from app.persistence.trace import extract_tool_calls
from app.agent.workflow.evidence import WRITES, observe
from app.agent.workflow.verification import verify
from .stages import DesktopStages, rejected_before_input


class CriterionCheck(BaseModel):
    criterion: str
    passed: bool
    evidence_ids: list[str]
    reason: str


class ReviewResult(BaseModel):
    decision: Literal["continue", "completed", "blocked", "paused", "waiting"]
    checks: list[CriterionCheck] = Field(default_factory=list)
    progress_summary: str = ""
    next_action: str = ""
    blocker: str = ""


review_model = create_model().with_structured_output(
    ReviewResult,
    method="function_calling",
)

MAX_RECENT_EVIDENCE = 20
MAX_CARRIED_EVIDENCE = 12
MAX_EVIDENCE_RESULT_CHARS = 3000
MAX_WORKSPACE_DIFF_CHARS = 24000
MAX_LATEST_ANSWER_CHARS = 5000
NOISE_TOOLS = {"extend_job", "list_jobs", "discover_tools", "update_plan", "list_agents"}


def _workspace_diff_record(root: Path, records: list[dict]) -> dict | None:
    """Build a compact, read-only git diff + untracked excerpt for coding reviews."""
    if not any(r["tool_name"] in WRITES and r["status"] == "success" for r in records):
        return None
    if not root or not root.is_dir():
        return None
    repos = []
    if (root / ".git").exists():
        repos.append(root)
    else:
        try:
            for child in sorted(root.iterdir()):
                if child.is_dir() and not child.name.startswith(".") and (child / ".git").exists():
                    repos.append(child)
                    if len(repos) >= 2:
                        break
        except OSError:
            return None
    sections = []
    for repo in repos:
        try:
            st = subprocess.run(
                ["git", "status", "--short"],
                cwd=repo, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=8,
            )
            if st.returncode != 0 or not st.stdout.strip():
                continue
            stat = subprocess.run(
                ["git", "diff", "--stat", "--no-ext-diff"],
                cwd=repo, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=8,
            )
            df = subprocess.run(
                ["git", "diff", "--no-ext-diff"],
                cwd=repo, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        label = "." if repo == root else repo.relative_to(root).as_posix()
        block = [f"[repo: {label}]\ngit status:\n{st.stdout.strip()}"]
        if stat.returncode == 0 and stat.stdout.strip():
            block.append("git diff --stat:\n" + stat.stdout.strip())
        if df.returncode == 0 and df.stdout.strip():
            block.append("git diff:\n" + df.stdout.strip())
        untracked = [line[3:].strip() for line in st.stdout.splitlines() if line.startswith("?? ")]
        for rel in untracked[:6]:
            fpath = (repo / rel).resolve()
            if fpath.is_file() and fpath.is_relative_to(repo) and fpath.stat().st_size <= 200_000:
                try:
                    lines = fpath.read_text(encoding="utf-8", errors="replace").splitlines()
                    head = "\n".join(lines[:120])
                    if head.strip():
                        extra = ""
                        if len(lines) > 120 and (fpath.name.startswith("test_") or fpath.name.endswith("_test.py")):
                            tests = [l.strip() for l in lines if l.lstrip().startswith(("def test_", "async def test_"))]
                            if tests:
                                extra = "\nall test functions:\n" + "\n".join(tests[:80])
                        block.append(f"new file {rel} (first {min(len(lines), 120)} of {len(lines)} lines):\n{head}{extra}")
                except OSError:
                    pass
        sections.append("\n\n".join(block))
    if not sections:
        return None
    text = "\n\n".join(sections)
    if len(text) > MAX_WORKSPACE_DIFF_CHARS:
        half = MAX_WORKSPACE_DIFF_CHARS // 2
        text = text[:half] + "\n[diff 中间省略]\n" + text[-half:]
    return {
        "tool_call_id": "workspace-diff",
        "tool_name": "workspace_diff",
        "arguments": {"repos": ["." if r == root else r.relative_to(root).as_posix() for r in repos]},
        "result": text,
        "status": "success",
    }


def include_desktop_delegates(records, parent):
    """Insert actual child observations at handoff, never treat child prose as evidence."""
    from app.persistence.db import get_tool_calls
    from app.agent.workflow.evidence import decoded

    seen = set()
    merged = []
    for record in records:
        merged.append(record)
        if record["tool_name"] != "wait_agent" or record["status"] != "success":
            continue
        result = decoded(record["result"])
        if not isinstance(result,dict) or result.get("status") != "completed" or result.get("profile") != "computer_use":
            continue
        run = result.get("run_id")
        if not isinstance(run,int) or run in seen or not rows(
                """SELECT r.id FROM runs r JOIN agents a ON a.id=r.agent_id
                   WHERE a.parent_run_id=? AND a.profile='computer_use' AND r.status='completed'
                   AND r.id=? AND a.id=?""", parent,run,record["arguments"].get("agent_id")):
            continue
        seen.add(run)
        for item in get_tool_calls(run):
            if item["tool_name"].startswith("mcp_desktop_"):
                merged.append({**item,"tool_call_id":f"child-{run}-{item['id']}"})
    return merged


def desktop_evidence(records):
    """Keep the first successful readback of each input batch across window switches."""
    segments = [[]]
    pending = False
    for record in records:
        name = record["tool_name"]
        if rejected_before_input(record):
            continue
        if name in {"mcp_desktop_act", "mcp_desktop_react"} or (
                name=="mcp_desktop_controller" and record["arguments"].get("action") in ("start","update","resume")):
            pending = record["status"] == "success"
        elif name == "mcp_desktop_window" and record["arguments"].get("action") in ("focus","switch"):
            if segments[-1]:
                segments.append([])
            pending = False
        elif name == "mcp_desktop_observe" and record["status"] == "success":
            if record["arguments"].get("focus_hwnd") and segments[-1]:
                segments.append([])
            if not pending and not record["tool_call_id"].startswith("child-"):
                continue
            args = record["arguments"]
            if not args.get("incremental") and args.get("mode") != "geometry" and observe(record).outcome=="ok":
                segments[-1].append(record["tool_call_id"])
                pending = False
    # Preserve source-window evidence even when the destination took many retries.
    if len(segments) == 1:
        return segments[0][-8:]
    return segments[-2][-6:] + segments[-1][-4:]


def _review_record(record: dict) -> dict:
    content = str(record["result"])
    if record["tool_name"]=="mcp_desktop_observe":
        from app.computer.context import render, payload, ocr_rows
        raw = payload(record["result"])
        content = render(record["result"],old=True)
        facts = payload(content)
        if isinstance(facts,dict) and facts.get("previous"):
            facts.pop("previous",None)
            controls = facts.pop("controls",[])
            if controls:
                facts["controls"] = controls[:8]
            if isinstance(raw, dict) and raw.get("ocr"):
                aligned = [r for r in ocr_rows(raw["ocr"]) if " | " in r]
                if aligned:
                    facts["aligned_rows"] = aligned[:16]
            content = json.dumps(facts,ensure_ascii=False,separators=(",",":"))
    limit_chars = MAX_WORKSPACE_DIFF_CHARS if record["tool_name"] == "workspace_diff" else MAX_EVIDENCE_RESULT_CHARS
    if len(content) > limit_chars:
        half = limit_chars // 2
        content = content[:half] + "\n[中间省略]\n" + content[-half:]
    return {**record, "result": content, "observation": observe(record).summary}


def review_task(
    state: AgentState,
    runtime: Runtime[WorkspaceContext],
) -> dict:
    used = state["model_calls"]
    limit = runtime.context.max_model_calls or float("inf")

    if getattr(runtime.context, "run_id", None) and runtime.context.task_id:
        from app.execution.jobs import drain
        rid = runtime.context.run_id
        drain(rid, cancel=state.get("turn_end") in ("paused", "waiting"))
        from app.persistence.coordination import stop_requested
        if stop_requested(runtime.context.task_id):
            from app.execution.jobs import JobStopped
            raise JobStopped("用户已暂停任务")
        limit = execution_limit(runtime.context.task_id)
        if state.get("turn_end") in ("answered","new_goal"):
            original = state.get("prior_goal", {})
            return {**original, "decision": original.get("decision","paused"),
                    "next_action":"等待用户指令"}
        if state.get("turn_end") in ("paused","waiting"):
            return {"decision":state["turn_end"], "next_action":"等待用户指令"}
        # Never validate an answer written before an outstanding command finished.
        records = extract_tool_calls(state["messages"])
        seen = set()
        pending = set()
        for rec in records:
            name = rec["tool_name"]
            if name not in {"spawn_agent","run_command","wait_job","read_job_output","get_job_status","wait_agent"}:
                continue
            try:
                obj = json.loads(rec["result"])
                if not isinstance(obj,dict):
                    continue
                agent = name in {"spawn_agent","wait_agent"}
                key = ("agent" if agent else "job",obj.get("agent_id" if agent else "job_id"))
                if not isinstance(key[1], int):
                    continue
                if name == "spawn_agent" or rec["status"]=="pending":
                    pending.add(key)
                elif obj.get("status") in {"completed","cancelled","failed","timed_out","paused","interrupted"}:
                    seen.add(key)
            except (TypeError, ValueError):
                continue
        unverified = [(kind,i) for kind,i in pending-seen if
            (rows("SELECT id FROM agents WHERE id=? AND parent_run_id=?",i,rid) if kind=="agent"
             else rows("SELECT id FROM jobs WHERE id=? AND run_id=?",i,rid))]
        if unverified and used < limit-2:
            return {"decision":"continue","next_action":f"请调用 wait_job 或 wait_agent 核对已结束的作业和子任务 {unverified}"}
        if unverified:
            return {"decision":"budget_limited","next_action":"提高预算后核实后台作业结果"}
        if used < limit and inbox(runtime.context.task_id, after=state.get("defer_through", 0)):
            return {"decision": "continue", "next_action": "读取用户新指令"}
    if state.get("turn_end") in ("paused","waiting"):
        return {"decision":state["turn_end"], "next_action":"等待用户指令"}
    if used < limit and state.get("review_stalls",0) >= 1:
        return {"decision":"waiting", "next_action":"验收后没有新的工具证据，已保留答复。"}
    if used >= limit:
        return {
            "decision": "budget_limited",
            "next_action": "",
        }

    records = extract_tool_calls(state["messages"][state.get("evidence_start", 0):])
    if getattr(runtime.context,"run_id",None) and any(r["tool_name"]=="wait_agent" for r in records):
        records = include_desktop_delegates(records, runtime.context.run_id)
    carried_ids = set(state.get("evidence_ids", [])[-MAX_CARRIED_EVIDENCE:])
    desktop_ids = desktop_evidence(records)
    stages = DesktopStages(records)
    from .relevance import retrieve
    matches, snippets = retrieve(records,state.get("acceptance_criteria",[]),
                                 str(state["messages"][-1].content),stages)
    carried_ids.update(snippets)
    carried_ids.update(desktop_ids)
    carried_ids.update(records[i]["tool_call_id"] for i in stages.keep())
    if self_test_id := state.get("self_test",{}).get("evidence"):
        carried_ids.add(self_test_id)
    from app.agent.workflow.ledger import evaluate_ledger
    version_cache: dict[str, str | None] = {}
    ledger_view = evaluate_ledger(state.get("stage_ledger", []), runtime.context.root, version_cache)
    historical_ledger_ids: set[str] = set()
    for entry in ledger_view:
        if entry["status"] == "valid":
            carried_ids.update(entry.get("tool_call_ids", []))
            if entry.get("is_historical"):
                historical_ledger_ids.update(entry.get("tool_call_ids", []))
    diff_record = _workspace_diff_record(runtime.context.root, records)
    if diff_record:
        records = [*records, diff_record]
        carried_ids.add(diff_record["tool_call_id"])
    substantive = [
        r for r in records
        if r["tool_name"] not in NOISE_TOOLS
        and not (r["tool_name"] == "wait_job" and observe(r).outcome == "pending")
    ]
    recent_pool = substantive[-MAX_RECENT_EVIDENCE:] or records[-MAX_RECENT_EVIDENCE:]
    recent_ids = {record["tool_call_id"] for record in recent_pool}
    selected_records = [
        record for record in records
        if record["tool_call_id"] in carried_ids | recent_ids
    ]
    relevant = [msg for msg in state["messages"][state.get("evidence_start", 0):]
                if isinstance(msg,ToolMessage) and msg.tool_call_id in carried_ids | recent_ids]
    revision = source_revision(runtime.context.root) if any(
        msg.additional_kwargs.get("source_revision") for msg in relevant) else None
    current_criteria = state.get("acceptance_criteria", [])
    from app.agent.workflow.verification import BASELINE_TEST_CRITERION
    has_baseline = any(BASELINE_TEST_CRITERION.search(c) for c in current_criteria)
    outdated = set()
    for msg in relevant:
        reasons = stale(msg, runtime.context.root, revision, version_cache)
        if not reasons:
            continue
        if msg.tool_call_id in historical_ledger_ids:
            continue
        # Keep historical baseline test command output visible to review & verification
        # when the only staleness reason is post-test source edits; verification.py
        # enforces start > last_write for all non-baseline test criteria.
        if has_baseline and reasons == ["测试后源码发生变化"] and not msg.additional_kwargs.get("versions"):
            continue
        outdated.add(msg.tool_call_id)
    for record in selected_records:
        if record["tool_call_id"] in outdated:
            record.update(status="stale",result="文件在观察后已改变，需重新核对。")

    aliases = {r["tool_call_id"]:f"E{i}" for i,r in enumerate(selected_records,1)
               if r["tool_call_id"].startswith(("call_","child-"))}
    # Preserve short original IDs and avoid alias collisions.
    originals = {r["tool_call_id"] for r in records}
    aliases = {k:v for k,v in aliases.items() if v not in originals}
    reverse = {v:k for k,v in aliases.items()}
    def label(i):
        key = records[i]["tool_call_id"]
        return aliases.get(key,key)
    links = {label(a):label(b) for a,b in stages.pairs.items()
             if records[a]["tool_call_id"] in recent_ids|carried_ids
             and records[b]["tool_call_id"] in recent_ids|carried_ids}
    brief = []
    prior_views = {}
    for r in selected_records:
        item = _review_record(r)
        item["tool_call_id"] = aliases.get(r["tool_call_id"],r["tool_call_id"])
        if r["tool_name"].startswith("mcp_desktop_"):
            from app.computer.context import payload
            data = payload(r["result"])
            item.pop("observation",None)
            args = dict(r["arguments"])
            args.pop("frame",None)
            if r["tool_name"]=="mcp_desktop_window" and isinstance(data,list):
                item["result"] = {"active":[w.get("id") for w in data if isinstance(w,dict) and w.get("active")],
                                  "windows":len(data)}
            if r["tool_name"]=="mcp_desktop_act" and isinstance(data,dict):
                item["result"] = {k:data[k] for k in ("executed","status","cancelled") if k in data}
                if data.get("checks"):
                    item["result"]["checks"] = str(data["checks"])[:450]
            if r["tool_name"]=="mcp_desktop_observe" and isinstance(data,dict):
                args.pop("question",None)
                facts = payload(item["result"])
                if isinstance(facts,dict) and facts.get("hwnd"):
                    # Deduplicate only identical views, preserving each actual observation ID.
                    signature = item["result"]
                    if signature in prior_views:
                        item["result"] = {"hwnd":facts["hwnd"],"same_view_as":prior_views[signature]}
                    else:
                        prior_views[signature] = item["tool_call_id"]
                        item["result"] = facts
                # Preserve short, relevant UI changes even if a long control tree is clipped.
                tabs = [n for n in data.get("controls",[]) if n.get("role") in ("TabItem","TabItemControl")]
                if tabs:
                    if data.get("resource",{}).get("selected")=="created":
                        item["created_tab_selected"] = True
                    item["tabs"] = {"count":len(tabs),"selected":[n.get("name","") for n in tabs if n.get("selected")][:2],
                                    "modified":sum("已修改" in n.get("name","") for n in tabs)}
            item["arguments"] = args if len(str(args))<800 else str(args)[:790]+"…[截断]"
        key = r["tool_call_id"]
        if key in snippets and key not in outdated and snippets[key] not in str(item["result"]):
            item["excerpt"] = snippets[key]
        brief.append(item)
    aliased_ledger = [
        {
            **entry,
            "tool_call_ids": [aliases.get(cid, cid) for cid in entry.get("tool_call_ids", [])],
            "commands": [
                {**cmd, "tool_call_id": aliases.get(cmd["tool_call_id"], cmd["tool_call_id"])}
                for cmd in entry.get("commands", [])
            ],
        }
        for entry in ledger_view
    ]
    material = {
        "self_test": state.get("self_test",{}),
        "objective": runtime.context.objective,
        "turn_request": state.get("turn_request",""),
        "user_criteria": state.get("user_criteria", []),
        "acceptance_criteria": current_criteria,
        "plan": state.get("plan", []),
        "verified_stages": aliased_ledger,
        "progress_summary": state.get("progress_summary", ""),
        "latest_answer": str(state["messages"][-1].content)[:MAX_LATEST_ANSWER_CHARS],
        "tool_calls": brief,
        "action_to_readback":links,
        "candidate_ids_only":{c:[aliases.get(k,k) for k in ids if k not in outdated] for c,ids in matches.items()},
        "criteria_keys":{f"C{i}":v for i,v in enumerate(current_criteria,1)},
    }

    if material["turn_request"]==material["objective"]:
        material.pop("turn_request")
    # Compare actual evidence, ignoring random call IDs and regenerated draft prose.
    digest = hashlib.sha256(json.dumps([
        material["objective"],material.get("turn_request"),current_criteria,material["plan"],
        material["self_test"],ledger_view,[{k:v for k,v in r.items() if k!="tool_call_id"} for r in brief]
    ],sort_keys=True,ensure_ascii=False,default=str).encode()).hexdigest()
    if state.get("review_digest")==digest and state.get("verification") and any(
            v["status"]!="passed" for v in state["verification"]):
        return {"decision":"waiting","review_stalls":1,"model_calls":used,
                "next_action":"没有新的验收证据，已保留原答复。"}
    request_messages = [
        SystemMessage(content=REVIEW_PROMPT +
            "verified_stages 是阶段验收沉淀的结构化证据台账（含通过的命令、新增测试函数清单与文件哈希校验结果）。"
            "status=valid 的阶段证据在当前文件版本下依然有效，可直接复用并引用其 tool_call_ids；仅 status=needs_recheck 的阶段需核对后续是否已有复测证据。"
            "candidate_ids_only 是原始结果检索线索，须独立核对内容及时间，不能按命中直接判通过。"
            "遇到可纠正错误且存在授权内替代方法请 continue 并给出不同方法，仅确需外部条件才 blocked。"
            "核对网页与笔记时严格比较完全匹配条目的同一行数值，勿混用其他行或系列日期。"
            "逐条返回 checks，criterion 用 C1、C2 等编号，evidence_ids 引用对应 tool_call_id。每条理由限一句，摘要简短，不重复答案。"
            "引用动作时自动关联 action_to_readback 中的同窗口回读。不同窗口分阶段验收，必须核对最终交付。"
            "缺引用不代表执行失败，不得为补引用要求重做。"+ (
            "桌面格式和操作方式仅以用户要求为准，不把模型自选的实现方案升级为硬性条件。桌面任务需区分源窗口读数、最终窗口回读和格式要求。跨窗口操作看对应阶段的实际读数；基线已有修改不能归因于本轮。"
            "readback 仅按顺序匹配高置信 OCR 行，不证明空格、额外行或未识别项。工具参数不是结果证据。"
            "已满足要求就停止；不为非必要装饰细节反复重试。明确要求的格式无法确认时列出缺口。"
            if desktop_ids else "")),
        HumanMessage(content=json.dumps(material, ensure_ascii=False,separators=(",",":"))),
    ]
    ceiling = input_limit(review_model,"review",MAX_MODEL_INPUT_TOKENS)
    if estimated_tokens(request_messages)>ceiling:
        for row in brief:
            if len(str(row["result"]))>300:
                text = str(row["result"])
                row["result"] = text[:150]+"…[截断]…"+text[-150:]
        request_messages[1] = HumanMessage(content=json.dumps(material,ensure_ascii=False,separators=(",",":")))
    if estimated_tokens(request_messages)>ceiling:
        # Preserve the candidate neighborhood; discard redundant input payloads first.
        for row in brief:
            if len(str(row["arguments"]))>120:
                row["arguments"] = str(row["arguments"])[:110]+"…"
        material.pop("candidate_ids_only",None)
        request_messages[1] = HumanMessage(content=json.dumps(material,ensure_ascii=False,separators=(",",":")))
    if estimated_tokens(request_messages) > ceiling:
        raise RuntimeError("验收输入超出安全上限；请缩短验收项或任务资料")
    criteria = current_criteria
    selected_ids = {record["tool_call_id"] for record in selected_records}
    keys = material["criteria_keys"]
    citation_problem = False
    for attempt in range(2):
        checks = {}
        try:
            result = invoke(review_model, request_messages, "review")
            if not isinstance(result, ReviewResult):
                result = ReviewResult.model_validate(result)
        except (ValidationError, OutputParserException, json.JSONDecodeError):
            result = None
        if getattr(runtime.context, "run_id", None) and runtime.context.task_id:
            limit = execution_limit(runtime.context.task_id)
            if inbox(runtime.context.task_id, after=state.get("defer_through", 0)):
                return {"decision":"continue" if used+1<limit else "budget_limited",
                        "model_calls":used+1,"next_action":"处理最新用户要求"}
        if result:
            for check in result.checks:
                key = check.criterion.strip()
                criterion = key if key in criteria else keys.get(key.upper(),key)
                ids = list(check.evidence_ids)
                ids.extend(links[x] for x in check.evidence_ids if x in links)
                checks[criterion] = check.model_copy(update={"evidence_ids":list(dict.fromkeys(
                    reverse.get(x,x) for x in ids))})
        citation_problem = result is None or bool(selected_ids and criteria and (
            (not checks and result.decision=="completed") or
            (checks and any(c not in checks or (checks[c].passed and (
             not checks[c].evidence_ids or not set(checks[c].evidence_ids)<=selected_ids)) for c in criteria))))
        if (not citation_problem or attempt or used+1>=limit or
                estimated_tokens(request_messages)+100>ceiling or
                (result and result.decision in ("paused","blocked"))):
            break
        if getattr(runtime.context,"run_id",None) and runtime.context.task_id and stop_requested(runtime.context.task_id):
            return {"decision":"paused","model_calls":used+1,"next_action":"用户暂停"}
        used += 1
        request_messages[0] = SystemMessage(content=request_messages[0].content+
            "上次格式或引用不完整。仅复核现有记录，按 criteria_keys 全部返回，无法证明则 passed=false。")
    if result is None:
        return {"decision":"waiting","model_calls":used+1,"verification":[],
                "next_action":"验收格式无效，保留执行结果，未确认完成。"}
    verification = []
    for criterion in criteria:
        check = checks.get(criterion)
        conclusion = verify(criterion, check, records, selected_ids, stages)
        verification.append({"criterion": criterion,
                             "evidence_ids": check.evidence_ids if check else [], **conclusion})
    if stages.actions and verification and all(v["status"]=="passed" for v in verification):
        last = max(stages.actions)
        final_ids = {records[i]["tool_call_id"] for i,w in stages.reads.items()
                     if i>last and (not stages.actions[last] or stages.actions[last]==w)}
        if not any(final_ids.intersection(v["evidence_ids"]) for v in verification):
            verification.append({"criterion":"最后一次桌面操作后的实际结果","evidence_ids":[],
                                 "status":"unverified","reason":"缺少最终窗口回读，先核对，勿重放操作。"})
    gaps = [v for v in verification if v["status"] != "passed"]
    all_passed = bool(criteria) and not gaps

    decision = result.decision
    if decision=="completed" and state.get("self_test",{}).get("status") in ("passed","static"):
        from app.agent.workflow.selftest import evaluate
        live=evaluate(state,runtime.context.root)
        if live.pending:
            return {"decision":"continue" if used+1<limit-2 else "budget_limited",
                    "next_action":live.note,"model_calls":used+1,"self_test":vars(live)}
    plan = state.get("plan", [])
    plan_finished = bool(plan) and all(
        step["status"] == "completed" for step in plan
    )
    if decision == "completed" and (not plan_finished or not all_passed):
        decision = "continue"
    if decision == "blocked" and not result.blocker.strip():
        decision = "continue"
    redirected = False
    from .strategy import max_recovery_attempts, reconsider
    if decision=="blocked" and state.get("failure_memory") and state.get("recovery_attempts",0)<max_recovery_attempts() and used+3<limit:
        if reconsider(state["failure_memory"],result.blocker) or (
                state["failure_memory"][-1]["kind"] in ("arguments","location","test","desktop")
                and not any(term in result.blocker for term in ("授权","审批","用户","登录","缺少资料"))):
            decision, redirected = "continue", True
    unverified_only = bool(gaps) and all(g["status"] == "unverified" for g in gaps)
    if ((citation_problem and decision=="continue") or (decision=="waiting" and unverified_only)) and (
            plan_finished and state.get("task_mode")
            and not state.get("review_stalls") and not state.get("citation_retries") and used+3<limit):
        missing = "；".join(g["criterion"][:80] for g in gaps[:3])
        return {"decision":"continue","model_calls":used+1,"verification":verification,
                "citation_phase":"read","citation_retries":1,"review_digest":digest,"review_stalls":1,
                "next_action":f"验收缺少可核对的只读证据（{missing or '请核对截断片段'}），仅补齐缺失项的只读检查，不重做已完成的操作。"}
    if citation_problem and decision=="continue" and plan_finished:
        decision = "waiting"
    if decision == "continue" and used + 1 >= limit:
        decision = "budget_limited"

    next_action = result.next_action.strip()
    if redirected:
        next_action = "检查可用替代方法，调整剩余计划，不重放不确定写入。" + next_action
    if citation_problem and decision=="waiting":
        next_action = "验收引用不完整，已保留执行结果，勿重复操作。"
    if gaps and decision == "continue":
        gap = gaps[0]
        label = "未验证" if gap["status"] == "unverified" else "未通过"
        next_action = f"验收{label}：{gap['criterion'][:240]}。{gap['reason'][:350]} " + next_action
    if decision == "continue" and not next_action:
        if not plan or not criteria:
            next_action = "阅读任务资料并调用 update_plan 建立计划和验收项。"
        elif not plan_finished:
            next_action = "完成剩余计划步骤，并调用 update_plan 更新步骤状态。"
        else:
            next_action = "检查尚未通过的验收条件，补齐文件检查和测试证据。"

    evidence_ids = list(dict.fromkeys(
        eid for v in verification if v["status"] == "passed" for eid in v["evidence_ids"]
    ))
    from app.integrations.mcp import desktop_review
    updated=desktop_review(decision,records,evidence_ids)
    if decision!=updated:
        decision=updated
        next_action="等待用户继续" if updated=="paused" else "先等待后台桌面控制器结束，再重新观察验收。"
        if updated=="continue" and used+1>=limit:
            decision="budget_limited"

    return {
        "citation_phase":"",
        "recovery_attempts":state.get("recovery_attempts",0)+int(redirected),
        "model_calls": used + 1,
        "acceptance_criteria": criteria,
        "review_digest":digest,
        "progress_summary": result.progress_summary or state.get("progress_summary",""),
        "review_stalls": 1 if decision == "continue" else 0,
        "next_action": next_action,
        "decision": decision,
        "evidence_ids": evidence_ids,
        "verification": verification,
    }
