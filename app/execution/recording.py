"""Persist streaming graph updates and approval pauses."""

from dataclasses import dataclass, replace
from app.agent.usage import ModelRequestTimeout, current_run
from app.persistence.coordination import acknowledge, event, execution_limit, stop_requested
from app.execution.jobs import JobStopped

from langchain.messages import AIMessage

from app.persistence.db import append_run_update, pause_run, save_approval, save_tool_calls, update_task_usage
from app.persistence.trace import extract_tool_calls
from app.security.approval import classify_call


@dataclass(frozen=True)
class ApprovalPending:
    run_id: int
    request: dict
    task_id: int | None = None


def _stream_and_record(graph, graph_input, context, config, run_id: int,
                       saved_ids: set[str]):
    from app.execution.jobs import drain
    from app.execution.snapshots import capture
    from app.security.sandbox.resources import scope
    from app.agent.context.artifacts import owner
    context = replace(context, run_id=run_id)
    owner_token = owner.set(context)
    identity = scope.set(f"task-{context.task_id}-run-{run_id}")
    token = current_run.set(run_id)
    try:
        with capture(context.root, run_id, lazy=True):
            try:
                return _record(graph, graph_input, context, config, run_id, saved_ids)
            except BaseException as error:
                drain(run_id, cancel=not isinstance(error, ModelRequestTimeout)
                      or bool(context.task_id and stop_requested(context.task_id)))
                raise
    except ModelRequestTimeout as exc:
        if context.task_id is None:
            raise
        # Workers belong to this process. Do not cancel them on a model timeout.
        tid = context.task_id
        event(tid, "model_timeout", "模型请求超时，本轮已提交的作业已结束。")
        if stop_requested(tid):
            raise JobStopped("用户已停止执行，任务已暂停。") from exc
        raise JobStopped("模型请求超时，执行已暂停。已保留当前进度和作业记录，可继续核对结果。") from exc
    finally:
        owner.reset(owner_token)
        scope.reset(identity)
        current_run.reset(token)


def _progress_text(message) -> str:
    content = getattr(message, "content", "")
    if isinstance(content, str):
        text = content.strip()
    elif isinstance(content, list):
        parts = [
            part.get("text", "").strip()
            for part in content
            if isinstance(part, dict) and part.get("type") == "text" and part.get("text")
        ]
        text = "\n".join(p for p in parts if p).strip()
    else:
        return ""
    if not text or text.startswith(("[[", "本批未执行")):
        return ""
    return text


