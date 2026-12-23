from langchain_core.messages import AIMessage
from langgraph.checkpoint.sqlite import SqliteSaver




def live_task_state(task_id: int) -> dict:
    from app.execution import runner
    thread = {"configurable": {"thread_id": f"task-{task_id}"}}
    with SqliteSaver.from_conn_string(str(runner.CHECKPOINT_DB)) as saver:
        saved = saver.get_tuple(thread)
    state = saved.checkpoint["channel_values"] if saved else {}
    result = {name: state[name] for name in (
        "plan", "acceptance_criteria", "model_calls", "next_action", "progress_summary", "verification", "context_usage"
    ) if name in state}
    messages = state.get("messages", [])
    if messages and isinstance(messages[-1], AIMessage):
        result["pending_tools"] = [call["name"] for call in messages[-1].tool_calls]
    return result
