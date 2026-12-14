import json
from langchain.messages import AIMessage,ToolMessage


def extract_tool_calls(messages: list) -> list[dict]:
    pending = {}
    records = []
    
    for message in messages:
        if isinstance(message, AIMessage):
            for call in message.tool_calls:
                pending[call["id"]] = call
                
        elif isinstance(message, ToolMessage):
            call = pending.pop(message.tool_call_id, None)
            if call is None:
                continue
            
            status = message.status
            if call["name"] == "run_command" and status == "success":
                try:
                    result = json.loads(message.content)
                    if result.get("status") in ("queued","starting","running","stopping"):
                        status = "pending"
                    elif result.get("timed_out"):
                        status = "timed_out"
                    elif result.get("cancelled"):
                        status = "cancelled"
                    elif result.get("exit_code") != 0:
                        status = "failed"
                except (ValueError, TypeError, AttributeError):
                    status = "error"
            records.append({
                "tool_call_id": message.tool_call_id,
                "tool_name":call["name"],
                "arguments":call["args"],
                "result":message.content,
                "status":status,
            })
            
    return records