def _record(graph, graph_input, context, config, run_id, saved_ids):
    final_state = None
    acknowledged = set()
    warned_limits = set()
    seen_updates = set()
    for state in graph.stream(graph_input, context=context, config=config,
                              stream_mode="values"):
        if "messages" not in state:
            continue
        final_state = state
        request = state.get("approval_request") or {}
        calls = request.get("calls", [])
        last = state["messages"][-1]
        if isinstance(last, AIMessage) and last.tool_calls:
            note = _progress_text(last)
            marker = (getattr(last, "id", None) or len(state["messages"]), note)
            if note and marker not in seen_updates:
                append_run_update(run_id, note)
                seen_updates.add(marker)
        if calls and isinstance(last, AIMessage) and last.tool_calls and (
            {call["id"] for call in calls} == {call["id"] for call in last.tool_calls}
        ):
            decision = state.get("approval_decision")
            restricted = set(request.get("restricted_ids", []))
            for call in calls:
                sensitive = (call["name"] == "install_dependency" or
                             call["name"].startswith("mcp_") or
                             classify_call(call, context) == "human")
                if not sensitive:
                    continue
                if decision == "human":
                    status = "pending"
                elif decision == "deny":
                    status = "human_denied" if restricted else "denied"
                elif decision == "allow":
                    status = "human_approved" if call["id"] in restricted else "auto_approved"
                else:
                    continue
                save_approval(run_id, call, status)
        if context.task_id is not None:
            if isinstance(last, AIMessage) and not last.tool_calls and last.content and not state.get("turn_end") and (
                    state["model_calls"] > context.initial_calls):
                from app.persistence.coordination import connection
                with connection(write=True) as conn:
                    conn.execute("UPDATE runs SET draft_answer=coalesce(draft_answer,?) WHERE id=?",
                                 (str(last.content), run_id))
            update_task_usage(context.task_id, state["model_calls"])
            limit = execution_limit(context.task_id)
            remaining = limit - state["model_calls"]
            if limit >= 20 and 0 < remaining <= 10 and limit not in warned_limits:
                event(context.task_id, "budget", f"执行预算剩余 {remaining} 次，可在运行中提高总预算")
                warned_limits.add(limit)
            received = set(state.get("received_ids", [])) - acknowledged
            acknowledge(context.task_id, run_id, received)
            acknowledged.update(received)
        records = extract_tool_calls(state["messages"])
        new_records = [record for record in records
                       if record["tool_call_id"] not in saved_ids]
        if new_records:
            save_tool_calls(run_id, new_records)
            saved_ids.update(record["tool_call_id"] for record in new_records)
        if context.task_id is not None and stop_requested(context.task_id):
            raise JobStopped("用户已停止执行，任务已暂停。")
    snapshot = graph.get_state(config)
    if snapshot.next == ("human_approval",) and snapshot.values.get("approval_decision") == "human":
        request = snapshot.values["approval_request"]
        from app.execution.jobs import drain
        drain(run_id)
        pause_run(run_id, request)
        return ApprovalPending(run_id, request, context.task_id)
    if final_state is None:
        raise RuntimeError("Agent 没有返回状态")
    decision = final_state.get("decision")
    verification = final_state.get("verification") or []
    has_failed_check = any(v.get("status") == "failed" for v in verification)
    plan = final_state.get("plan") or []
    plan_finished = bool(plan) and all(step.get("status") == "completed" for step in plan)
    all_verified = bool(verification) and all(v.get("status") == "passed" for v in verification)
    waiting_succeeded = (
        decision == "waiting"
        and not has_failed_check
        and (all_verified or plan_finished or bool(final_state.get("evidence_ids")))
    )
    if decision == "completed":
        from app.agent.context.memory import learn
        from app.persistence.db import get_tool_calls
        records = get_tool_calls(run_id)
        learn(context.root,run_id,records)
        if context.task_id and not context.readonly:
            import logging
            from app.computer import experience
            from app.integrations import skills
            from app.tools.dynamic import reuse
            try:
                experience.learn(context.objective+" "+final_state.get("turn_request",""),
                                 records,set(final_state.get("evidence_ids",[])))
            except Exception:
                logging.exception("桌面经验未保存")
            if not context.external_files:
                try:
                    reuse.learn(context.task_id,records)
                except Exception:
                    logging.exception("可复用工具评估未完成")
            try:
                skills.evaluate_and_promote(
                    context.task_id,
                    records,
                    succeeded=True,
                    allow_promote=not context.external_files,
                )
            except Exception:
                logging.exception("Skill 评估与晋升未完成")
    elif waiting_succeeded and context.task_id and not context.readonly:
        import logging
        from app.integrations import skills
        from app.persistence.db import get_tool_calls
        try:
            records = get_tool_calls(run_id)
            skills.evaluate_and_promote(
                context.task_id,
                records,
                succeeded=True,
                allow_promote=not context.external_files,
            )
        except Exception:
            logging.exception("waiting 状态 Skill 评估与晋升未完成")
    elif (decision in ("blocked", "budget_limited", "failed", "exhausted") or (decision == "waiting" and has_failed_check)) and context.task_id and not context.readonly:
        import logging
        from app.integrations import skills
        from app.persistence.db import get_tool_calls
        try:
            records = get_tool_calls(run_id)
            skills.evaluate_and_promote(
                context.task_id,
                records,
                succeeded=False,
                allow_promote=False,
            )
        except Exception:
            logging.exception("失败任务 Skill 评估未完成")
    return final_state
