"""Read-only interpretation of live tool messages and saved SQLite traces."""
from dataclasses import dataclass
from hashlib import sha256
import json
import re

COMMANDS = {"run_command", "shell"}
JOB_READS = {"wait_job", "get_job_status", "read_job_output"}
POLLING = JOB_READS | {"wait_agent", "list_agents", "list_jobs", "inspect_job"}
WRITES = {"apply_edits", "create_file", "replace_text", "edit_text", "write_new",
          "download_public_file", "install_dependency"}
READS = {"read_file", "read_text"}
ACTIVE = {"queued", "starting", "running", "stopping"}


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()[:20]


def decoded(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (ValueError, RecursionError):
            pass
    return value


def command_status(data):
    if not isinstance(data, dict):
        return "unknown"
    status = data.get("status")
    if data.get("cancelled") or status == "cancelled":
        return "cancelled"
    if data.get("timed_out") or status == "timed_out":
        return "timed_out"
    if isinstance(status, str) and status in ACTIVE:
        return "pending"
    code = data.get("exit_code")
    if type(code) is int:
        return "completed" if code == 0 and status in (None, "completed") else "failed"
    return "unknown"


@dataclass(frozen=True)
class Observation:
    kind: str
    outcome: str
    text: str
    url: str = ""
    paths: tuple[str, ...] = ()
    job_id: int | None = None
    exit_code: int | None = None

    @property
    def summary(self):
        return {k: v for k, v in {
            "kind": self.kind, "outcome": self.outcome, "url": self.url[:300],
            "paths": self.paths[:10], "job_id": self.job_id, "exit_code": self.exit_code,
        }.items() if v != "" and v != () and v is not None}


def observe(record):
    name, args = record["tool_name"], record["arguments"]
    raw = record["result"]
    status = record["status"]
    if name in COMMANDS | JOB_READS:
        obj = decoded(raw)
        if isinstance(obj, dict):
            outcome = command_status(obj)
            if status in ("error", "failed") and outcome == "completed":
                outcome = "unknown"
            text = "\n".join(str(obj.get(k) or "") for k in ("stdout", "stderr", "tail")).strip()
            # No exit code by itself doesn't establish a timeout or a launch failure.
            if outcome == "unknown" and (obj.get("error_type") == "file_not_found" or re.search(
                r"FileNotFoundError|WinError 2\b|No such file or directory|找不到指定的文件", text, re.I
            )):
                outcome = "launch_error"
            return Observation("command", outcome, text, job_id=obj.get("job_id"),
                               exit_code=obj.get("exit_code"))
        return Observation("command", "error" if status == "error" else "unknown", str(raw))

    outcome = "ok" if status == "success" else status
    if name.startswith("mcp_desktop_"):
        blocks = decoded(raw)
        text = "\n".join(str(b.get("text", "")) for b in blocks if isinstance(b, dict)) \
            if isinstance(blocks, list) else str(raw)
        data = decoded(text)
        if isinstance(data, dict):
            data.pop("frame", None)
            data.pop("capture_ms", None)
            if name=="mcp_desktop_observe":
                data.pop("refresh",None)
                data.pop("changed_region",None)
            text = str(data)
            if data.get("status")=="timeout" and outcome=="ok":
                outcome="timeout"
            if name == "mcp_desktop_observe" and not (
                    data.get("controls") or data.get("elements") or data.get("delta") or data.get("ocr") or data.get("pixels") or (data.get("vision") or {}).get("description")):
                outcome = "empty" if outcome == "ok" else outcome
        return Observation("desktop", outcome, text)
    if name.startswith("mcp_") and "_browser_" in name:
        blocks = decoded(raw)
        text = "\n".join(str(b.get("text", "")) for b in blocks if isinstance(b, dict)) \
            if isinstance(blocks, list) else str(raw)
        match = re.search(r"(?m)^- Page URL:\s*(\S+)", text)
        url = match[1] if match else ""
        if outcome == "ok" and url == "about:blank":
            outcome = "blank"
        return Observation("browser", outcome, text, url=url)

    if name in READS | WRITES:
        items = args.get("edits") if name == "apply_edits" else [args]
        paths = tuple(item["relative_path"].replace("\\", "/") for item in (items if isinstance(items, list) else [])
                      if isinstance(item, dict) and isinstance(item.get("relative_path"), str))
        text = str(raw)
        if name in READS:
            lines = decoded(raw)
            if isinstance(lines, list):
                text = "\n".join(str(line.get("text", "")) for line in lines if isinstance(line, dict))
        return Observation("write" if name in WRITES else "file", outcome, text, paths=paths)
    return Observation("tool", outcome, str(raw))


def replay(records):
    """No tool execution. Emit references and facts, never command bodies or file contents."""
    for record in records:
        source = record.get("source", "executed")
        observation = observe(record)
        yield {"run_id": record.get("run_id"), "call_id": record["tool_call_id"],
               "tool": record["tool_name"], "source": source, "status": record["status"],
               "kind": observation.kind, "outcome": observation.outcome,
               "exit_code": observation.exit_code, "job_id": observation.job_id}


if __name__ == "__main__":
    import argparse
    from app.persistence.tool_calls import get_tool_calls

    parser = argparse.ArgumentParser(description="只读回放已保存的工具结果，不调用模型或执行工具。")
    parser.add_argument("run_id", type=int)
    for item in replay(get_tool_calls(parser.parse_args().run_id)):
        print(json.dumps(item, ensure_ascii=False))
