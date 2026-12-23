from langchain.messages import AIMessage,ToolMessage
from app.agent.workflow.evidence import command_status, decoded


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
                result = decoded(message.content)
                outcome = command_status(result)
                status = {"completed": "success", "unknown": "failed" if isinstance(result, dict)
                          else "error"}.get(outcome, outcome)
            records.append({
                "tool_call_id": message.tool_call_id,
                "tool_name":call["name"],
                "arguments":call["args"],
                "result":message.content,
                "status":status,
            })
            
    return records
